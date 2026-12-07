"""Offline event-level tests; market input is read-only and results live in SQLite."""
import hashlib
import itertools
import json
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import yaml

from cdash.setups import triggers
from cdash.setups.config import load_costs, load_setups, setups_hash
from cdash.setups.data import LIMITATION, Data, cash_open, utc
from cdash.store import app_db, market

SEED = 20261207


def costs_hash():
    return hashlib.sha256(yaml.safe_dump(load_costs().model_dump(mode='json'), sort_keys=True,
                                        allow_unicode=True).encode()).hexdigest()


def cluster_events(frame, horizon):
    """Transitive components, including bridges through another market or hour."""
    frame = frame.sort_values(['trigger_ts', 'instrument_id']).reset_index(drop=True).copy()
    parent = list(range(len(frame)))

    def root(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def join(i, j):
        parent[root(i)] = root(j)

    last_market, last_hour = {}, {}
    for i, row in frame.iterrows():
        hour = row.trigger_ts.floor('h')
        if hour in last_hour:
            join(i, last_hour[hour])
        if row.instrument_id in last_market:
            j = last_market[row.instrument_id]
            if row.trigger_ts < frame.loc[j, 'trigger_ts'] + horizon:
                join(i, j)
        last_market[row.instrument_id], last_hour[hour] = i, i
    frame['event'] = pd.factorize(np.asarray([root(i) for i in range(len(frame))]))[0]
    return frame


def sign_flip_p(advantages, seed=SEED):
    values = np.asarray(advantages, dtype=float)
    values = values[np.isfinite(values)]
    if not len(values):
        return None
    observed = values.sum()
    if len(values) <= 16:
        signs = np.array(list(itertools.product((-1, 1), repeat=len(values))))
        return float(np.mean(signs @ values >= observed - 1e-12))
    rng, count = np.random.default_rng(seed), 0
    for start in range(0, 100000, 1000):
        signs = rng.choice([-1, 1], size=(min(1000, 100000 - start), len(values)))
        count += np.count_nonzero(signs @ values >= observed - 1e-12)
    return (count + 1) / 100001


def random_baseline(gross, costs, seed=SEED):
    """Exactly 1,000 draws; caller supplies independent-event-weighted observations."""
    gross, costs = np.asarray(gross), np.asarray(costs)
    return np.random.default_rng(seed).choice([-1, 1], size=(1000, len(gross))) * gross - costs


def statistics(values):
    values = np.asarray(values, dtype=float)
    values = values[np.isfinite(values)]
    if not len(values):
        return {'n': 0, 'hit_rate': None, 'median': None, 'p25': None, 'p75': None, 'mean': None}
    return dict(n=len(values), hit_rate=float((values > 0).mean()), median=float(np.median(values)),
                p25=float(np.quantile(values, .25)), p75=float(np.quantile(values, .75)), mean=float(values.mean()))


def assess(events, spec):
    stats = statistics(events.outcome if len(events) else [])
    base_rate = float(events.base_rate.mean()) if len(events) else None
    p_values = {b: sign_flip_p(events.outcome - events[b]) if len(events) and b in events else None
                for b in spec.benchmarks}
    if len(events) < spec.minimum_independent_events:
        status = 'incubating'
    else:
        passed = all(p is not None and p < spec.pass_rule.alpha for p in p_values.values())
        passed &= stats['hit_rate'] > base_rate
        status = 'passed' if passed else 'failed'
    return stats | {'base_rate': base_rate, 'p_values': p_values, 'status': status,
                    'independent_events': len(events)}


def _premium(data, iid, version):
    if version == 'hourly':
        frame = data.rows('funding', iid)
        if frame.empty:
            return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz='UTC'))
        return frame[frame.kind.eq('settled')].set_index('available').premium.sort_index()
    frame = data.rows('market_snapshots', iid)
    if frame.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz='UTC'))
    frame = frame.set_index('ts')
    return (frame.mark_px / frame.oracle_px.where(frame.oracle_px.gt(0)) - 1).sort_index()


