"""Convert native market observations to keyed storage rows."""

import pandas as pd

from cdash.sources.hyperliquid import timestamp
from cdash.store.market import upsert


def ingest_markets(conn, frame, caps, config, now, run_id):
    now = timestamp(now)
    if frame.empty:
        return 0
    instruments = []
    for row in frame.itertuples(index=False):
        classification = config.classify(row.instrument_id, row.dex)
        base, multiplier = config.normalize(row.coin)
        instruments.append(dict(
            instrument_id=row.instrument_id, venue=row.venue, dex=row.dex, base=base, legacy_symbol=row.coin,
            # Main-dex perps carry the ccxt-style symbol the universe and funding basis expect.
            exchange_symbol=(f'{row.coin}/USDC:USDC' if row.venue == 'hl' and (row.dex or 'main') in ('', 'main')
                             else None),
            size_multiplier=multiplier, asset_class=classification.asset_class,
            underlying=classification.underlying, session_calendar=classification.session_calendar,
            listed_at=now, first_seen_at=now, updated_at=now,
            delisted_at=now if row.delisted else None,
        ))
    upsert(conn, 'instruments', pd.DataFrame(instruments), ['instrument_id'])
    snapshots = frame.drop(columns=['venue', 'dex', 'coin', 'delisted']).copy()
    snapshots['ts'] = now.floor('5min')
    snapshots['at_oi_cap'] = [None if caps is None else coin in caps for coin in frame.coin]
    snapshots['source'] = 'hyperliquid:metaAndAssetCtxs'
    snapshots['run_id'] = run_id
    snapshots['writer'] = 'cdash'
    snapshots['ingested_at'] = pd.Timestamp.now(tz='UTC')
    snapshots['import_source'] = None
    return upsert(conn, 'market_snapshots', snapshots, ['instrument_id', 'ts'])


def ingest_funding(conn, frame, now, run_id):
    """Keep the first live sample in the hour's opening five-minute slot."""
    now = timestamp(now)
    if frame.empty or now.floor('5min').minute != 0:
        return 0
    funding = frame[['instrument_id', 'funding_rate', 'premium']].rename(
        columns={'funding_rate': 'rate'}).copy()
    funding['ts'] = now.floor('h')
    # This runs under the tick's write lock, including retries in the opening slot.
    existing = conn.execute('SELECT instrument_id FROM funding WHERE ts = ?',
                            [now.floor('h')]).fetchdf()
    funding = funding[~funding.instrument_id.isin(existing.instrument_id)]
    funding = funding.assign(interval_h=1, kind='live', writer='cdash',
                             source='hyperliquid:metaAndAssetCtxs', run_id=run_id,
                             ingested_at=pd.Timestamp.now(tz='UTC'), import_source=None)
    return upsert(conn, 'funding', funding, ['instrument_id', 'ts'])
