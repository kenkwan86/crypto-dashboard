"""Setup pages: /setups, the Home 'Live setups' panel and a market's alert history.

Reads only the published setups_state artifact and the frozen setups.yaml definitions.
"""
import pandas as pd

from cdash.setups.config import load_setups

NONE_PASSED = 'No setup has passed its test yet'
DISPLAY = {'bp': 'bp', 'volatility points': 'volatility points'}


def state(snapshot):
    value = snapshot.json('setups_state')
    return value if isinstance(value, dict) else None


def _pct(value):
    return 'n/a' if value is None else f'{value * 100:.1f}%'


def _num(value, unit=''):
    return 'n/a' if value is None else f'{value:+,.1f} {unit}'.rstrip()


def _primary(entry):
    specs = entry.get('summary', {}).get('specs') or {}
    return next(iter(specs.values()), {}) if specs else {}


def _current_record(entry):
    current = [r for r in entry.get('records', []) if r.get('current')]
    return current[0] if current else {'n': 0, 'hit_rate': None, 'mean_net': None}


def panel(title, data, columns, snapshot, *, empty, notes=()):
    from .pages import panel as table
    result = table(snapshot, 'setups_state', title, columns, data=data)
    result['empty'] = empty
    result['component_notes'] = list(notes)
    return result


def _source_cols(data, st):
    if len(data):
        data['as_of'] = st['as_of']
        data['source'] = st['source']
    return data


def live_panel(snapshot):
    """Home item 3: passed setups only, with their open alerts."""
    st = state(snapshot)
    passed = [e for e in (st or {}).get('setups', []) if e['status'] == 'passed']
    columns = [('setup', 'Setup'), ('trigger', 'Trigger'), ('instrument_id', 'Market'), ('ts', 'Fired'),
               ('direction', 'Direction'), ('horizon', 'Horizon'), ('hit_rate', 'Hit rate'),
               ('n', 'Independent events')]
    if not passed:
        out = panel('Live setups', pd.DataFrame(), [], snapshot, empty=NONE_PASSED)
        out['note'] = ('Only setups that passed their pre-registered test appear here. '
                       'Incubating and failed setups are on /setups.')
        return out
    specs = {s.id: s for s in load_setups().setups}
    rows = []
    for e in passed:
        record, hist = _current_record(e), _primary(e)
        live = record['n'] > 0
        base = {'setup': f"{e['id']} {e['name']}", 'trigger': specs[e['id']].trigger.formula,
                'horizon': e['horizon'], 'hit_rate': record['hit_rate'] if live else hist.get('hit_rate'),
                'n': record['n'] if live else hist.get('independent_events')}
        alerts = e['open_alerts'] or [{}]
        for a in alerts:
            rows.append({**base, 'instrument_id': a.get('instrument_id'), 'ts': a.get('ts'),
                         'direction': direction_label(e['id'], a.get('direction'))})
    out = panel('Live setups', _source_cols(pd.DataFrame(rows), st), columns, snapshot,
                empty='No open alerts.')
    out['note'] = ('Hit rate and events are the live record when it has graded alerts, otherwise the '
                   'historical test. A row with no market means no alert is open.')
    return out


DIRECTIONS = {
    'S3': {1: 'volatility expansion (no price direction)'},
    'S5': {1: 'premium fade (narrowing)', -1: 'premium widening'},
    'S6': {1: 'short HL / long Binance (carry)', -1: 'long HL / short Binance (carry)'},
    'S8': {1: 'premium fade (narrowing)', -1: 'premium widening'},
}


def direction_label(setup_id, value):
    """What an alert's direction means for its setup; most setups are long or short the market."""
    if value is None or value != value:
        return None
    return DIRECTIONS.get(setup_id, {1: 'long', -1: 'short'}).get(int(value), str(value))


