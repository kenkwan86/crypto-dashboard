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
  or >= 5,000 stream fills per active day), `bot` (screened above 300 orders a day,
  see `wallets/screen.py`), otherwise `directional`.
- Screen: each day the top SCREEN_TOP directional wallets per segment by 30-day PnL
  are screened from their own fills (cached for three days).
- Rank: only screened swing or active wallets with positive all-time PnL and at least
  MIN_CLOSES closing orders in the screen window, by 30-day PnL within each segment.
  Equity and macro also needs EQUITY_MIN_SHARE of 7-day stream notional in HIP-3, or
  EQUITY_MIN_NOTIONAL traded there, so crypto traders who dabble do not take its places
  (stored in `tradytics_rank`; `quality_rank` stays empty while Quality is parked).
  Anything else carries a `screen_note` saying why it is not ranked.
- Followed: the top FOLLOWED_PER_SEGMENT ranks plus pinned wallets. The tick then
  polls their positions and fills (`wallets/follow.py`) for prints and consensus.
- Followed or pinned wallets without a screen fall back to stats from stored fills.
"""

import json
import logging
from pathlib import Path

import pandas as pd
import yaml

from cdash.ops.locks import run_lock
from cdash.store import app_db, market
from cdash.wallets import screen

LOG = logging.getLogger('cdash.wallets.rank')
SEGMENTS = ('crypto', 'equity_macro')
FOLLOWED_PER_SEGMENT = 30
MM_TURNOVER = 100
MM_TRADES_PER_DAY = 5000
HIP3 = "instrument_id LIKE 'hl:%:%'"
STATS_DAYS = 7
SCREEN_TOP = 80
MIN_CLOSES = 10
EQUITY_MIN_SHARE = 0.20  # equity and macro rank: at least this share of 7-day stream notional in HIP-3
EQUITY_MIN_NOTIONAL = 250_000  # ...or at least this much traded there
SCREEN_DEADLINE_S = 20 * 60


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


def trade_stats(conn, now):
    """Per-wallet style and closing-order results from stored fills; empty when none."""
    frame = conn.execute('''
        WITH f AS (
            SELECT lower(address) AS address,
                   coalesce('twap:' || json_extract_string(raw, '$.twapId'), oid) AS oid,  -- a TWAP is one order
                   instrument, ts, fee, closed_pnl,
                   TRY_CAST(json_extract_string(raw, '$.crossed') AS BOOLEAN) AS crossed
            FROM wallet_fills WHERE ts > ? AND ts <= ?),
        style AS (
            SELECT address, count(DISTINCT oid) AS orders, count(DISTINCT ts::DATE) AS days,
                   avg(CASE WHEN crossed THEN 1.0 ELSE 0.0 END) AS taker_share,
                   count(DISTINCT instrument) AS markets_7d
            FROM f GROUP BY 1),
        closes AS (
            SELECT address, oid, sum(closed_pnl - fee) AS pnl
            FROM f WHERE closed_pnl <> 0 GROUP BY 1, 2),
        result AS (
            SELECT address, count(*) AS closes_7d,
                   avg(CASE WHEN pnl > 0 THEN 1.0 ELSE 0.0 END) AS win_rate,
                   sum(pnl) FILTER (WHERE pnl > 0) AS gross_win,
                   -sum(pnl) FILTER (WHERE pnl < 0) AS gross_loss
            FROM closes GROUP BY 1)
        SELECT * FROM style LEFT JOIN result USING (address)
    ''', [now - pd.Timedelta(days=STATS_DAYS), now]).df()
    if frame.empty:
        return {}
    frame['orders_per_day'] = (frame.orders / frame.days.clip(lower=1)).round(0)
    frame['profit_factor'] = (frame.gross_win.fillna(0) / frame.gross_loss.where(frame.gross_loss > 0)).round(2)
    frame['style'] = frame.orders_per_day.map(screen.style)
    keys = ('orders_per_day', 'taker_share', 'markets_7d', 'closes_7d', 'win_rate', 'profit_factor', 'style')
    return {row['address']: {k: (None if pd.isna(row[k]) else row[k] if k == 'style' else float(row[k]))
                             for k in keys}
            for row in frame.to_dict('records')}


def base(conn, now, settings, pinned):
    """Leaderboard joined with stream activity, with turnover, fills/day and the first-pass class."""
    day = conn.execute('SELECT max(date) FROM leaderboard_daily WHERE date <= ?',
                       [now.date()]).fetchone()[0]
    if day is None:
        return None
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
            FROM wallet_activity WHERE date > ? AND date <= ? AND (last_ts IS NULL OR last_ts <= ?)
            GROUP BY 1)
        SELECT * FROM lb JOIN act USING (address)
        WHERE (account_value >= ? AND pnl_30d > 0) OR address IN (SELECT unnest(?))
    ''', [day, start, now.date(), now, settings['account_value'], sorted(pinned)]).df()
    if frame.empty:
        return None
    markets = conn.execute('''
        SELECT lower(address) AS address, instrument_id, sum(notional_usd) AS notional
        FROM wallet_activity WHERE date > ? AND date <= ? AND lower(address) IN (SELECT unnest(?))
        GROUP BY 1, 2 QUALIFY row_number() OVER (PARTITION BY lower(address) ORDER BY sum(notional_usd) DESC) <= 3
    ''', [start, now.date(), frame.address.tolist()]).df()
    top = (markets.sort_values('notional', ascending=False).groupby('address').instrument_id
           .agg(lambda s: ', '.join(i.removeprefix('hl:') for i in s)).to_dict())
    frame['turnover'] = frame.volume_30d / frame.account_value.where(frame.account_value > 0)
    frame['trades_per_day'] = (frame.trades_7d / frame.active_days.clip(lower=1)).round(0)
    frame['class'] = 'directional'
    frame.loc[(frame.turnover >= MM_TURNOVER) | (frame.trades_per_day >= MM_TRADES_PER_DAY), 'class'] = 'mm_hft'
    frame.loc[frame.address.isin(settings['vaults']), 'class'] = 'vault'
    total = frame.crypto_notional_7d + frame.equity_notional_7d
    frame['equity_share'] = frame.equity_notional_7d / total.where(total > 0)
    return day, start, top, frame


def segment_members(frame, settings, pinned, column):
    return frame[(frame[column] >= settings['stream_notional']) |
                 (frame.address.isin(pinned) & (frame[column] > 0))].copy()


def candidates(conn, now, *, settings=None, pinned=frozenset()):
    """Wallets to screen: the top SCREEN_TOP directional wallets per segment by 30-day PnL, plus pins."""
    settings = settings or config()
    found = base(conn, now, settings, pinned)
    if found is None:
        return []
    frame = found[3]
    # Wallets already screened as bots (and still fresh) do not take candidate places.
    known_bots = {a for a, r in screen.results(conn).items()
                  if r['style'] == 'bot' and r['screened_at'] is not None and r['screened_at'] > now - screen.MAX_AGE}
    vaults = {r[0] for r in conn.execute("SELECT lower(address) FROM wallets WHERE role = 'vault'").fetchall()}
    chosen = set()
    for segment, column in (('crypto', 'crypto_notional_7d'), ('equity_macro', 'equity_notional_7d')):
        members = segment_members(frame, settings, pinned, column)
        # Only wallets that could be ranked take a screen place.
        members = members[members['class'].eq('directional') & (members.pnl_30d > 0) & (members.pnl_all > 0)
                          & ~members.address.isin(known_bots | vaults)]
        if segment == 'equity_macro':
            members = members[members.equity_share.fillna(0).ge(EQUITY_MIN_SHARE)
                              | members.equity_notional_7d.fillna(0).ge(EQUITY_MIN_NOTIONAL)]
        chosen |= set(members.sort_values(['pnl_30d', 'address'], ascending=[False, True])
                      .head(SCREEN_TOP).address)
    return sorted(chosen | (set(frame.address) & set(pinned)))


def clean(value):
    """JSON-safe scalar: NaN and NaT become None, timestamps ISO strings, numpy types plain."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if hasattr(value, 'item'):
        return value.item()
    return value


