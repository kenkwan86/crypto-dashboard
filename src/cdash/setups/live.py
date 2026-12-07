"""Live alerts: log triggers as they fire and grade them at the horizon.

Market data is read-only (DuckDB). Alerts and grades live in app.db. Alert ids are
derived from setup, instrument and trigger time, so any re-run, or the overlap
between the hourly run and the tick's fast checks, never duplicates an alert.
Grading reuses the backtest's endpoint windows, so a live outcome is computed the
same way, net of the same costs, as the historical one.
"""
import hashlib
import json
import logging
import threading
import time
from datetime import UTC, datetime

import pandas as pd

from cdash.ops.locks import LockBusy
from cdash.setups import triggers
from cdash.setups.backtest import windows
from cdash.setups.config import load_setups, setups_hash
from cdash.setups.data import Data, utc
from cdash.setups.state import horizon_hours, stamp
from cdash.store import app_db, market

log = logging.getLogger('cdash.setups.live')

OVERLAP = pd.Timedelta('6h')          # late-arriving data is re-read; ids make this safe
FIRST_LOOKBACK = pd.Timedelta('24h')  # first run only
FAST_LOOKBACK = pd.Timedelta('30min')
UNGRADABLE_AFTER = pd.Timedelta('72h')
FAST_SETUPS = ('S2', 'S7', 'S8')


def alert_id(setup_id, instrument_id, trigger_ts) -> str:
    key = f'{setup_id}|{instrument_id}|{stamp(trigger_ts)}'
    return f'{setup_id}-{hashlib.sha256(key.encode()).hexdigest()[:16]}'


def candidates(conn, spec, start, now, *, fast=False) -> pd.DataFrame:
    """Triggers in [start, now]. The fast S2 path is only the HIP-3 five-minute spec."""
    if fast and spec.id == 'S2':
        data = Data(conn, now)
        return triggers.result(triggers._hip3(data, start, now, spec), data=data)
    return getattr(triggers, 'triggers_' + spec.id)(conn, start, now, now)


def entry_for(conn, instrument_id, trigger_ts, now):
    """First snapshot after the trigger; the hourly candle close when a market has no mark."""
    row = conn.execute('''SELECT ts, mark_px FROM market_snapshots WHERE instrument_id = ? AND ts > ?
        AND ts <= ? AND mark_px IS NOT NULL ORDER BY ts LIMIT 1''',
                       [instrument_id, trigger_ts, now]).fetchone()
    if row is not None:
        return utc(row[0]), float(row[1])
    row = conn.execute('''SELECT ts + INTERVAL 1 HOUR, close FROM candles WHERE instrument_id = ?
        AND interval = '1h' AND ts > ? AND ts + INTERVAL 1 HOUR <= ? AND close IS NOT NULL
        ORDER BY ts LIMIT 1''', [instrument_id, trigger_ts - pd.Timedelta('1h'), now]).fetchone()
    return (utc(row[0]), float(row[1])) if row is not None else (None, None)


def log_alerts(conn, app, spec, frame, now, fingerprint, source) -> int:
    """Insert new alerts; one open alert per market and horizon (overlapping triggers are one event)."""
    horizon = pd.Timedelta(hours=horizon_hours(spec))
    added = 0
    for row in frame.itertuples():
        ts = utc(row.trigger_ts)
        aid = alert_id(spec.id, row.instrument_id, ts)
        if app.execute('SELECT 1 FROM alerts WHERE alert_id = ?', [aid]).fetchone():
            continue
        recent = app.execute('SELECT 1 FROM alerts WHERE setup = ? AND instrument_id = ? AND ts < ? AND ts > ?',
                             [spec.id, row.instrument_id, stamp(ts), stamp(ts - horizon)]).fetchone()
        if recent:
            continue
        entry_ts, price = entry_for(conn, row.instrument_id, ts, now)
        evidence = {'details': json.loads(row.details), 'horizon': spec.primary_horizon,
                    'trigger': spec.trigger.formula}
        app.execute('''INSERT INTO alerts (alert_id, setup, instrument_id, ts, horizon_h, status, evidence,
            setups_hash, direction, entry_ts, entry_price, horizon_end, logged_at, source)
            VALUES (?, ?, ?, ?, ?, 'open', ?, ?, ?, ?, ?, ?, ?, ?)''',
                    [aid, spec.id, row.instrument_id, stamp(ts), horizon_hours(spec),
                     json.dumps(evidence, default=str), fingerprint, int(row.direction),
                     stamp(entry_ts) if entry_ts is not None else None, price,
                     stamp(ts + horizon), stamp(now), source])
        added += 1
    return added


