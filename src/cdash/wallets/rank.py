"""Simple Hyperliquid wallet ranking: leaderboard 30-day PnL, segments from the trade stream.

This replaces the parked Quality scorer (`wallets/score.py`) as the writer of
`wallet_scores`. It makes no per-wallet requests: it reads the daily leaderboard
snapshot and the public trade stream's `wallet_activity`, so it runs in seconds.

- Candidates: leaderboard wallets with account value >= `leaderboard_account_value`
  and positive 30-day PnL.
- Segment: crypto (main venue) or equity_macro (HIP-3 venues). A wallet is in a
  segment when the stream saw it trade >= `stream_notional` there over the last
  `stream_days` days, so it can be in both. The leaderboard's PnL covers all venues;
  it is not split by segment.
- Class: `vault` (configured list), `mm_hft` (30-day volume >= 100x account value,
  or >= 5,000 stream trades per active day), otherwise `directional`.
- Rank: directional wallets by 30-day PnL within each segment (stored in
  `tradytics_rank`; `quality_rank` stays empty while Quality is parked).
- Followed: the top FOLLOWED_PER_SEGMENT ranks plus pinned wallets. The tick then
  polls their positions and fills (`wallets/follow.py`) for prints and consensus.
"""

import json
import logging
from pathlib import Path

import pandas as pd
import yaml

from cdash.ops.locks import run_lock
from cdash.store import app_db, market

LOG = logging.getLogger('cdash.wallets.rank')
SEGMENTS = ('crypto', 'equity_macro')
FOLLOWED_PER_SEGMENT = 30
MM_TURNOVER = 100
MM_TRADES_PER_DAY = 5000
HIP3 = "instrument_id LIKE 'hl:%:%'"


def config():
    path = Path(__file__).resolve().parents[3] / 'config' / 'wallets.yaml'
    raw = yaml.safe_load(path.read_text())
    return dict(stream_notional=float(raw['stream_notional']), stream_days=int(raw['stream_days']),
                account_value=float(raw['leaderboard_account_value']),
                vaults={v.lower() for v in raw.get('vaults', [])})


def pins(paths, now):
    if not paths.app_db.exists():
        return set()
    with app_db.connect(paths) as state:
        return {r['address'].lower() for r in state.execute('SELECT * FROM pinned_wallets')
                if r['pinned_at'] and pd.Timestamp(r['pinned_at']) <= now}