def not_ranked(record, screened, segment='crypto'):
    """Why an otherwise directional wallet is not ranked, or None when it is eligible."""
    if segment == 'equity_macro' and not (
            (record.get('equity_share') or 0) >= EQUITY_MIN_SHARE
            or (record.get('equity_notional_7d') or 0) >= EQUITY_MIN_NOTIONAL):
        return 'Mainly a crypto trader (under 20% and under $250k of 7-day volume in HIP-3)'
    if not screened:
        return 'Not screened (outside the top 80 by 30-day PnL, or not yet screened)'
    if record['class'] == 'bot':
        return 'Bot: more than 300 orders a day'
    if not (record.get('pnl_all') is not None and not pd.isna(record['pnl_all']) and record['pnl_all'] > 0):
        return 'All-time PnL not positive'
    if not (screened.get('closes') or 0) >= MIN_CLOSES:
        return f'Fewer than {MIN_CLOSES} closing orders in 7 days'
    return None


SCREEN_KEYS = ('orders_per_day', 'taker_share', 'markets', 'closes', 'win_rate', 'profit_factor',
               'avg_win', 'avg_loss', 'closed_pnl', 'style', 'capped', 'screened_at')


def compute(conn, now, *, settings=None, pinned=frozenset()):
    """Return wallet_scores rows as of `now` (no writes)."""
    settings = settings or config()
    found = base(conn, now, settings, pinned)
    if found is None:
        return []
    day, start, top, frame = found
    screens = screen.results(conn)
    stats = trade_stats(conn, now)
    roles = {r[0]: (r[1], r[2]) for r in conn.execute(
        'SELECT lower(address), role, role_master FROM wallets WHERE role IS NOT NULL').fetchall()}
    frame.loc[frame.address.map(lambda a: roles.get(a, (None,))[0] == 'vault'), 'class'] = 'vault'
    frame['screened'] = frame.address.map(lambda a: screens.get(a))
    is_bot = frame.screened.map(lambda r: bool(r) and r['style'] == 'bot')
    frame.loc[frame['class'].eq('directional') & is_bot, 'class'] = 'bot'
    note = (f'Leaderboard {day} (30-day PnL, all venues); segment from public stream trades '
            f'{start + pd.Timedelta(days=1)} to {now.date()}')
    rows = []
    for segment, column in (('crypto', 'crypto_notional_7d'), ('equity_macro', 'equity_notional_7d')):
        members = segment_members(frame, settings, pinned, column)
        members['screen_note'] = [
            not_ranked(record, record['screened'], segment) if record['class'] in ('directional', 'bot') else None
            for record in members.to_dict('records')]
        ranked = members[members['class'].eq('directional') & (members.pnl_30d > 0)
                         & members.screen_note.isna()]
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
                           coverage_note=note, method='simple', screen_note=record['screen_note'],
                           role=roles.get(record['address'], (None, None))[0],
                           master=roles.get(record['address'], (None, None))[1])
            screened = record['screened']
            if screened:
                metrics.update({key: clean(screened.get(key)) for key in SCREEN_KEYS},
                               closes_7d=clean(screened.get('closes')), markets_7d=clean(screened.get('markets')),
                               stats_source='screen')
            elif record['address'] in stats:
                metrics.update(stats[record['address']], stats_source='stored fills')
            rows.append(dict(date=now.date(), address=record['address'], segment=segment,
                             quality_rank=None, tradytics_rank=rank,
                             covered_from=now - pd.Timedelta(days=30), covered_to=now,
                             followed=(rank is not None and rank <= FOLLOWED_PER_SEGMENT)
                             or record['address'] in pinned,
                             control_cohort=False, control=False, metrics=json.dumps(metrics),
                             as_of=now, **{'class': record['class']}, underwater=None,
                             ceiling_hit=None, venue_count=None))
    return rows


