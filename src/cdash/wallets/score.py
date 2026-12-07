"""Daily, resumable wallet scoring. Fetch outside locks; commit twenty wallets at a time."""

import hashlib
import json
import logging
import math
import time
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from cdash.ops.budget import Budget
from cdash.ops.locks import run_lock
from cdash.serving.artifacts import build
from cdash.serving.publish import Artifact, publish
from cdash.sources.hyperliquid import Hyperliquid, SourceFailure, request_weight, timestamp
from cdash.store import app_db, market
from cdash.wallets.common import milliseconds, order_id, perp_fills, segment_of, ts
from cdash.wallets.fetch import WalletFetcher
from cdash.wallets.funding import estimate_funding
from cdash.wallets.metrics import metrics
from cdash.wallets.pnl import daily_series
from cdash.wallets.trips import round_trips

SEGMENTS = ('crypto', 'equity_macro')
LOG = logging.getLogger(__name__)


class ConsensusConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    min_wallets: int = Field(3, ge=1)
    notional_usd: float = Field(1000000, gt=0)


class WalletConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', allow_inf_nan=False)
    consensus_event: ConsensusConfig = Field(default_factory=ConsensusConfig)
    stream_notional: float = Field(25000, gt=0)
    stream_days: int = Field(7, ge=1)
    leaderboard_pnl_count: int = Field(200, ge=1)
    leaderboard_roi_count: int = Field(50, ge=1)
    leaderboard_account_value: float = Field(10000, ge=0)
    maker_share: float = Field(.6, gt=0, le=1)
    orders_per_day: int = Field(200, ge=1)
    hedger_markets: int = Field(5, ge=1)
    hedger_direction_share: float = Field(.8, ge=.5, le=1)
    hedger_trips_per_day: float = Field(1, gt=0)
    hedger_pnl_tolerance: float = Field(.2, ge=0, le=1)
    vaults: list[str]
    quality_trips: int = Field(10, ge=1)
    quality_active_days: int = Field(10, ge=1)
    quality_pnl: float = Field(5000, gt=0)
    followed_per_segment: int = Field(50, ge=0, le=50)
    minimum_hold_hours: float = Field(2, ge=2)
    control_per_segment: int = Field(25, ge=0, le=25)
    scoring_weight_per_minute: int = Field(400, ge=120, le=400)
    max_weight_per_run: int = Field(120000, ge=120)
    rescreen_notional_multiplier: float = Field(2, gt=1)
    window_days: int = Field(30, ge=30, le=30)

    @field_validator('vaults')
    @classmethod
    def addresses(cls, values):
        for value in values:
            if len(value) != 42 or not value.startswith('0x'):
                raise ValueError('Invalid vault address')
            int(value[2:], 16)
        return [v.lower() for v in values]


def load_config(path=None):
    path = path or Path(__file__).resolve().parents[3] / 'config/wallets.yaml'
    return WalletConfig.model_validate(yaml.safe_load(Path(path).read_text()))


class PacedBudget:
    """An additional job-local rolling ceiling; shared admission and 429 remain global."""
    def __init__(self, shared, capacity, *, clock=time.monotonic, sleep=time.sleep):
        self.shared, self.capacity, self.clock, self.sleep = shared, capacity, clock, sleep
        self.events = []

    def take(self, weight):
        while True:
            now = self.clock()
            self.events = [(t, w) for t, w in self.events if t > now - 60]
            if sum(w for _, w in self.events) + weight <= self.capacity:
                self.shared.take(weight)
                self.events.append((self.clock(), weight))
                return True
            self.sleep(max(.001, self.events[0][0] + 60 - now))

    def backoff_429(self, *args):
        return self.shared.backoff_429(*args)


class RunExhausted(Exception):
    """The next response's maximum cost cannot fit in the remaining run budget."""


class RunBudget:
    def __init__(self, shared, maximum):
        self.shared, self.maximum, self.spent = shared, maximum, 0

    def begin_request(self, kind):
        maximum_rows = {'userFills': 2000, 'userFillsByTime': 2000, 'userFunding': 500}
        if self.spent + request_weight(kind, maximum_rows.get(kind, 0)) > self.maximum:
            raise RunExhausted

    def take(self, weight):
        self.shared.take(weight)
        self.spent += weight

    def backoff_429(self, *args):
        return self.shared.backoff_429(*args)


