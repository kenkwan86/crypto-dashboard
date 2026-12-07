"""Point-in-time crypto reference universe; Hyperliquid inputs are read-only."""


from cdash.config import load_instruments
from cdash.sources import binance_bybit
from cdash.sources.hyperliquid import timestamp
from cdash.sources.result import Result
from cdash.store import market

EXCLUDED_BASES = {'USDC', 'FDUSD', 'TUSD', 'DAI', 'USDP', 'EURI', 'USD1', 'BFUSD'}


def instrument(venue, legacy, now, *, exchange_symbol=None, venue_id=None, config=None):
    config = config or load_instruments()
    base, multiplier = config.normalize(legacy)
    return dict(instrument_id=f'{venue}:{venue_id or legacy}', venue=venue, base=base,
                legacy_symbol=legacy, exchange_symbol=exchange_symbol, size_multiplier=multiplier,
                asset_class='crypto', quote='USDT' if venue in {'binance', 'bybit'} else 'USD',
                first_seen_at=now, updated_at=now)


def parse_markets(markets, venue, now, config):
    rows = []
    for symbol, item in markets.items():
        if not item.get('swap') or item.get('quote') != 'USDT' or not item.get('active'):
            continue
        if venue == 'binance' and (item.get('info', {}).get('underlyingType') != 'COIN'
                                   or item.get('info', {}).get('status') != 'TRADING'):
            continue
        if venue == 'bybit' and not item.get('linear'):
            continue
        row = instrument(venue, item['base'], now, exchange_symbol=symbol,
                         venue_id=item['id'], config=config)
        if row['base'] not in EXCLUDED_BASES:
            rows.append(row)
    return rows


def rank_members(instruments, tickers, hl, now):
    """Top 50 combined volume plus HL's top 30 OI listed by either reference venue."""
    hl = hl[~hl['base'].isin(EXCLUDED_BASES)]
    volume = {}
    for row in instruments:
        if row['venue'] == 'binance':
            ticker = tickers.get(row['exchange_symbol'])
            if ticker is None or ticker.get('quoteVolume') is None:
                raise ValueError('Missing Binance volume')
            volume[row['base']] = volume.get(row['base'], 0) + float(ticker['quoteVolume'])
    for row in hl.to_dict('records'):
        if row['base'] not in EXCLUDED_BASES:
            volume[row['base']] = volume.get(row['base'], 0) + float(row['day_ntl_vlm'])
    ranking = sorted(volume, key=lambda base: (-volume[base], base))
    chosen = set(ranking[:50])
    listed = {r['base'] for r in instruments}
    oi_top = set(hl.sort_values(['oi_usd', 'instrument_id'], ascending=[False, True])
                 .head(30)['base']) & listed - EXCLUDED_BASES
    chosen |= oi_top
    ranks = {base: index + 1 for index, base in enumerate(ranking)}
    all_instruments = instruments + hl.to_dict('records')
    # Preserve v1 base labels for Coinalyze aggregate identity.
    legacy = {r['legacy_symbol'] for r in instruments if r['base'] in chosen}
    legacy |= {r['base'] for r in hl.to_dict('records') if r['base'] in chosen
               and r['base'] not in listed}
    aggregates = [instrument('coinalyze', base, now) for base in sorted(legacy)]
    all_instruments += aggregates
    membership = []
    for row in all_instruments:
        base = row['base']
        if base not in chosen:
            continue
        membership.append(dict(as_of=now, instrument_id=row['instrument_id'],
                               rank=ranks.get(base, len(ranks) + 1), oi_usd=row.get('oi_usd'),
                               volume_usd=volume.get(base),
                               rule='combined_volume_top50' if base in ranking[:50]
                               else 'hl_oi_top30_reference_listed'))
    return membership, aggregates


def fetch_universe(paths, now, exchanges=None):
    now = timestamp(now)
    config = load_instruments()
    clients = exchanges if exchanges is not None else binance_bybit.exchanges()
    # Release the shared reader lock before any network request.
    with market.connect(paths) as conn:
        hl = conn.execute("""
            SELECT i.instrument_id, i.base, s.oi_usd, s.day_ntl_vlm
            FROM market_snapshots s JOIN instruments i USING (instrument_id)
            WHERE i.venue='hl' AND i.dex='main' AND i.asset_class='crypto'
              AND s.ts <= ? AND (i.delisted_at IS NULL OR i.delisted_at > ?)
            QUALIFY row_number() OVER (PARTITION BY i.instrument_id ORDER BY s.ts DESC)=1
        """, [now, now]).fetchdf()
        reference_oi = dict(conn.execute("""
            SELECT instrument_id, oi_usd FROM market_snapshots WHERE ts <= ?
            QUALIFY row_number() OVER (PARTITION BY instrument_id ORDER BY ts DESC)=1
        """, [now]).fetchall())
    if hl.empty:
        raise ValueError('Hyperliquid main snapshots missing; run tick first')
    rows = []
    for venue in ('binance', 'bybit'):
        rows.extend(parse_markets(clients[venue].load_markets(), venue, now, config))
    ranked_rows = [row | {'oi_usd': reference_oi.get(row['instrument_id'])} for row in rows]
    membership, aggregates = rank_members(ranked_rows, clients['binance'].fetch_tickers(), hl, now)
    if not membership:
        raise ValueError('Empty universe')
    result = Result()
    result.add('instruments', rows + aggregates)
    result.add('universe_membership', membership)
    return result


def latest_members(conn, now):
    return conn.execute("""
        SELECT i.* FROM universe_membership u JOIN instruments i USING (instrument_id)
        WHERE u.as_of=(SELECT max(as_of) FROM universe_membership WHERE as_of <= ?)
        ORDER BY u.rank, i.instrument_id
    """, [now]).fetchdf()


def universe(paths, now, *, exchanges=None):
    from cdash.pipeline.jobs import execute

    return execute(paths, 'universe', now, lambda: [('universe', fetch_universe(paths, now, exchanges))])