def windows(data, setup_id, iid, details, horizon, start):
    """Every eligible endpoint window, including non-triggered windows, same source/cost.

    No interpolation of exit prices or premiums. Native settlement sums require
    complete interval coverage on both legs. S3's score has volatility units.
    """
    forward = details.get('mode') == 'forward'
    frequency = pd.Timedelta('5min' if forward else '1h')
    cost = data.cost(iid)
    if setup_id == 'S6':
        return carry_windows(data, iid, details['other'], horizon, start)
    if setup_id == 'S4' and horizon == 'Monday cash close':
        return weekend_windows(data, iid, start)
    horizon = pd.Timedelta(horizon)
    prices = data.price(iid, forward)
    if setup_id in ('S5', 'S8'):
        prices = _premium(data, iid, details.get('version', '5min'))
    prices = prices.sort_index().dropna()
    if prices.empty:
        return pd.DataFrame()
    exits = prices.reindex(prices.index + horizon).to_numpy()
    out = pd.DataFrame({'entry_ts': prices.index, 'entry': prices.to_numpy(), 'exit': exits})
    out['exit_ts'] = out.entry_ts + horizon
    if setup_id == 'S3':
        hourly = prices.reindex(pd.date_range(prices.index.min(), prices.index.max(), freq='h'))
        logret = np.log(hourly / hourly.shift(1))
        trailing = logret.pow(2).rolling(168, min_periods=168).mean().pow(.5) * np.sqrt(24)
        hours = int(horizon / pd.Timedelta('1h'))
        future = logret.pow(2).rolling(hours, min_periods=hours).mean().pow(.5).shift(-hours) * np.sqrt(24)
        score = future - trailing
        out['gross'] = score.reindex(prices.index).to_numpy()
        out['cost'] = 0.0
        out['reported_fee_bp'] = cost
    elif setup_id in ('S5', 'S8'):
        out['gross'] = (out.entry - out.exit) * 10000
        if setup_id == 'S8':
            cap = data.rows('market_snapshots', iid).set_index('ts').at_oi_cap
            at_exit = cap.reindex(pd.DatetimeIndex(out.exit_ts))
            out.loc[at_exit.fillna(False).to_numpy().astype(bool), 'gross'] = 0.0
            out.loc[at_exit.isna().to_numpy(), 'gross'] = np.nan
        instrument = data.instruments.loc[iid]
        if setup_id == 'S5' or instrument.dex not in (None, '', 'main'):
            valid = [cash_open(t) and cash_open(t + horizon) for t in prices.index]
            out.loc[~np.asarray(valid), 'gross'] = np.nan
        out['cost'] = cost
    else:
        out['gross'] = (out.exit / out.entry.where(out.entry.gt(0)) - 1) * 10000
        out['cost'] = cost
    out = out[out.entry_ts.ge(utc(start)) & out.exit_ts.le(data.now)].dropna(subset=['gross'])
    out['cadence'] = frequency
    return out.reset_index(drop=True)


def carry_windows(data, iid, other, horizon, start):
    horizon = pd.Timedelta(horizon)
    left, right = data.rows('funding', iid), data.rows('funding', other)
    if left.empty or right.empty:
        return pd.DataFrame()
    cost = data.cost(iid) + data.cost(other)
    left = left[left.kind.eq('settled')].set_index('ts').sort_index()
    right = right[right.kind.eq('settled')].set_index('ts').sort_index()
    rows = []
    left_price, right_price = data.price(iid), data.price(other)
    for t in left.index[left.index >= utc(start)]:
        end = t + horizon
        if end > data.now:
            continue
        sums = []
        for series in (left, right):
            settlements = series[(series.index > t) & (series.index <= end)]
            # Each settlement covers its preceding native interval; no gaps/overlaps.
            cursor, amount = t, 0.0
            for ts, row in settlements.iterrows():
                if ts - pd.Timedelta(hours=row.interval_h) != cursor or row.available > data.now:
                    break
                amount += row.rate
                cursor = ts
            sums.append(amount if cursor == end else np.nan)
        basis = np.nan
        if all(t in price.index and end in price.index for price in (left_price, right_price)):
            basis = ((right_price.loc[end] / right_price.loc[t] - 1)
                     - (left_price.loc[end] / left_price.loc[t] - 1)) * 10000
        rows.append({'entry_ts': t, 'exit_ts': end, 'price_basis_bp': basis, 'gross': (sums[0] - sums[1]) * 10000,
                     'cost': cost, 'cadence': pd.Timedelta('1h')})
    return pd.DataFrame(rows).dropna(subset=['gross']) if rows else pd.DataFrame()


def weekend_windows(data, iid, start):
    instrument = data.instruments.loc[iid]
    cash = triggers.cash_rows(data.conn, data.now)
    if cash.empty:
        return pd.DataFrame()
    cash = cash[cash.underlying.eq(instrument.underlying)].set_index(cash[cash.underlying.eq(instrument.underlying)].date.dt.date)
    prices, rows = data.price(iid), []
    for day, row in cash.iterrows():
        monday = pd.Timestamp(day)
        friday = (monday - pd.Timedelta('3D')).date()
        if monday.weekday() != 0 or friday not in cash.index:
            continue
        trigger = pd.Timestamp(str(day) + ' 09:00', tz='America/New_York').tz_convert('UTC')
        if trigger < utc(start) or not cash_open(trigger + pd.Timedelta('1h')):
            continue
        entry = prices.loc[(prices.index > trigger) & (prices.index <= trigger + pd.Timedelta('1h'))].dropna()
        if entry.empty:
            continue
        rows.append({'entry_ts': entry.index[0], 'exit_ts': row.available,
                     'gross': (row.close / cash.loc[friday, 'close'] - 1) * 10000,
                     'cost': data.cost(iid), 'cadence': pd.Timedelta('1h')})
    return pd.DataFrame(rows)