def setups_sections(snapshot):
    st = state(snapshot)
    specs = load_setups()
    entries = {e['id']: e for e in (st or {}).get('setups', [])}
    sections = []
    overview = []
    for spec in specs.setups:
        e = entries.get(spec.id, {'status': 'no result yet', 'records': [], 'open_alerts': []})
        hist, record = _primary(e), _current_record(e)
        overview.append({'setup': spec.id, 'name': spec.name, 'status': e['status'],
                         'events': hist.get('independent_events'), 'hit_rate': hist.get('hit_rate'),
                         'live_n': record['n'], 'live_hit_rate': record['hit_rate'],
                         'open_alerts': len(e['open_alerts'])})
    gaps = (st or {}).get('gaps', [])
    notes = ['Statuses come from the latest stored backtest and the frozen pre-registration (config/setups.yaml). '
             'Only passed setups reach Home.']
    if st is None:
        notes.append('No setup state has been published yet.')
    notes += gaps
    first = panel('Setup status', _source_cols(pd.DataFrame(overview), st or {'as_of': snapshot.as_of, 'source': 'config/setups.yaml'}),
                  [('setup', 'Setup'), ('name', 'Name'), ('status', 'Status'), ('events', 'Test events'),
                   ('hit_rate', 'Test hit rate'), ('live_n', 'Live events'), ('live_hit_rate', 'Live hit rate'),
                   ('open_alerts', 'Open alerts')], snapshot, empty='No setups.', notes=notes)
    sections.append(first)
    for spec in specs.setups:
        e = entries.get(spec.id, {'status': 'no result yet', 'records': [], 'open_alerts': [], 'limitations': [],
                                  'summary': {'specs': {}, 'coverage': []}, 'outcome_unit': 'bp'})
        unit = e.get('outcome_unit', 'bp')
        thresholds = ', '.join(f'{k} {v.value:g} {v.unit}' for k, v in spec.trigger.thresholds.items())
        lines = [f'Hypothesis: {spec.hypothesis}',
                 f'Trigger: {spec.trigger.formula} Thresholds: {thresholds}.',
                 f'Horizon {spec.primary_horizon}; outcome: {spec.outcome}; entry: {spec.entry_rule}',
                 f'Pass needs at least {spec.minimum_independent_events} independent events and to beat '
                 f"{' and '.join(spec.benchmarks)} after costs (alpha {spec.pass_rule.alpha}).",
                 f"Status: {e['status']}" + (f". {e['status_note']}" if e.get('status_note') else '')]
        if e.get('result_run_at'):
            lines.append(f"Latest historical result: run {e['result_run_at']}, through {e['period_end']}, "
                         f"{e['result_events']} independent events.")
        for name, item in e['summary']['specs'].items():
            lines.append(f"  {name}: {item.get('status')}, {item.get('independent_events')} events, hit rate "
                         f"{_pct(item.get('hit_rate'))} vs base rate {_pct(item.get('base_rate'))}, "
                         f"median net {_num(item.get('median'), unit)}.")
        lines += [f'Coverage: {c}' for c in e['summary']['coverage']]
        lines += [f'Limitation: {c}' for c in e.get('limitations', [])]
        if not e['records']:
            lines.append('Live record: no graded alerts yet.')
        for r in e['records']:
            lines.append(f"Live record under pre-registration {str(r['setups_hash'])[:10]}"
                         f"{' (current)' if r['current'] else ' (superseded)'}: {r['n']} independent events, "
                         f"hit rate {_pct(r['hit_rate'])}, mean net {_num(r['mean_net'], unit)}.")
        alerts = pd.DataFrame(e['open_alerts'])
        if len(alerts) and 'direction' in alerts:
            alerts['direction'] = alerts.direction.map(lambda v, sid=spec.id: direction_label(sid, v))
        alerts = _source_cols(alerts.rename(columns={'entry_price': 'entry'}), st or {}) if len(alerts) else alerts
        sections.append(panel(f'{spec.id} {spec.name}', alerts,
                              [('instrument_id', 'Market'), ('ts', 'Fired'), ('direction', 'Direction'),
                               ('entry_ts', 'Entry time'), ('entry', 'Entry price'), ('horizon_end', 'Horizon ends')]
                              if len(alerts) else [], snapshot, empty='No open alerts.', notes=lines))
    return sections


def market_history(snapshot, instrument):
    """Alert history for one market, from the published state."""
    st = state(snapshot)
    alerts = pd.DataFrame([a for a in (st or {}).get('alerts', []) if a['instrument_id'] == instrument])
    if len(alerts):
        alerts['direction'] = [direction_label(sid, v) for sid, v in zip(alerts.setup, alerts.direction, strict=True)] \
            if 'setup' in alerts else alerts.direction.map({1: 'long', -1: 'short'})
        alerts = alerts.rename(columns={'return_net': 'net_outcome'})
        alerts = _source_cols(alerts, st)
    cols = [('setup', 'Setup'), ('ts', 'Fired'), ('direction', 'Direction'), ('entry_price', 'Entry price'),
            ('horizon_end', 'Horizon ends'), ('status', 'Status'), ('net_outcome', 'Net outcome (bp)')]
    out = panel('Setup history', alerts, cols if len(alerts) else [], snapshot,
                empty='No alert has fired for this market.')
    out['note'] = 'Alerts logged by the setups job and the tick checks, graded net of costs at the horizon.'
    return out