def pool(conn, pins, *, now, config):
    now = timestamp(now)
    rows = conn.execute('''SELECT address FROM wallet_activity WHERE date >= ? AND date <= ?
        AND (last_ts IS NULL OR last_ts <= ?) GROUP BY address HAVING sum(notional_usd)>=?''',
        [(now - pd.Timedelta(days=config.stream_days - 1)).date(), now.date(), now,
         config.stream_notional]).fetchall()
    result = {r[0].lower(): 'stream' for r in rows}
    board = conn.execute('''SELECT address, account_value, windows FROM leaderboard_daily
        WHERE date=(SELECT max(date) FROM leaderboard_daily WHERE date<=?
        AND (observed_at IS NULL OR observed_at<=?))
        AND (observed_at IS NULL OR observed_at<=?)''', [now.date(), now, now]).fetchall()
    for metric, count in [('pnl', config.leaderboard_pnl_count),
                          ('roi', config.leaderboard_roi_count)]:
        eligible = []
        for address, value, windows in board:
            score = json.loads(windows or '{}').get('month', {}).get(metric)
            if value is not None and value >= config.leaderboard_account_value and score is not None:
                eligible.append((float(score), address.lower()))
        for _, address in sorted(eligible, key=lambda r: (-r[0], r[1]))[:count]:
            result[address] = 'leaderboard'
    result.update({p: 'pinned' for p in pins})
    return result


def screen(fills, *, now, config):
    rows = perp_fills(fills, now=now)
    notional = sum(r['px'] * r['sz'] for r in rows)
    maker = sum(r['px'] * r['sz'] for r in rows if not r['crossed'])
    orders = {}
    for row in rows:
        orders.setdefault(order_id(row), ts(row['time']).date())
    days = len({ts(r['time']).date() for r in rows})
    return bool(notional and maker / notional >= config.maker_share or
                days and len(orders) / days >= config.orders_per_day)


def classify(address, role, is_mm, positions, values, config):
    if address in config.vaults or role == 'vault':
        return 'vault'
    if is_mm:
        return 'mm_hft'
    gross = sum(abs(p['notional_usd']) for p in positions)
    long = sum(max(0, p['notional_usd']) for p in positions)
    adjusted = values.get('market_adjusted_pnl')
    # Interpret ±20% around zero relative to gross exposure; documented USD denominator.
    if (len({p['instrument'] for p in positions if p['size']}) >= config.hedger_markets
            and gross and max(long, gross - long) / gross >= config.hedger_direction_share
            and values['trips_closed'] / config.window_days < config.hedger_trips_per_day
            and adjusted is not None and abs(adjusted) <= config.hedger_pnl_tolerance * gross):
        return 'hedger'
    return 'directional'


def rank(rows, config):
    """Ranks are independent per segment; undefined quality components cannot rank."""
    for row in rows:
        row.update(quality_rank=None, tradytics_rank=None, followed=False, control=False,
                   control_cohort=False)
    for segment in SEGMENTS:
        group = [r for r in rows if r['segment'] == segment]
        trad = [r for r in group if not r['metrics'].get('screened_out') and r['class'] != 'mm_hft' and
                r['metrics']['realized_pnl'] > 0 and r['metrics']['trips_closed'] >= 5 and
                r['metrics'].get('maker_share') is not None and
                r['metrics']['maker_share'] < .6]
        for i, row in enumerate(sorted(trad, key=lambda r: (-r['metrics']['realized_pnl'],
                                                           r['address'])), 1):
            row['tradytics_rank'] = i
        quality, components = [], []
        for row in group:
            m = row['metrics']
            if (m.get('screened_out') or row['class'] != 'directional' or row['underwater'] or
                    m['trips_closed'] < config.quality_trips or
                    m['active_days'] < config.quality_active_days or m['pnl'] < config.quality_pnl):
                continue
            values = [m.get('market_adjusted_sharpe'), m.get('profitable_day_share'),
                      m.get('profit_factor'), math.log(m['pnl']),
                      None if m.get('best_trip_share') is None else 1 - m['best_trip_share'],
                      -m['max_drawdown'] / m['pnl']]
            if any(v is None or not math.isfinite(v) for v in values):
                continue
            values[2] = min(values[2], 10)
            quality.append(row)
            components.append(values)
        if quality:
            scores = pd.DataFrame(components).rank(pct=True).mean(axis=1)
            for i, index in enumerate(sorted(range(len(quality)),
                                            key=lambda j: (-scores[j], quality[j]['address'])), 1):
                quality[index]['quality_rank'] = i
    return rows


def estimate_weight(rows, market_venues, config):
    """Observed fills per active five-minute bucket; full-page ceiling for a busy bucket.

    Positions use actual venue counts, event fills use the twenty most expensive
    wallets, and the hourly sweep includes every unique followed/control address.
    """
    wallets = {}
    for r in rows:
        if r['followed'] or r['control']:
            m = r['metrics']
            value = (r['venue_count'], m.get('tick_fill_weight', 25),
                     m.get('sweep_fill_weight', 25))
            old = wallets.get(r['address'], (0, 0, 0))
            wallets[r['address']] = tuple(max(x, y) for x, y in zip(old, value, strict=True))
    return (config.scoring_weight_per_minute + market_venues * 40 / 5 +
            sum(v[0] for v in wallets.values()) * 2 / 5 +
            sum(sorted((v[1] for v in wallets.values()), reverse=True)[:20]) / 5 +
            sum(v[2] for v in wallets.values()) / 60)