def grade(data, frame, spec, horizon, start, control=None):
    delta = pd.Timedelta('7h') if horizon == 'Monday cash close' else pd.Timedelta(horizon)
    clustered = cluster_events(frame, delta)
    graded, limitations = [], []
    for iid, group in clustered.groupby('instrument_id'):
        details = json.loads(group.iloc[0].details)
        try:
            all_windows = windows(data, spec.id, iid, details, horizon, start)
        except ValueError as exc:
            limitations.append(str(exc))
            continue
        if all_windows.empty:
            continue
        # Membership applies at the evaluation time immediately preceding each entry.
        times = pd.DatetimeIndex(all_windows.entry_ts - all_windows.cadence)
        all_windows = all_windows.loc[data.member(iid, times).to_numpy()].copy()
        if all_windows.empty:
            continue
        baseline = all_windows.gross - all_windows.cost
        for row in group.itertuples():
            entry = all_windows[all_windows.entry_ts > row.trigger_ts].head(1)
            if entry.empty or entry.iloc[0].entry_ts - row.trigger_ts > entry.iloc[0].cadence:
                continue
            entry = entry.iloc[0]
            graded.append({'event': row.event, 'instrument_id': iid, 'trigger_ts': row.trigger_ts,
                           'entry_ts': entry.entry_ts, 'exit_ts': entry.exit_ts,
                           'gross': row.direction * entry.gross, 'cost': entry.cost,
                           'reported_fee_bp': entry.get('reported_fee_bp', entry.cost),
                           'price_basis_bp': row.direction * entry.get('price_basis_bp', np.nan),
                           'sources': details,
                           'outcome': row.direction * entry.gross - entry.cost,
                           'same_market_unconditional': float(baseline.mean()),
                           'base_rate': float(baseline.gt(0).mean()), 'baseline_windows': len(baseline)})
    if not graded:
        return pd.DataFrame(), [], limitations
    graded = pd.DataFrame(graded)
    if control is not None:
        controls, _, notes = grade(data, control, spec, horizon, start)
        limitations.extend(notes)
        # Controls are independently clustered, then equal-weighted within each market.
        if len(controls):
            control_by_market = controls.attrs.get('market_means', {})
            graded['control_cohort'] = graded.instrument_id.map(control_by_market)
        else:
            graded['control_cohort'] = np.nan
            limitations.append('insufficient data: control cohort has no gradable events')
        graded = graded.dropna(subset=['control_cohort'])
    numeric = ['gross', 'cost', 'outcome', 'same_market_unconditional', 'base_rate']
    if 'control_cohort' in graded:
        numeric.append('control_cohort')
    # Repeated triggers do not overweight their market within a component.
    markets = graded.groupby(['event', 'instrument_id'])[numeric].mean()
    events = markets.groupby('event').mean()
    # One random direction per independent event, shared by all its triggers and
    # markets. Duplicating a trigger cannot change the random comparison.
    events['random_direction'] = random_baseline(events.gross, events.cost).mean(axis=0)
    events.attrs['market_means'] = markets.groupby('instrument_id').outcome.mean().to_dict()
    return events, graded.to_dict('records'), limitations


