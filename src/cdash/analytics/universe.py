"""Current and recorded membership; history before first observation is unknown."""
import pandas as pd

from cdash.analytics import data_access as da


def _history(now=None):
    cutoff = da.analytics_now(now).isoformat()
    # v1 used universe_history, not the undated universe-history backup folder.
    return da.query(f"""SELECT u.as_of AS effective_at, u.rank,
        coalesce(i.legacy_symbol, i.base) AS base,
        CASE i.venue WHEN 'hl' THEN 'hyperliquid' ELSE i.venue END AS venue,
        i.exchange_symbol
        FROM universe_membership u JOIN instruments i USING (instrument_id)
        WHERE u.as_of <= TIMESTAMPTZ '{cutoff}'
          AND (u.import_source IS NULL OR u.import_source NOT LIKE '%universe-history/%')
          AND (i.venue IN ('binance', 'bybit') OR
               (i.venue = 'hl' AND coalesce(i.dex, 'main') = 'main'))
        ORDER BY u.as_of, u.rank, i.instrument_id""")


def current_universe(now=None) -> pd.DataFrame:
    # Frozen v1's undated current file defines current eligibility, not history.
    current = da.query(f"""SELECT * EXCLUDE(imported_at) FROM v1_current_universe
        WHERE NOT EXISTS (SELECT 1 FROM universe_membership
            WHERE import_source IS NULL AND as_of > imported_at
              AND as_of <= TIMESTAMPTZ '{da.analytics_now(now).isoformat()}')
        ORDER BY rank, base""")
    if not current.empty:
        return current
    frame = _history(now)
    columns = ['base', 'binance_symbol', 'bybit_symbol', 'hyperliquid_symbol', 'rank']
    if frame.empty:
        return pd.DataFrame(columns=columns)
    frame = frame[frame['effective_at'] == frame['effective_at'].max()]
    rows = []
    for base, group in frame.groupby('base', sort=False):
        row = dict.fromkeys(columns)
        row.update(base=base, rank=group['rank'].min())
        for item in group.itertuples():
            row[item.venue + '_symbol'] = item.exchange_symbol
        rows.append(row)
    return pd.DataFrame(rows, columns=columns).sort_values('rank').reset_index(drop=True)


def membership(index: pd.DatetimeIndex, columns) -> tuple[pd.DataFrame, pd.Series]:
    mask = pd.DataFrame(True, index=index, columns=columns)
    recorded = pd.Series(False, index=index, dtype=bool)
    snapshots = _history()
    # Daily analytics use membership known at the start of each UTC day.
    for effective, snapshot in snapshots.groupby('effective_at', sort=True):
        rows = index >= effective
        mask.loc[rows, :] = [symbol in set(snapshot['base']) for symbol in columns]
        recorded.loc[rows] = True
    return mask, recorded