def select_sets(rows, pins, cohort, *, now, config, market_venues):
    for segment in SEGMENTS:
        group = [r for r in rows if r['segment'] == segment]
        for row in group:
            m = row['metrics']
            row['followed'] = row['address'] in pins or bool(
                row['quality_rank'] is not None and
                row['quality_rank'] <= config.followed_per_segment and
                (m.get('median_holding_hours') or 0) >= config.minimum_hold_hours)
        if cohort is None:
            candidates = [r for r in group if r['class'] == 'directional' and not r['metrics'].get('screened_out') and not r['followed']]
            candidates.sort(key=lambda r: hashlib.sha256(
                f'{now:%Y-%m}:{segment}:{r["address"]}'.encode()).digest())
            chosen = {r['address'] for r in candidates[:config.control_per_segment]}
        else:
            chosen = cohort.get(segment, set())
        for row in group:
            row['control'] = row['address'] in chosen and not row['followed']
            row['metrics']['monthly_control_member'] = row['address'] in chosen
            row['metrics']['control_suspended_for_budget'] = False
    original = sum(r['followed'] for r in rows)
    removable = sorted([r for r in rows if r['followed'] and r['address'] not in pins],
                       key=lambda r: (-(r['quality_rank'] or 0), r['address']))
    while estimate_weight(rows, market_venues, config) > 800 and removable:
        removable.pop(0)['followed'] = False
    # Controls consume the same budget. Keep monthly membership, suspend polling if necessary.
    controls = sorted([r for r in rows if r['metrics'].get('monthly_control_member')], key=lambda r: r['address'], reverse=True)
    while estimate_weight(rows, market_venues, config) > 800 and controls:
        suspended = controls.pop(0)
        suspended['control'] = False
        suspended['metrics']['control_suspended_for_budget'] = True
    for row in rows:
        row['control_cohort'] = row['control']
    return original - sum(r['followed'] for r in rows)


def _put(conn, table, rows, keys):
    if rows:
        market.upsert(conn, table, pd.DataFrame(rows), keys)


def _json(value):
    return json.dumps(value, allow_nan=False, default=str)


def _inputs(paths, address, now):
    with market.connect(paths) as conn:
        fills = [json.loads(r[0]) for r in conn.execute(
            'SELECT raw FROM wallet_fills WHERE address=? AND ts<=? AND raw IS NOT NULL',
            [address, now]).fetchall()]
        funding = [json.loads(r[0]) for r in conn.execute(
            'SELECT raw FROM wallet_funding WHERE address=? AND ts<=? AND raw IS NOT NULL',
            [address, now]).fetchall()]
        accounts = conn.execute('SELECT * FROM wallet_accounts WHERE address=? AND ts<=?',
                                [address, now]).df()
        venues = conn.execute('''SELECT DISTINCT instrument_id FROM wallet_activity
            WHERE address=? AND date>=? AND date<=? AND (last_ts IS NULL OR last_ts<=?)''',
            [address, (now - pd.Timedelta(days=7)).date(), now.date(), now]).fetchall()
        cache = conn.execute('SELECT role, role_checked_at, role_master FROM wallets WHERE address=?',
                             [address]).fetchone()
        benchmarks = conn.execute('''SELECT instrument_id, ts, close FROM candles
            WHERE instrument_id IN ('hl:BTC', 'hl:xyz:SP500') AND interval='1d'
            AND ts + INTERVAL 1 DAY <= ? ORDER BY ts''', [now]).df()
        current_marks = conn.execute('''SELECT instrument_id, ts, mark_px AS close
            FROM market_snapshots WHERE instrument_id IN ('hl:BTC', 'hl:xyz:SP500')
            AND ts>=? AND ts<=? QUALIFY row_number() OVER
            (PARTITION BY instrument_id ORDER BY ts DESC)=1''', [now.normalize(), now]).df()
        # Today's partial benchmark return uses a recorded mark, never an unclosed candle.
        if not current_marks.empty:
            current_marks['ts'] = now.normalize()
            benchmarks = pd.concat([benchmarks, current_marks], ignore_index=True)
    return fills, funding, accounts, venues, cache, benchmarks


