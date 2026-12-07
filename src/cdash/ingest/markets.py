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
            instrument_id=row.instrument_id, venue=row.venue, dex=row.dex, base=base,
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
    return upsert(conn, 'market_snapshots', snapshots, ['instrument_id', 'ts'])