def fill_entries(conn, app, now) -> int:
    filled = 0
    for r in app.execute('SELECT alert_id, instrument_id, ts FROM alerts WHERE entry_ts IS NULL').fetchall():
        entry_ts, price = entry_for(conn, r['instrument_id'], utc(r['ts']), now)
        if entry_ts is not None:
            app.execute('UPDATE alerts SET entry_ts = ?, entry_price = ? WHERE alert_id = ?',
                        [stamp(entry_ts), price, r['alert_id']])
            filled += 1
    return filled


def grade_due(conn, app, now) -> dict:
    """Grade open alerts whose horizon has passed. Net outcome = direction * gross - cost."""
    now = utc(now)
    data, cache = Data(conn, now), {}
    counts = {'graded': 0, 'ungradable': 0, 'waiting': 0}
    due = app.execute("SELECT * FROM alerts WHERE status = 'open' AND horizon_end <= ?", [stamp(now)]).fetchall()
    for alert in due:
        evidence = json.loads(alert['evidence'] or '{}')
        trigger = utc(alert['ts'])
        key = (alert['setup'], alert['instrument_id'])
        try:
            if key not in cache:
                cache[key] = windows(data, alert['setup'], alert['instrument_id'], evidence.get('details', {}),
                                     evidence.get('horizon'), trigger - pd.Timedelta('2D'))
            table = cache[key]
            grade = _match(data, alert, table, trigger)
        except Exception as error:  # one unreadable market must not stop the others
            log.warning('grading %s failed (%s)', alert['alert_id'], type(error).__name__)
            counts['waiting'] += 1
            continue
        if grade is None:
            if now - utc(alert['horizon_end']) > UNGRADABLE_AFTER:
                app.execute('INSERT OR REPLACE INTO alert_grades (alert_id, horizon_h, graded_at, outcome) '
                            "VALUES (?, ?, ?, 'ungradable')", [alert['alert_id'], alert['horizon_h'], stamp(now)])
                app.execute("UPDATE alerts SET status = 'ungradable' WHERE alert_id = ?", [alert['alert_id']])
                counts['ungradable'] += 1
            else:
                counts['waiting'] += 1
            continue
        net = alert['direction'] * grade['gross'] - grade['cost']
        app.execute('''INSERT OR REPLACE INTO alert_grades
            (alert_id, horizon_h, graded_at, return_net, outcome, hit, gross, cost, exit_ts)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                    [alert['alert_id'], alert['horizon_h'], stamp(now), float(net),
                     'win' if net > 0 else 'loss', int(net > 0),
                     float(alert['direction'] * grade['gross']), float(grade['cost']), stamp(grade['exit_ts'])])
        app.execute("UPDATE alerts SET status = 'graded' WHERE alert_id = ?", [alert['alert_id']])
        counts['graded'] += 1
    return counts


def _match(data, alert, table, trigger):
    """The backtest's rule: the first member window entered after the trigger, within one cadence."""
    if table is None or table.empty:
        return None
    times = pd.DatetimeIndex(table.entry_ts - table.cadence)
    table = table.loc[data.member(alert['instrument_id'], times).to_numpy()]
    entry = table[table.entry_ts > trigger].head(1)
    if entry.empty or entry.iloc[0].entry_ts - trigger > entry.iloc[0].cadence:
        return None
    entry = entry.iloc[0]
    return {'gross': float(entry.gross), 'cost': float(entry.cost), 'exit_ts': entry.exit_ts}


def run(paths, now, *, emit=print, evaluate=True) -> int:
    """The hourly job. evaluate=False only grades (the weekly review's first step)."""
    now = utc(now)
    if not paths.db_path.exists():
        emit('No market database yet; nothing to evaluate.')
        return 0
    specs = load_setups().setups
    fingerprint, failed = setups_hash(), 0
    try:
        with market.connect(paths, write=False, wait_s=120) as conn:
            conn.execute("SET TimeZone = 'UTC'")
            with app_db.connect(paths, write=True) as app:
                for spec in specs if evaluate else []:
                    scope = f'hourly:{spec.id}'
                    row = app.execute('SELECT evaluated_to FROM setup_live_state WHERE scope = ?', [scope]).fetchone()
                    start = utc(row['evaluated_to']) - OVERLAP if row else now - FIRST_LOOKBACK
                    try:
                        frame = candidates(conn, spec, start, now)
                        added = log_alerts(conn, app, spec, frame, now, fingerprint, 'hourly')
                    except Exception as error:
                        failed += 1
                        log.exception('setup %s evaluation failed', spec.id)
                        emit(f'{spec.id}: evaluation failed ({type(error).__name__})')
                        continue
                    app.execute('INSERT OR REPLACE INTO setup_live_state (scope, evaluated_to, run_at) VALUES (?, ?, ?)',
                                [scope, stamp(now), stamp(datetime.now(UTC))])
                    emit(f'{spec.id}: {len(frame)} triggers since {start:%Y-%m-%d %H:%M} UTC, {added} new alerts')
                fill_entries(conn, app, now)
                counts = grade_due(conn, app, now)
                emit(f"Graded {counts['graded']}, ungradable {counts['ungradable']}, waiting {counts['waiting']}")
    except LockBusy:
        emit('Database lock busy; will retry next run.')
        return 75
    return 3 if failed else 0


def fast_checks(paths, now, run_id, *, budget_s=2.0) -> list[dict]:
    """Tick step 4: S2 (HIP-3), S7 and S8, boxed to budget_s.

    Failures return as warning events (persisted by the tick); running out of budget is an info event.
    """
    now, events = utc(now), []
    started = time.monotonic()

    def problem(source, message, severity='warning'):
        return dict(run_id=run_id, source=source, ts=now, severity=severity, stage='setups', message=message)

    def over_budget(error):
        return type(error).__name__ == 'InterruptException' or time.monotonic() - started > budget_s

    if not paths.db_path.exists():
        return events
    try:
        with market.connect(paths, write=False, wait_s=1) as conn:
            conn.execute("SET TimeZone = 'UTC'")
            timer = threading.Timer(budget_s, conn.interrupt)
            timer.start()
            try:
                fingerprint = setups_hash()
                for spec in (s for s in load_setups().setups if s.id in FAST_SETUPS):
                    source = f'setups:{spec.id}'
                    if time.monotonic() - started > budget_s:
                        events.append(problem(source, f'Fast check skipped: over the {budget_s:g}s budget', 'info'))
                        continue
                    try:
                        frame = candidates(conn, spec, now - FAST_LOOKBACK, now, fast=True)
                        if len(frame):
                            with app_db.connect(paths, write=True) as app:
                                log_alerts(conn, app, spec, frame, now, fingerprint, 'tick')
                    except Exception as error:
                        if over_budget(error):
                            events.append(problem(source, f'Fast check stopped at the {budget_s:g}s budget', 'info'))
                            continue
                        log.warning('fast check %s failed (%s)', spec.id, type(error).__name__)
                        events.append(problem(source, f'Fast check failed ({type(error).__name__})'))
            finally:
                timer.cancel()
    except LockBusy:
        events.append(problem('setups', 'Fast checks skipped: database busy'))
    except Exception as error:
        events.append(problem('setups', f'Fast checks failed ({type(error).__name__})'))
    return events