ROLE_ROUNDS = 3  # excluding a vault lets another wallet into the top 30, whose role is then checked


def check_roles(client, addresses, now):
    """Hyperliquid userRole for followed wallets (vault, subAccount, user); errors are skipped."""
    from cdash.wallets.role import role
    rows = []
    for address in addresses:
        try:
            record = role(client, address, now=now, cache={})
        except Exception as error:  # one wallet's failure must not stop the ranking
            LOG.warning('Role check failed for %s: %s', address, error)
            continue
        rows.append(dict(address=address.lower(), role=record['role'], role_checked_at=now,
                         role_master=record.get('master')))
    return rows


def run(paths, now, *, client=None, deadline_s=SCREEN_DEADLINE_S, clock=None):
    """Screen candidates, rank, write and publish. Returns an exit code (0 ok, 3 no inputs)."""
    import time

    from cdash.ops.budget import Budget
    from cdash.pipeline.tick import publish
    from cdash.sources.hyperliquid import Hyperliquid
    clock = clock or time.monotonic
    paths.ensure()
    pinned = pins(paths, now)
    with run_lock(paths, 'wallets-rank'):
        with market.write_session(paths, 'wallets-rank') as conn:
            market.run_migrations(conn)
            todo = screen.stale(conn, candidates(conn, now, pinned=pinned), now)
        if todo:
            client = client or Hyperliquid(Budget(paths, priority='hourly', part='wallets-screen'))
            screened = screen.fetch(client, todo, now, deadline=clock() + deadline_s, clock=clock)
            with market.write_session(paths, 'wallets-rank') as conn:
                good, failed = screen.write(conn, screened)
            LOG.info('Screened %s wallets (%s failed) of %s due', good, failed, len(todo))
        for _ in range(ROLE_ROUNDS):
            with market.write_session(paths, 'wallets-rank') as conn:
                followed = {r['address'] for r in compute(conn, now, pinned=pinned) if r['followed']}
                known = {r[0] for r in conn.execute(
                    'SELECT lower(address) FROM wallets WHERE role_checked_at > ?',
                    [now - pd.Timedelta(days=30)]).fetchall()}
            missing = sorted(followed - known)
            if not missing:
                break
            client = client or Hyperliquid(Budget(paths, priority='hourly', part='wallets-screen'))
            checked = check_roles(client, missing, now)
            if not checked:
                break
            with market.write_session(paths, 'wallets-rank') as conn:
                market.upsert(conn, 'wallets', pd.DataFrame(checked), ['address'])
            LOG.info('Checked roles of %s followed wallets: %s vaults', len(checked),
                     sum(r['role'] == 'vault' for r in checked))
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
