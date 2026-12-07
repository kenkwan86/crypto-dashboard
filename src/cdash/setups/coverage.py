"""Input coverage for empty setup results; counts are not eligibility claims."""
from cdash.setups import triggers


def input_coverage(data, setup_id):
    catalog = data.instruments
    crypto = catalog.asset_class.str.startswith('crypto')
    hip3 = catalog.venue.eq('hl') & ~catalog.dex.fillna('main').isin(['', 'main'])
    stocks = hip3 & catalog.asset_class.eq('equity') & ~catalog.underlying.isin(triggers.ETF_UNDERLYINGS)
    macro = hip3 & catalog.asset_class.isin(['equity', 'index']) & catalog.session_calendar.eq('NYSE')
    requirements = {
        'S1': [('candles', crypto, ['close'], '1h'), ('market_snapshots', crypto, ['oi_usd'], None),
               ('liquidations', crypto, ['long_usd', 'short_usd'], '1h')],
        'S2': [('candles', crypto, ['close'], '1h'), ('funding', crypto, ['rate'], None),
               ('market_snapshots', crypto | hip3, ['oi_usd'], None)],
        'S3': [('candles', crypto, ['close'], '1h'), ('market_snapshots', crypto | hip3, ['oi_usd'], None)],
        'S4': [('candles', stocks, ['close'], '1h')],
        'S5': [('funding', macro, ['premium'], None), ('market_snapshots', macro, ['mark_px', 'oracle_px'], None)],
        'S6': [('funding', crypto & catalog.venue.isin(['hl', 'binance']), ['rate'], None)],
        'S7': [('candles', catalog.venue.eq('hl'), ['close'], '1h')],
        'S8': [('market_snapshots', catalog.venue.eq('hl'), ['at_oi_cap', 'mark_px', 'oracle_px'], None)],
    }
    lines = []
    for table, mask, fields, interval in requirements[setup_id]:
        frame = data.rows(table)
        if not frame.empty:
            frame = frame[frame.instrument_id.isin(catalog.index[mask])].dropna(subset=fields)
            if table == 'funding':
                frame = frame[frame.kind.eq('settled') & frame.interval_h.gt(0)]
            if interval:
                frame = frame[frame['interval'].eq(interval)]
        scope = {'S4': 'hl HIP-3 single stocks', 'S5': 'hl HIP-3 index/equity'}.get(setup_id, 'registered venue/class scope')
        label = f'{scope} {table} {interval or "native cadence"} ({", ".join(fields)})'
        coverage = 'none stored/available; 0 rows, 0 instruments'
        if len(frame):
            coverage = (f'{len(frame)} rows, {frame.instrument_id.nunique()} instruments, '
                        f'from {frame.ts.min()} to {frame.ts.max()}')
        lines.append(f'{label}: {coverage}')
    if setup_id == 'S4':
        candidates = catalog.loc[stocks]
        lines.append(f'Single-stock listed_at: {candidates.listed_at.notna().sum()} known, '
                     f'{candidates.listed_at.isna().sum()} missing; NYSE calendar: '
                     f'{candidates.session_calendar.eq("NYSE").sum()} instruments')
        cash = triggers.cash_rows(data.conn, data.now)
        cash = cash[cash.underlying.isin(catalog.loc[stocks, 'underlying'])]
        lines.append(f'cash_reference rows: {len(cash)}' + (
            f', from {cash.date.min()} to {cash.date.max()}' if len(cash) else '; none available'))
    if setup_id == 'S7':
        for table, clock in [('wallet_scores', 'date'), ('prints', 'first_seen_at')]:
            exists = data.conn.execute('SELECT count(*) FROM information_schema.tables WHERE table_name = ?', [table]).fetchone()[0]
            if not exists:
                lines.append(f'{table}: table missing')
                continue
            count, first, last = data.conn.execute(
                f'SELECT count(*), min({clock}), max({clock}) FROM {table} WHERE {clock} <= ?', [data.now]).fetchone()
            lines.append(f'{table}: {count} rows, from {first} to {last}')
    members = data.members
    lines.append(f'universe_membership: {len(members)} rows available by {data.now}')
    lines.append('Coverage does not imply complete rolling windows, membership, qualifying triggers or exit endpoints.')
    return lines