def run_setup(conn, spec, now):
    now = utc(now)
    lower = utc(spec.test_period.start) if spec.test_period.start else utc('1970-01-01')
    frame = getattr(triggers, 'triggers_' + spec.id)(conn, lower, now, now)
    limitations = list(frame.attrs.get('limitations', [LIMITATION]))
    data = Data(conn, now)
    specs = [s.name for s in spec.primary_specs or spec.segments] or (['hourly', '5min'] if spec.id == 'S5' else ['primary'])
    summaries, total, starts = {}, 0, []
    for name in specs:
        subset = frame.loc[frame.details.map(lambda d, name=name: json.loads(d).get('spec', 'primary') == name).astype(bool)].copy()
        if spec.id == 'S1':
            subset = frame.copy()
        start = frame.attrs.get('eligible_starts', {}).get('crypto' if spec.id == 'S1' else name)
        if start is None and len(subset):
            start = subset.trigger_ts.min()
        if start is not None:
            starts.append(start)
        control = None
        if spec.id == 'S7':
            control = triggers.triggers_S7(conn, lower, now, now, cohort='control_cohort')
            control = control.loc[control.details.map(lambda d, name=name: json.loads(d)['spec'] == name).astype(bool)]
        primary, records, notes = grade(data, subset, spec, spec.primary_horizon, start or lower, control)
        limitations.extend(notes)
        summary = assess(primary, spec)
        total += len(primary)
        summary.update(period_start=str(start) if start is not None else None, period_end=str(now),
                       horizon=spec.primary_horizon, outcome=spec.outcome, sources=spec.data_sources,
                       triggers=len(subset), graded_triggers=len(records), events=records,
                       random_draws=1000, seed=SEED, costs='config/costs.yaml',
                       mode=('forward' if name in ('hip3', '5min') else spec.test_period.mode))
        summary['benchmark_event_statistics'] = {
            b: statistics(primary[b] if len(primary) and b in primary else []) for b in spec.benchmarks}
        summary['secondary_horizons'] = {}
        for horizon in spec.secondary_horizons:
            secondary, _, notes = grade(data, subset, spec, horizon, start or lower, control)
            summary['secondary_horizons'][horizon] = statistics(secondary.outcome if len(secondary) else [])
            limitations.extend(notes)
        summaries[name] = summary
    statuses = [s['status'] for s in summaries.values()]
    status = 'passed' if all(s == 'passed' for s in statuses) else ('failed' if 'failed' in statuses else 'incubating')
    if not total:
        limitations.append('insufficient data: no complete independent events with registered inputs and endpoints')
    report = {'specs': summaries, 'status_rule': 'Each primary spec is graded separately; all must pass for aggregate passed.'}
    if not total:
        from cdash.setups.coverage import input_coverage
        report['input_coverage'] = input_coverage(data, spec.id)
        report['empty_reason'] = ('No qualifying triggers' if frame.empty else
                                  'Triggers exist but no complete graded events; inspect endpoints and costs')
    if spec.id == 'S7':
        report['wallet_persistence'] = triggers.wallet_persistence(conn, now)
        limitations.extend(report['wallet_persistence'].get('limitations', []))
    return {'setup_id': spec.id, 'period_start': str(min(starts)) if starts else None,
            'period_end': str(now), 'events': total, 'status': status,
            'summary': report,
            'limitations': sorted(set(limitations))}


def json_text(value):
    """Standards-compliant JSON, including missing legacy diagnostic values."""
    return pd.Series([value]).to_json(orient='values', date_format='iso')[1:-1]


def store_results(paths, results, run_at):
    fingerprint, cost_fingerprint = setups_hash(), costs_hash()
    with app_db.connect(paths, write=True) as conn:
        for row in results:
            conn.execute('''INSERT INTO setup_results
                (setup_id, run_at, setups_hash, costs_hash, period_start, period_end,
                 events, status, summary_json, limitations) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                         (row['setup_id'], run_at, fingerprint, cost_fingerprint,
                          row['period_start'], row['period_end'], row['events'], row['status'],
                          json_text(row['summary']), json.dumps(row['limitations'])))


def backtest(paths, now, setup=None, emit=print):
    selected = [s for s in load_setups().setups if setup is None or s.id == setup]
    if not selected and setup not in ('archive_crowding', 'archive_regime'):
        raise ValueError(f'Unknown setup: {setup}')
    with market.connect(paths, write=False) as conn:
        conn.execute("SET TimeZone = 'UTC'")
        conn.execute('BEGIN TRANSACTION')
        try:
            results = []
            for spec in selected:
                emit(f'Testing {spec.id} through {utc(now)} from {paths.db_path}')
                results.append(run_setup(conn, spec, now))
            if setup is None or setup.startswith('archive_'):
                from cdash.setups.archive import archive_results
                results.extend(archive_results(conn, now, setup, emit))
        finally:
            conn.execute('ROLLBACK')
    store_results(paths, results, datetime.now(UTC).isoformat())
    emit('Setup               Independent events  Status       Period end (UTC)')
    for row in results:
        emit(f"{row['setup_id']:<20}{row['events']:>18}  {row['status']:<12} {row['period_end']}")
        for line in row['summary'].get('input_coverage', []):
            emit(f"  {row['setup_id']}: {line}")
        if 'empty_reason' in row['summary']:
            emit('  ' + row['summary']['empty_reason'])
        if 'conclusion' in row['summary']:
            emit('  ' + row['summary']['conclusion'])
        for note in row['limitations']:
            emit('  ' + note)
    return results