def score_wallet(paths, address, discovery, *, now, config, client, historical=False, privileged=False):
    start = now.normalize() - pd.Timedelta(days=config.window_days - 1)
    old, old_funding, previous, activity, cached, benchmarks = _inputs(paths, address, now)
    cache = {}
    if cached and cached[0] and cached[1]:
        cache[address] = dict(role=cached[0], checked_at=cached[1], master=cached[2])
    fetcher = WalletFetcher(client, now=now, role_cache=cache)
    cursor = max([milliseconds(start), *(int(r['time']) for r in old)])
    # New candidates get one newest page, reused for screen and history when sufficient.
    def parse_page(payload):
        if not isinstance(payload, list) or len(payload) > 2000:
            raise ValueError('Invalid fills screen page')
        perp_fills(payload, now=now)
        return payload

    if old:
        raw_page = client.request('userFillsByTime', user=address, startTime=cursor,
                                  endTime=milliseconds(now), aggregateByTime=False, parser=parse_page)
    else:
        raw_page = client.request('userFills', user=address, parser=parse_page)
    initial = perp_fills(raw_page, now=now)
    page = None
    is_mm = screen(initial, now=now, config=config)
    fills = perp_fills([*old, *initial], now=now)
    window = [r for r in fills if r['time'] >= milliseconds(start)]
    reason = 'mm_hft' if is_mm else None
    complete_screen = len(raw_page) < 2000 or (initial and initial[0]['time'] <= milliseconds(start))
    screen_trips = [] if is_mm else round_trips(address, window, now=now)
    closed = sum(t['close_ts'] is not None and not t['partial'] and not t['coverage_gap']
                 for t in screen_trips)
    days = len({ts(r['time']).date() for r in window})
    if not old and not privileged and complete_screen and not reason:
        if not window:
            reason = 'no_activity_in_window'
        elif closed < config.quality_trips:
            reason = 'fewer_than_10_closed_trips'
        elif days < config.quality_active_days:
            reason = 'fewer_than_10_active_days'
    if reason:
        segments = {segment_of(r['coin']) for r in fills} or {'crypto'}
        values = dict(screened_out=reason, screen_scope='wallet newest fill page',
                      trips_closed=None if is_mm else closed, active_days=days,
                      realized_pnl=sum(r['closedPnl'] for r in window), pnl=None,
                      maker_share=(sum(r['px']*r['sz'] for r in window if not r['crossed']) /
                                   sum(r['px']*r['sz'] for r in window)) if window else None,
                      distinct_orders=len({order_id(r) for r in window}),
                      funding_source='not_fetched_screened_out')
        scores = [dict(date=now.date(), as_of=now, address=address, segment=segment,
                       metrics=dict(values), **{'class': 'mm_hft' if is_mm else 'directional'},
                       underwater=False, venue_count=max(1, len({r['coin'].split(':')[0]
                           if ':' in r['coin'] else '' for r in fills})), ceiling_hit=False)
                  for segment in sorted(segments)]
        return dict(wallet=dict(address=address, last_seen_at=now, discovery_source=discovery,
                                **{'class': scores[0]['class']}), scores=scores,
                    fills=[], funding=[], trips=[], daily=[], positions=[], accounts=[], incomplete=False)
    coins = {r['coin'] for r in fills} | {r[0].removeprefix('hl:') for r in activity}
    venues = {c.split(':')[0] if ':' in c else '' for c in coins} or {''}
    venues.update(previous.dex.unique() if not previous.empty else [])
    accounts = []
    if historical:
        # Current-state endpoints cannot be backdated. Require observations at the cutoff.
        for dex in sorted(venues):
            match = previous[(previous.dex == dex) & (previous.ts == now)]
            if match.empty:
                raise SourceFailure('Historical account snapshot unavailable')
            with market.connect(paths) as conn:
                positions = conn.execute('SELECT * FROM wallet_positions WHERE address=? AND ts=?',
                                         [address, now]).df().to_dict('records')
            positions = [p for p in positions if
                         (p['instrument'].removeprefix('hl:').split(':')[0]
                          if ':' in p['instrument'].removeprefix('hl:') else '') == dex]
            accounts.append(dict(address=address, dex=dex, ts=now,
                                 account_value=float(match.iloc[0].account_value), positions=positions))
        record = cache.get(address)
        if not record or not now - pd.Timedelta(days=30) < timestamp(record['checked_at']) <= now:
            raise SourceFailure('Historical role unavailable')
    else:
        accounts = [fetcher.positions(address, dex) for dex in sorted(venues)]
        record = fetcher.role(address)
    if not is_mm:
        if old:
            page = fetcher.fills_since(address, cursor, initial_page=raw_page)
            fills = perp_fills([*fills, *page.rows], now=now)
        if not old and len(raw_page) >= 2000 and (not initial or min(r['time'] for r in initial) > milliseconds(start)):
            page = fetcher.fills_since(address, milliseconds(start))
            fills = perp_fills([*fills, *page.rows], now=now)
        with market.connect(paths) as conn:
            funding, missing = estimate_funding(conn, fills, start=start, now=now)
        missing.extend(sorted({p['instrument'].removeprefix('hl:') + ': position_history'
                               for a in accounts for p in a['positions'] if p['size']
                               and p['instrument'].removeprefix('hl:') not in {r['coin'] for r in fills}}))
        funding_source = 'estimated_from_positions'
        if privileged or missing:
            # Estimated rows are never treated as an API paging cursor.
            actual = [r for r in old_funding if r.get('source') != 'estimated_from_positions']
            funds = fetcher.funding_since(address, max(
                [milliseconds(start), *(int(r['time']) for r in actual)]))
            if not funds.complete:
                raise SourceFailure('Funding coverage incomplete')
            funding = [*actual, *funds.rows]
            funding_source = 'userFunding: ' + ('followed_or_pinned' if privileged else
                                               'missing_history ' + ', '.join(missing))
    else:
        funding, missing, funding_source = [], [], 'not_fetched_screened_out'
    # Paging may reveal another venue; fetch it before computing segment totals.
    more = {r['coin'].split(':')[0] if ':' in r['coin'] else '' for r in fills} - venues
    if more and historical:
        raise SourceFailure('Historical venue snapshot unavailable')
    accounts.extend(fetcher.positions(address, dex) for dex in sorted(more))
    positions = [p for a in accounts for p in a['positions']]
    numbers = [a['account_value'] for a in accounts]
    numbers.extend(p[key] for p in positions for key in
                   ('size', 'entry', 'notional_usd', 'unrealized_pnl', 'leverage', 'liquidation_price')
                   if p[key] is not None)
    if not all(math.isfinite(value) for value in numbers):
        raise SourceFailure('Nonfinite account snapshot')
    trips = round_trips(address, fills, funding, now=now)
    scores, daily = [], []
    for segment in SEGMENTS:
        segment_accounts = [a for a in accounts if ('equity_macro' if a['dex'] else 'crypto') == segment]
        if not segment_accounts:
            continue
        ps = [p for a in segment_accounts for p in a['positions']]
        unrealized = sum(p['unrealized_pnl'] for p in ps)
        value = sum(a['account_value'] for a in segment_accounts)
        dexes = {a['dex'] for a in segment_accounts}
        observed = previous[previous.dex.isin(dexes)].copy() if not previous.empty else previous
        baseline = observed[(observed.ts <= start) &
                            (observed.ts >= start - pd.Timedelta(days=1))] if not observed.empty else observed
        if not baseline.empty:
            baseline = baseline.sort_values('ts').drop_duplicates('dex', keep='last')
        initial_mark = (float(baseline.unrealized_pnl.sum()) if
                        not baseline.empty and set(baseline.dex) == dexes else None)
        marks = {}
        if not observed.empty:
            observed['date'] = pd.to_datetime(observed.ts, utc=True).dt.date
            for day, observations in observed[observed.ts >= start].groupby('date'):
                latest = observations.sort_values('ts').drop_duplicates('dex', keep='last')
                if set(latest.dex) == dexes:
                    marks[day] = float(latest.unrealized_pnl.sum())
        frame = daily_series(address, fills, funding, start=start, now=now, segment=segment,
                             end_unrealized=unrealized, account_value=value,
                             start_unrealized=initial_mark, daily_marks=marks)
        benchmark_id = 'hl:BTC' if segment == 'crypto' else 'hl:xyz:SP500'
        b = benchmarks[benchmarks.instrument_id == benchmark_id].copy()
        returns = None
        if not b.empty:
            b['date'] = pd.to_datetime(b.ts, utc=True).dt.date
            returns = b.set_index('date')['close'].pct_change(fill_method=None)
        exposures = [sum(abs(p['notional_usd']) for p in ps)]
        if not observed.empty:
            for _, observations in observed[observed.ts >= start].groupby('date'):
                latest = observations.sort_values('ts').drop_duplicates('dex', keep='last')
                if set(latest.dex) == dexes and latest.gross_exposure.notna().all():
                    exposures.append(float(latest.gross_exposure.sum()))
        exposure = float(np.mean(exposures))
        m = metrics(trips, frame, fills, now=now, segment=segment, benchmark=returns,
                    average_exposure=exposure or None, end_unrealized=unrealized,
                    account_value=value)
        m['funding_source'] = funding_source
        m['funding_missing_history'] = missing
        m['market_adjusted_sharpe'] = None
        if m['beta'] is not None and returns is not None:
            adjusted = frame.pnl.to_numpy() - m['beta'] * exposure * returns.reindex(frame.date).to_numpy()
            if np.std(adjusted, ddof=1) > 0 and m['active_days'] >= config.quality_active_days:
                m['market_adjusted_sharpe'] = float(np.mean(adjusted) / np.std(adjusted, ddof=1) * math.sqrt(365))
        recent = [r for r in fills if r['time'] >= milliseconds(now - pd.Timedelta(days=1))]
        buckets = {}
        hours = {}
        for r in recent:
            buckets[r['time'] // 300000] = buckets.get(r['time'] // 300000, 0) + 1
            hours[r['time'] // 3600000] = hours.get(r['time'] // 3600000, 0) + 1
        m['tick_fill_weight'] = request_weight('userFillsByTime', min(2000, max(buckets.values(), default=0)))
        m['sweep_fill_weight'] = request_weight('userFillsByTime', min(2000, max(hours.values(), default=0)))
        m['coverage_note'] = ('Initial unrealized mark unavailable; marked PnL is provisional'
                              if initial_mark is None else 'Latest observed daily marks; baseline no older than one day')
        m['baseline_observed_at'] = None if baseline.empty else str(baseline.ts.min())
        m['average_exposure'] = exposure
        m['exposure_source'] = 'Mean observed daily gross position notional'
        # Incomplete marked PnL cannot satisfy a marked quality gate.
        if initial_mark is None or not m['daily_marks_complete']:
            m['market_adjusted_sharpe'] = None
        window = [r for r in fills if r['time'] >= milliseconds(start)
                  and segment_of(r['coin']) == segment]
        scores.append(dict(date=now.date(), as_of=now, address=address, segment=segment,
                           metrics=m, **{'class': classify(address, record['role'], is_mm, ps, m, config)},
                           underwater=m['underwater'], ceiling_hit=bool(page and page.ceiling_hit),
                           covered_from=ts(min(r['time'] for r in window)) if window else None,
                           covered_to=ts(max(r['time'] for r in window)) if window else None,
                           venue_count=len(accounts)))
        daily.extend(frame.to_dict('records'))
    wallet = dict(address=address, last_seen_at=now, discovery_source=discovery,
                  **{'class': next((r['class'] for r in scores if r['class'] != 'directional'), 'directional')},
                  role=record['role'], role_checked_at=record['checked_at'],
                  role_master=record.get('master'))
    return dict(wallet=wallet, scores=scores, fills=fills, funding=funding,
                trips=trips, daily=daily, positions=positions, accounts=accounts,
                incomplete=bool(page and not page.complete) or bool(trips.gaps))


def commit_batch(paths, batch, now):
    with market.write_session(paths, 'wallets-score') as conn:
        conn.execute('BEGIN')
        try:
            for result in batch:
                address = result['wallet']['address']
                _put(conn, 'wallets', [result['wallet']], ['address'])
                conn.execute('UPDATE wallets SET first_seen_at=coalesce(first_seen_at, ?) WHERE address=?',
                             [now, address])
                _put(conn, 'wallet_fills', [dict(address=address, tid=str(r['tid']),
                     ts=ts(r['time']), instrument='hl:' + r['coin'], oid=str(r['oid']),
                     side=r['side'], price=r['px'], size=r['sz'], fee=r['fee'],
                     closed_pnl=r['closedPnl'], raw=_json(r)) for r in result['fills']], ['address', 'tid'])
                funds = {(r['time'], r['delta']['coin']): r for r in result['funding']}
                _put(conn, 'wallet_funding', [dict(address=address, ts=ts(r['time']),
                     instrument='hl:' + r['delta']['coin'], amount=float(r['delta']['usdc']),
                     raw=_json(r)) for r in funds.values()], ['address', 'ts', 'instrument'])
                for table, key in [('trips', ['address', 'instrument', 'open_ts', 'open_tid']),
                                   ('daily', ['address', 'date', 'segment']),
                                   ('positions', ['ts', 'address', 'instrument'])]:
                    _put(conn, 'wallet_' + table, result[table], key)
                _put(conn, 'wallet_accounts', [dict(ts=now, address=address, dex=a['dex'],
                     account_value=a['account_value'],
                     gross_exposure=sum(abs(p['notional_usd']) for p in a['positions']),
                     unrealized_pnl=sum(p['unrealized_pnl'] for p in a['positions']))
                     for a in result['accounts']], ['ts', 'address', 'dex'])
                _put(conn, 'wallet_scores', [{**r, 'metrics': _json(r['metrics'])}
                     for r in result['scores']], ['date', 'address', 'segment'])
                conn.execute('INSERT INTO wallet_score_progress VALUES (?, ?) ON CONFLICT DO NOTHING',
                             [now, address])
                if result['incomplete']:
                    _event(conn, now, address, 'Fill ceiling, stalled paging or position continuity gap')
            conn.execute('DELETE FROM wallet_fills WHERE ts < ?', [now - pd.Timedelta(days=45)])
            conn.execute('DELETE FROM wallet_funding WHERE ts < ?', [now - pd.Timedelta(days=45)])
            conn.execute('COMMIT')
        except BaseException:
            conn.execute('ROLLBACK')
            raise


def _event(conn, now, source, message):
    _put(conn, 'quality_events', [dict(run_id='wallets-score:' + now.isoformat(),
         source='hl:wallet:' + source, ts=now, severity='warning', stage='wallets-score',
         message=message)], ['run_id', 'source', 'ts'])


def persistence(conn, now):
    rows = []
    for segment in SEGMENTS:
        current = {r[0] for r in conn.execute('''SELECT address FROM wallet_scores
            WHERE date=? AND segment=? AND quality_rank<=50 AND as_of<=?''',
            [now.date(), segment, now]).fetchall()}
        for (day,) in conn.execute('SELECT DISTINCT date FROM wallet_scores WHERE date<=?',
                                   [now.date()]).fetchall():
            old = {r[0] for r in conn.execute('''SELECT address FROM wallet_scores
                WHERE date=? AND segment=? AND quality_rank<=50 AND as_of<=?''',
                [day, segment, now]).fetchall()}
            values = {}
            for name, target in [('week_share', pd.Timestamp(day) + pd.Timedelta(days=7)),
                                 ('month_share', pd.Timestamp(day) + pd.DateOffset(months=1))]:
                future = current if target.date() == now.date() else {
                    r[0] for r in conn.execute('''SELECT address FROM wallet_scores
                        WHERE date=? AND segment=? AND quality_rank<=50 AND as_of<=?''',
                        [target.date(), segment, now]).fetchall()}
                observed = conn.execute('SELECT count(*) FROM wallet_scores WHERE date=? AND segment=? AND as_of<=?',
                                        [target.date(), segment, now]).fetchone()[0]
                values[name] = len(old & future) / len(old) if old and observed else None
            rows.append(dict(date=day, segment=segment, **values,
                             note='Awaiting ranked history' if None in values.values() else 'Observed overlap'))
    _put(conn, 'wallet_rank_persistence', rows, ['date', 'segment'])


def schedule(conn, candidates, pins, *, now, config):
    """Priority tiers, then oldest coverage, then source rank; fresh screens cool down."""
    latest = conn.execute("""SELECT address, as_of, metrics, followed, control_cohort
        FROM wallet_scores WHERE as_of<=? QUALIFY row_number() OVER
        (PARTITION BY address ORDER BY as_of DESC, followed DESC, control_cohort DESC)=1""", [now]).fetchall()
    prior = {a: (timestamp(t), json.loads(m or '{}'), f, c) for a, t, m, f, c in latest}
    activity_rows = conn.execute("""SELECT address, sum(notional_usd), max(last_ts) FROM wallet_activity
        WHERE date>=? AND date<=? AND (last_ts IS NULL OR last_ts<=?) GROUP BY address""",
        [(now-pd.Timedelta(days=6)).date(), now.date(), now]).fetchall()
    activity = {a: value for a, value, _ in activity_rows}
    last_active = {a: at for a, _, at in activity_rows}
    board = {a: float(json.loads(w or '{}').get('month', {}).get('pnl') or 0)
             for a, w in conn.execute("""SELECT address, windows FROM leaderboard_daily
                 WHERE date=(SELECT max(date) FROM leaderboard_daily WHERE date<=?
                     AND (observed_at IS NULL OR observed_at<=?))
                 AND (observed_at IS NULL OR observed_at<=?)""",
                 [now.date(), now, now]).fetchall()}
    privileged = pins | {a for a, (_, _, f, _) in prior.items() if f}
    tracked = privileged | {a for a, (_, _, _, c) in prior.items() if c}
    for a in tracked:
        candidates.setdefault(a, 'previously followed or control')
    cooling = set()
    for a, (when, m, _, _) in prior.items():
        newly_active = (last_active.get(a) is not None and last_active[a] > when
                        and activity.get(a, 0) >= max(config.stream_notional,
                            m.get('screen_notional', 0)) * config.rescreen_notional_multiplier)
        if (a not in pins and m.get('screened_out') and when > now-pd.Timedelta(days=7)
                and not newly_active):
            cooling.add(a)
    def priority(a):
        tier = 0 if a in pins else 1 if a in tracked or candidates[a] == 'control cohort' else 2 if candidates[a] == 'leaderboard' else 3
        # Unvisited and older wallets lead each tier so daily caps rotate coverage.
        last = prior[a][0] if a in prior else pd.Timestamp('1970-01-01', tz='UTC')
        return tier, last, -board.get(a, 0) if tier == 2 else -activity.get(a, 0), a
    return sorted(set(candidates)-cooling, key=priority), privileged, activity, cooling


def score(paths, *, now, limit=None, config=None, client=None, historical=False):
    now, config = timestamp(now), config or load_config()
    paths.ensure()
    with run_lock(paths, 'wallets-score'):
        with market.write_session(paths, 'wallets-score') as conn:
            market.run_migrations(conn)
        with app_db.connect(paths, write=True) as conn:
            pins = {r[0].lower() for r in conn.execute('SELECT address,pinned_at FROM pinned_wallets')
                    if r[1] is not None and timestamp(r[1]) <= now}
        with market.connect(paths) as conn:
            candidates = pool(conn, pins, now=now, config=config)
            for (address,) in conn.execute('''SELECT address FROM wallet_control_cohort
                    WHERE month=? AND selected_at<=?''', [now.date().replace(day=1), now]).fetchall():
                candidates.setdefault(address, 'control cohort')
            done = {r[0] for r in conn.execute('SELECT address FROM wallet_score_progress WHERE as_of=?',
                                              [now]).fetchall()}
            ordered, privileged, activity, cooling = schedule(conn, candidates, pins, now=now, config=config)
        pending = [a for a in ordered if a not in done]
        if limit is not None:
            pending = pending[:limit]
        own = client is None
        client = client or Hyperliquid(PacedBudget(Budget(paths, priority="bulk", part="wallets-score"), config.scoring_weight_per_minute))
        original_budget = client.budget
        budget = client.budget = RunBudget(original_budget, config.max_weight_per_run)
        failed, batch = False, []
        scored = screened = 0
        costs = {'screened': [], 'scored': []}
        try:
            for address in pending:
                before = budget.spent
                try:
                    result = score_wallet(paths, address, candidates[address], now=now,
                                          config=config, client=client, historical=historical,
                                          privileged=address in privileged)
                except RunExhausted:
                    break
                except (SourceFailure, ValueError, KeyError, TypeError):
                    failed = True
                    with market.write_session(paths, 'wallets-score') as conn:
                        _event(conn, now, address, 'Wallet fetch or validation failed; score unavailable')
                    continue
                finally:
                    LOG.info('Wallet %s spent %s HL weight as of %s', address, budget.spent-before, now)
                rejected = any(r['metrics'].get('screened_out') for r in result['scores'])
                costs['screened' if rejected else 'scored'].append(budget.spent-before)
                screened += int(rejected)
                scored += int(not rejected)
                for row in result['scores']:
                    row['metrics']['weight_spent'] = budget.spent-before
                    row['metrics']['screen_notional'] = activity.get(address, 0)
                failed = failed or result['incomplete']
                batch.append(result)
                if len(batch) >= 20:
                    commit_batch(paths, batch, now)
                    batch = []
            if batch:
                commit_batch(paths, batch, now)
        finally:
            client.budget = original_budget
            if own:
                client.close()
        with market.write_session(paths, 'wallets-score') as conn:
            rows = conn.execute('SELECT * FROM wallet_scores WHERE as_of=?', [now]).df().to_dict('records')
            for row in rows:
                row['metrics'] = json.loads(row['metrics'])
            rank(rows, config)
            month = now.date().replace(day=1)
            existing = conn.execute('SELECT selected_at FROM wallet_control_months WHERE month=? AND selected_at<=?',
                                    [month, now]).fetchone()
            cohort = None
            if existing:
                cohort = {s: {r[0] for r in conn.execute('''SELECT address FROM wallet_control_cohort
                    WHERE month=? AND segment=? AND selected_at<=?''', [month, s, now]).fetchall()}
                          for s in SEGMENTS}
            venues = conn.execute('''SELECT count(DISTINCT dex) FROM instruments WHERE venue='hl'
                AND (first_seen_at IS NULL OR first_seen_at<=?)''', [now]).fetchone()[0]
            shrunk = select_sets(rows, pins, cohort, now=now, config=config, market_venues=venues)
            if (shrunk or any(r['metrics'].get('control_suspended_for_budget') for r in rows)
                    or estimate_weight(rows, venues, config) > 800):
                _event(conn, now, 'budget', 'Polling set reduced for observed venue and fill request budget; pins retained')
                LOG.warning('Wallet followed set reduced by %s as of %s; source: HL request weights', shrunk, now)
            conn.execute('BEGIN')
            try:
                _put(conn, 'wallet_scores', [{**r, 'metrics': _json(r['metrics'])} for r in rows],
                     ['date', 'address', 'segment'])
                # Freeze only after the complete pool has been scored, including --limit resumes.
                completed = {r[0] for r in conn.execute('SELECT address FROM wallet_score_progress WHERE as_of=?', [now]).fetchall()}
                if not existing and set(candidates) <= completed:
                    _put(conn, 'wallet_control_months', [dict(month=month, selected_at=now)], ['month'])
                    _put(conn, 'wallet_control_cohort', [dict(month=month, segment=r['segment'],
                         address=r['address'], selected_at=now) for r in rows if r['metrics'].get('monthly_control_member')],
                         ['month', 'segment', 'address'])
                persistence(conn, now)
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            summary = dict(pool_size=len(candidates), scored=scored, screened_out=screened,
                           cached_screens=len(set(candidates) & cooling),
                           deferred=len(set(candidates)-completed-cooling), weight_spent=budget.spent,
                           average_weight={k: sum(v)/len(v) if v else None for k, v in costs.items()})
            LOG.info('Wallet scoring as of %s; HL request weights: %s', now, summary)
            _put(conn, 'runs', [dict(run_id='wallets-score:' + now.isoformat(),
                 job='wallets-score', started_at=now, finished_at=pd.Timestamp.now(tz='UTC'),
                 status='degraded' if failed else 'ok',
                 stages=_json({'score': {'status': 'degraded' if failed else 'ok', 'rows': len(rows), **summary}}),
                 rows=_json({'wallet_scores': len(rows)}))], ['run_id'])
            artifacts, notes = build(conn, paths, now, 'wallets-score:' + now.isoformat(), {})
            for name in ('wallet_scores', 'wallet_rank_persistence'):
                frame = conn.execute(f'SELECT * FROM {name} WHERE date<=?', [now.date()]).df()
                frame['source'] = 'Hyperliquid / stored wallet observations'
                frame['published_as_of'] = now
                artifacts[name] = Artifact('history', frame)
            notes['wallet_scores'] = _json(summary) + ' Ranks are descriptive; only events after as_of are out of sample. Missing initial marks cannot qualify for quality ranks.'
            publish(paths, artifacts, now, notes=notes)
        return 3 if failed else 0
