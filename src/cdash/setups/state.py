"""Setup state for publication: latest historical result plus the live record.

Reads app.db only (read-only). The live record is grouped by setups_hash, so a
change to the frozen pre-registration starts a new record instead of mixing
outcomes. Overlapping alerts are clustered into independent events the same way
the historical tests cluster them.
"""
import json
import math
import sqlite3

import pandas as pd

from cdash.setups.config import load_setups, setups_hash
from cdash.setups.data import utc
from cdash.store import app_db

ALERT_LIMIT = 500


def stamp(value) -> str:
    """Fixed-width UTC text, so string order is time order."""
    return utc(value).strftime('%Y-%m-%dT%H:%M:%S.%fZ')


def horizon_hours(spec) -> float:
    """Hours until an alert is graded. S4 grades at the 16:00 New York close, 7h after 09:00."""
    if spec.primary_horizon == 'Monday cash close':
        return 7.0
    return pd.Timedelta(spec.primary_horizon).total_seconds() / 3600


def outcome_unit(setup_id) -> str:
    return 'volatility points' if setup_id == 'S3' else 'bp'


def clean(value):
    if isinstance(value, dict):
        return {k: clean(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [clean(v) for v in value]
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def record(rows, horizon_h) -> dict:
    """n independent events, hit rate and mean net outcome from graded alert rows."""
    from cdash.setups.backtest import cluster_events
    rows = [r for r in rows if r['hit'] is not None and r['return_net'] is not None]
    if not rows:
        return {'n': 0, 'alerts': 0, 'hit_rate': None, 'mean_net': None}
    frame = pd.DataFrame({'trigger_ts': [utc(r['ts']) for r in rows],
                          'instrument_id': [r['instrument_id'] for r in rows],
                          'return_net': [float(r['return_net']) for r in rows]})
    events = cluster_events(frame, pd.Timedelta(hours=horizon_h)).groupby('event').return_net.mean()
    return {'n': int(len(events)), 'alerts': len(rows), 'hit_rate': float((events > 0).mean()),
            'mean_net': float(events.mean())}


def graded_rows(app, setup_id, *, graded_by=None):
    query = '''SELECT a.setups_hash, a.instrument_id, a.ts, a.horizon_h, g.return_net, g.hit, g.graded_at
               FROM alerts a JOIN alert_grades g ON g.alert_id = a.alert_id
               WHERE a.setup = ? AND g.hit IS NOT NULL'''
    params = [setup_id]
    if graded_by is not None:
        query += ' AND g.graded_at <= ?'
        params.append(stamp(graded_by))
    return [dict(r) for r in app.execute(query, params)]


def records_by_hash(app, setup_id, horizon_h, *, graded_by=None, current=None) -> list[dict]:
    rows = graded_rows(app, setup_id, graded_by=graded_by)
    out = []
    for fingerprint in sorted({r['setups_hash'] for r in rows}, key=str):
        part = [r for r in rows if r['setups_hash'] == fingerprint]
        out.append({'setups_hash': fingerprint, 'current': fingerprint == current,
                    **record(part, horizon_h)})
    return out


def summarize(summary_json):
    """Compact per-spec numbers from a stored result; drops the event lists."""
    try:
        report = json.loads(summary_json)
    except (TypeError, ValueError):
        return {'specs': {}, 'coverage': []}
    specs = {}
    for name, item in (report.get('specs') or {}).items():
        specs[name] = {k: item.get(k) for k in (
            'status', 'independent_events', 'hit_rate', 'base_rate', 'median', 'mean',
            'period_start', 'period_end', 'horizon', 'mode')}
    coverage = list(report.get('input_coverage') or [])
    if report.get('empty_reason'):
        coverage.append(report['empty_reason'])
    return {'specs': specs, 'coverage': coverage}


def build_state(paths, now) -> dict:
    now = utc(now)
    config = load_setups()
    current = setups_hash()
    state = {'as_of': now.isoformat(), 'source': 'app.db setup_results, alerts, alert_grades',
             'setups_hash': current, 'setups': [], 'alerts': [], 'gaps': []}
    if paths.app_db.exists():
        try:
            with app_db.connect(paths) as app:
                _fill(state, app, config, current, now)
            return clean(state)
        except sqlite3.Error as error:
            state['gaps'].append(f'app.db could not be read ({type(error).__name__}).')
            state['setups'], state['alerts'] = [], []
    else:
        state['gaps'].append('app.db does not exist yet; no result or alert has been recorded.')
    for spec in config.setups:
        state['setups'].append(_entry(spec, None, [], [], current))
    return clean(state)


def _entry(spec, result, open_alerts, records, current):
    status, note = 'no result yet', None
    summary = {'specs': {}, 'coverage': []}
    limitations = []
    if result is not None:
        status = result['status']
        summary = summarize(result['summary_json'])
        limitations = json.loads(result['limitations'] or '[]')
        if result['setups_hash'] != current:
            # A changed pre-registration restarts the record; a stale pass does not count.
            status, note = 'incubating', (f"Latest result ({result['status']}) used an earlier "
                                          'pre-registration; rerun the backtest.')
    return {'id': spec.id, 'name': spec.name, 'status': status, 'status_note': note,
            'result_run_at': result['run_at'] if result else None,
            'period_end': result['period_end'] if result else None,
            'result_events': result['events'] if result else None,
            'horizon': spec.primary_horizon, 'outcome_unit': outcome_unit(spec.id),
            'summary': summary, 'limitations': limitations,
            'open_alerts': open_alerts, 'records': records}


def _fill(state, app, config, current, now):
    for spec in config.setups:
        result = app.execute('SELECT * FROM setup_results WHERE setup_id = ? ORDER BY run_at DESC LIMIT 1',
                             [spec.id]).fetchone()
        open_alerts = [dict(r) for r in app.execute(
            '''SELECT alert_id, instrument_id, ts, direction, entry_ts, entry_price, horizon_end, setups_hash
               FROM alerts WHERE setup = ? AND status = 'open' ORDER BY ts DESC LIMIT 50''', [spec.id])]
        records = records_by_hash(app, spec.id, horizon_hours(spec), current=current)
        state['setups'].append(_entry(spec, result, open_alerts, records, current))
    state['alerts'] = [dict(r) for r in app.execute(
        '''SELECT a.alert_id, a.setup, a.instrument_id, a.ts, a.direction, a.entry_ts, a.entry_price,
                  a.horizon_end, a.status, a.setups_hash, g.return_net, g.outcome, g.hit
           FROM alerts a LEFT JOIN alert_grades g ON g.alert_id = a.alert_id
           ORDER BY a.ts DESC LIMIT ?''', [ALERT_LIMIT])]