def compute(conn, now, *, settings=None, pinned=frozenset()):
    """Return wallet_scores rows as of `now` (no writes)."""
    settings = settings or config()
    day = conn.execute('SELECT max(date) FROM leaderboard_daily WHERE date <= ?',
                       [now.date()]).fetchone()[0]
    if day is None:
        return []
    start = (now - pd.Timedelta(days=settings['stream_days'])).date()
    w = lambda window, field: f"TRY_CAST(json_extract_string(windows, '$.{window}.{field}') AS DOUBLE)"  # noqa: E731
    frame = conn.execute(f'''
        WITH lb AS (
            SELECT lower(address) AS address, account_value,
                {w('month', 'pnl')} AS pnl_30d, {w('month', 'roi')} AS roi_30d,
                {w('month', 'vlm')} AS volume_30d, {w('week', 'pnl')} AS pnl_7d,
                {w('day', 'pnl')} AS pnl_1d, {w('allTime', 'pnl')} AS pnl_all
            FROM leaderboard_daily WHERE date = ?),
        act AS (
            SELECT lower(address) AS address,
                coalesce(sum(notional_usd) FILTER (WHERE NOT {HIP3}), 0) AS crypto_notional_7d,
                coalesce(sum(notional_usd) FILTER (WHERE {HIP3}), 0) AS equity_notional_7d,
                sum(trades) AS trades_7d, count(DISTINCT date) AS active_days,
                max(last_ts) AS last_trade_ts
            FROM wallet_activity WHERE date >= ? AND date <= ? AND (last_ts IS NULL OR last_ts <= ?)
            GROUP BY 1)
        SELECT * FROM lb JOIN act USING (address)
        WHERE (account_value >= ? AND pnl_30d > 0) OR address IN (SELECT unnest(?))
    ''', [day, start, now.date(), now, settings['account_value'], sorted(pinned)]).df()
    if frame.empty:
        return []
    markets = conn.execute('''
        SELECT lower(address) AS address, instrument_id, sum(notional_usd) AS notional
        FROM wallet_activity WHERE date >= ? AND date <= ? AND lower(address) IN (SELECT unnest(?))
        GROUP BY 1, 2 QUALIFY row_number() OVER (PARTITION BY lower(address) ORDER BY sum(notional_usd) DESC) <= 3
    ''', [start, now.date(), frame.address.tolist()]).df()
    top = (markets.sort_values('notional', ascending=False).groupby('address').instrument_id
           .agg(lambda s: ', '.join(i.removeprefix('hl:') for i in s)).to_dict())
    frame['turnover'] = frame.volume_30d / frame.account_value.where(frame.account_value > 0)
    frame['trades_per_day'] = frame.trades_7d / frame.active_days.clip(lower=1).round(0)
    frame['class'] = 'directional'
    frame.loc[(frame.turnover >= MM_TURNOVER) | (frame.trades_per_day >= MM_TRADES_PER_DAY), 'class'] = 'mm_hft'
    frame.loc[frame.address.isin(settings['vaults']), 'class'] = 'vault'
    total = frame.crypto_notional_7d + frame.equity_notional_7d
    frame['equity_share'] = frame.equity_notional_7d / total.where(total > 0)
    note = (f'Leaderboard {day} (30-day PnL, all venues); segment from public stream trades '
            f'{start} to {now.date()}')
    rows = []
    for segment, column in (('crypto', 'crypto_notional_7d'), ('equity_macro', 'equity_notional_7d')):
        members = frame[(frame[column] >= settings['stream_notional']) |
                        (frame.address.isin(pinned) & (frame[column] > 0))].copy()
        ranked = members[members['class'].eq('directional') & (members.pnl_30d > 0)]
        ranked = ranked.sort_values(['pnl_30d', 'address'], ascending=[False, True])
        members['rank'] = pd.Series(range(1, len(ranked) + 1), index=ranked.index)
        for record in members.to_dict('records'):
            rank = None if pd.isna(record['rank']) else int(record['rank'])
            metrics = {key: (None if pd.isna(record[key]) else float(record[key])) for key in (
                'account_value', 'pnl_30d', 'roi_30d', 'volume_30d', 'pnl_7d', 'pnl_1d', 'pnl_all',
                'turnover', 'trades_per_day', 'equity_share', 'crypto_notional_7d', 'equity_notional_7d')}
            metrics.update(pnl=metrics['pnl_30d'], segment_notional_7d=metrics[column],
                           top_markets=top.get(record['address'], ''),
                           last_trade_ts=None if pd.isna(record['last_trade_ts'])
                           else pd.Timestamp(record['last_trade_ts']).isoformat(),
                           coverage_note=note, method='simple')
            rows.append(dict(date=now.date(), address=record['address'], segment=segment,
                             quality_rank=None, tradytics_rank=rank,
                             covered_from=now - pd.Timedelta(days=30), covered_to=now,
                             followed=(rank is not None and rank <= FOLLOWED_PER_SEGMENT)
                             or record['address'] in pinned,
                             control_cohort=False, control=False, metrics=json.dumps(metrics),
                             as_of=now, **{'class': record['class']}, underwater=None,
                             ceiling_hit=None, venue_count=None))
    return rows


def run(paths, now):
    """Rank, write and publish. Returns an exit code (0 ok, 3 no inputs)."""
    from cdash.pipeline.tick import publish
    paths.ensure()
    pinned = pins(paths, now)
    with run_lock(paths, 'wallets-rank'):
        with market.write_session(paths, 'wallets-rank') as conn:
            market.run_migrations(conn)
        with market.write_session(paths, 'wallets-rank') as conn:
            rows = compute(conn, now, pinned=pinned)
            run_id = 'wallets-score:' + now.isoformat()
            conn.execute('BEGIN')
            try:
                if rows:
                    market.upsert(conn, 'wallet_scores', pd.DataFrame(rows), ['date', 'address', 'segment'])
                counts = {s: sum(r['segment'] == s for r in rows) for s in SEGMENTS}
                followed = sum(bool(r['followed']) for r in rows)
                stages = {'rank': dict(status='ok' if rows else 'degraded', rows=len(rows),
                                       followed=followed, **counts)}
                market.upsert(conn, 'runs', pd.DataFrame([dict(
                    run_id=run_id, job='wallets-rank', started_at=now,
                    finished_at=pd.Timestamp.now(tz='UTC'), status=stages['rank']['status'],
                    stages=json.dumps(stages), rows=json.dumps({'wallet_scores': len(rows)}))]), ['run_id'])
                generation = publish(paths, conn, now, run_id, stages)
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise
    LOG.info('Wallet ranking as of %s: %s rows, %s followed, generation %s', now, len(rows), followed, generation)
    return 0 if rows else 3
