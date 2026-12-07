"""Live alerts: idempotent logging, grading net of costs, hash-separated records, pages."""

import json
import sqlite3

import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from cdash.cli import app as cli
from cdash.paths import data_paths
from cdash.setups import live, state
from cdash.setups.config import load_costs, setups_hash
from cdash.setups.data import utc
from cdash.store import app_db, market
from cdash.web.app import create_app
from tests_v2.test_setup_backtest import instrument, prices
from tests_v2.test_web import client_for
from tests_v2.test_web_pages import populated

TIMES = pd.date_range('2026-12-07', periods=320, freq='5min', tz='UTC')
TRIGGER = TIMES[10]
SOON = TIMES[12]        # shortly after the trigger
LATER = TIMES[-1]       # more than 24h after it


@pytest.fixture
def store():
    """market.duckdb with a planted S8 trigger: OI cap and a 2% premium for two snapshots."""
    paths = data_paths()
    paths.ensure()
    values = np.full(len(TIMES), 100.)
    values[10:12] = 102.
    cap = np.zeros(len(TIMES), dtype=bool)
    cap[10:12] = True
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        instrument(conn, 'hl:BTC', 'hl')
        prices(conn, TIMES, values, 'hl:BTC', True)
        market.upsert(conn, 'market_snapshots',
                      pd.DataFrame({'instrument_id': 'hl:BTC', 'ts': TIMES, 'at_oi_cap': cap}),
                      ['instrument_id', 'ts'])
    return paths


def alerts():
    with app_db.connect(data_paths()) as conn:
        return [dict(r) for r in conn.execute('SELECT * FROM alerts ORDER BY ts')]


def test_alert_logging_is_idempotent(store):
    assert live.run(store, SOON, emit=lambda text: None) == 0
    first = alerts()
    assert len(first) == 1
    alert = first[0]
    assert alert['setup'] == 'S8' and alert['instrument_id'] == 'hl:BTC' and alert['direction'] == 1
    assert alert['setups_hash'] == setups_hash()
    assert alert['alert_id'] == live.alert_id('S8', 'hl:BTC', TRIGGER)
    # Entry is the first snapshot after the trigger; the horizon is the registered 24h.
    assert pd.Timestamp(alert['entry_ts']) == TIMES[11] and alert['entry_price'] == 102.
    assert pd.Timestamp(alert['horizon_end']) == TRIGGER + pd.Timedelta('24h')
    for _ in range(2):
        live.run(store, SOON, emit=lambda text: None)
    assert [a['alert_id'] for a in alerts()] == [alert['alert_id']]
    # The second trigger inside the horizon is the same event, not a second alert.
    assert len(alerts()) == 1


def test_grading_waits_for_horizon_then_nets_costs(store):
    live.run(store, SOON, emit=lambda text: None)
    live.run(store, TIMES[200], emit=lambda text: None)
    with app_db.connect(store) as conn:
        assert conn.execute('SELECT count(*) FROM alert_grades').fetchone()[0] == 0
        assert conn.execute("SELECT status FROM alerts").fetchone()[0] == 'open'
    live.run(store, LATER, emit=lambda text: None)
    cost = load_costs().for_backtest('crypto_major', 'hl')
    with app_db.connect(store) as conn:
        grade = dict(conn.execute('SELECT * FROM alert_grades').fetchone())
        assert conn.execute("SELECT status FROM alerts").fetchone()[0] == 'graded'
    assert grade['gross'] == pytest.approx(200.)       # premium 2% -> 0 at the exit
    assert grade['cost'] == pytest.approx(cost)
    assert grade['return_net'] == pytest.approx(200. - cost)
    assert grade['hit'] == 1 and grade['outcome'] == 'win'
    live.run(store, LATER, emit=lambda text: None)
    with app_db.connect(store) as conn:
        assert conn.execute('SELECT count(*) FROM alert_grades').fetchone()[0] == 1


def test_missing_exit_is_ungradable_after_the_window(store):
    live.run(store, SOON, emit=lambda text: None)
    with market.write_session(store, 'test') as conn:
        conn.execute("DELETE FROM market_snapshots WHERE ts > ?", [TIMES[20]])
    late = utc(TRIGGER) + pd.Timedelta('24h') + live.UNGRADABLE_AFTER + pd.Timedelta('1h')
    live.run(store, late, emit=lambda text: None)
    with app_db.connect(store) as conn:
        assert conn.execute('SELECT status FROM alerts').fetchone()[0] == 'ungradable'
        row = conn.execute('SELECT outcome, hit FROM alert_grades').fetchone()
    assert row['outcome'] == 'ungradable' and row['hit'] is None


def insert_graded(conn, aid, hash_, ts, net, instrument_id='hl:BTC'):
    conn.execute('''INSERT INTO alerts (alert_id, setup, instrument_id, ts, horizon_h, status, setups_hash, direction)
        VALUES (?, 'S8', ?, ?, 24, 'graded', ?, 1)''', [aid, instrument_id, state.stamp(ts), hash_])
    conn.execute('INSERT INTO alert_grades (alert_id, horizon_h, graded_at, return_net, outcome, hit) '
                 'VALUES (?, 24, ?, ?, ?, ?)', [aid, state.stamp(ts + pd.Timedelta('2D')), net,
                                                'win' if net > 0 else 'loss', int(net > 0)])


def test_hash_change_separates_records():
    paths = data_paths()
    now = utc('2026-12-20')
    with app_db.connect(paths, write=True) as conn:
        for i, net in enumerate([10., -4., 6.]):
            insert_graded(conn, f'old{i}', 'oldhash', now - pd.Timedelta(days=9 - 2 * i), net)
        for i, net in enumerate([-5., -7.]):
            insert_graded(conn, f'new{i}', setups_hash(), now - pd.Timedelta(days=3 - i), net)
        # A different market in the same hour is the same independent event.
        insert_graded(conn, 'twin', setups_hash(), now - pd.Timedelta(days=3), -9., 'hl:ETH')
    result = state.build_state(paths, now)
    s8 = next(s for s in result['setups'] if s['id'] == 'S8')
    by_hash = {r['setups_hash']: r for r in s8['records']}
    assert set(by_hash) == {'oldhash', setups_hash()}
    old, new = by_hash['oldhash'], by_hash[setups_hash()]
    assert (old['n'], old['hit_rate'], old['current']) == (3, pytest.approx(2 / 3), False)
    assert old['mean_net'] == pytest.approx(4.)
    assert new['current'] and new['n'] == 2 and new['hit_rate'] == 0
    assert new["mean_net"] == pytest.approx(-7.)  # (-5 and -9 in one hour) -> -7, then -7


def test_fast_checks_log_s8_and_failures_are_events(store, monkeypatch):
    assert live.fast_checks(store, SOON, 'run-1') == []
    assert [a['source'] for a in alerts()] == ['tick']
    assert len(alerts()) == 1
    live.fast_checks(store, SOON, 'run-1')
    assert len(alerts()) == 1

    def broken(*args, **kwargs):
        raise RuntimeError('boom with detail')

    monkeypatch.setattr(live, 'candidates', broken)
    events = live.fast_checks(store, SOON, 'run-2')
    assert {e['source'] for e in events} == {'setups:S2', 'setups:S7', 'setups:S8'}
    assert all(e['severity'] == 'warning' and 'RuntimeError' in e['message'] and 'detail' not in e['message']
               for e in events)
    skipped = live.fast_checks(store, SOON, 'run-3', budget_s=-1)
    assert len(skipped) == 3 and all('budget' in e['message'] and e['severity'] == 'info' for e in skipped)


def test_fast_checks_without_market_database_are_empty():
    assert live.fast_checks(data_paths(), SOON, 'run') == []


def synthetic_state(statuses, run_at='2026-12-07T10:00:00+00:00'):
    paths = data_paths()
    now = utc('2026-12-07T12:00')
    with app_db.connect(paths, write=True) as conn:
        for setup_id, status in statuses.items():
            conn.execute('''INSERT INTO setup_results (setup_id, run_at, setups_hash, costs_hash, period_start,
                period_end, events, status, summary_json, limitations) VALUES (?, ?, ?, 'c', NULL, ?, 40, ?, ?, ?)''',
                         [setup_id, run_at, setups_hash(), str(now), status,
                          json.dumps({'specs': {'primary': {'status': status, 'independent_events': 40,
                                                            'hit_rate': .6, 'base_rate': .5}},
                                      'input_coverage': ['coverage note for ' + setup_id]}),
                          json.dumps(['limitation for ' + setup_id])])
        conn.execute('''INSERT OR IGNORE INTO alerts (alert_id, setup, instrument_id, ts, horizon_h, status, setups_hash,
            direction, entry_ts, entry_price, horizon_end) VALUES ('a1', 'S8', 'hl:BTC', ?, 24, 'open', ?, 1, ?, 101.5, ?)''',
                     ['2026-12-07T11:00:00.000000Z', setups_hash(), '2026-12-07T11:05:00.000000Z',
                      '2026-12-08T11:00:00.000000Z'])
    return state.build_state(paths, now)


def test_home_shows_only_passed_setups_and_setups_page_shows_all():
    result = synthetic_state({'S8': 'passed', 'S2': 'incubating', 'S1': 'failed'})
    populated({'setups_state': result})
    with client_for(create_app()) as client:
        home = client.get('/').text
        assert 'No setup has passed its test yet' not in home
        assert 'S8 OI cap' in home and 'hl:BTC' in home
        assert 'S1 Cascade exhaustion' not in home and 'S2 Funding squeeze' not in home
        page = client.get('/setups')
        assert page.status_code == 200
        for text in ('Cascade exhaustion', 'Funding squeeze', 'failed', 'incubating', 'coverage note for S1',
                     'limitation for S2', 'Live record: no graded alerts yet', 'Trigger:'):
            assert text in page.text
        detail = client.get('/m/hl:BTC').text
        assert 'Setup history' in detail and 'S8' in detail and 'No alert has fired' not in detail
    populated({'setups_state': synthetic_state({'S8': 'failed', 'S2': 'incubating'}, '2026-12-07T11:00:00+00:00')})
    with client_for(create_app()) as client:
        assert 'No setup has passed its test yet' in client.get('/').text


def test_stale_pass_after_a_config_change_does_not_count():
    result = synthetic_state({'S8': 'passed'})
    with app_db.connect(data_paths(), write=True) as conn:
        conn.execute("UPDATE setup_results SET setups_hash = 'changed'")
    result = state.build_state(data_paths(), utc('2026-12-07T12:00'))
    s8 = next(s for s in result['setups'] if s['id'] == 's8'.upper())
    assert s8['status'] == 'incubating' and 'earlier pre-registration' in s8['status_note']


def test_pages_render_from_an_empty_root():
    with client_for(create_app()) as client:
        assert client.get('/setups').status_code == 200
        assert 'Funding squeeze' in client.get('/setups').text
        assert client.get('/').status_code == 200
    assert not data_paths().app_db.exists()


def test_old_app_db_without_new_columns_is_a_gap_not_a_crash():
    paths = data_paths()
    paths.root.mkdir(parents=True)
    with sqlite3.connect(paths.app_db) as conn:
        conn.execute('CREATE TABLE setup_results (setup_id TEXT)')
    result = state.build_state(paths, utc('2026-12-07'))
    assert result['gaps'] and len(result['setups']) == 8


def test_cli_registers_setups_run():
    result = CliRunner().invoke(cli, ['setups', 'run'])
    assert result.exit_code == 0, result.output
    assert 'No market database yet' in result.output


def test_tick_fast_check_problems_do_not_fail_the_tick(monkeypatch):
    from cdash.pipeline.tick import tick
    from tests_v2.test_hyperliquid import NOW, handler, make_client

    def broken(*args, **kwargs):
        raise RuntimeError('boom')

    monkeypatch.setattr(live, 'candidates', broken)
    client, _ = make_client(handler)
    try:
        assert tick(data_paths(), NOW, client=client) == 0
    finally:
        client.close()
    status = json.loads((data_paths().status / 'tick.json').read_text())
    assert status['status'] == 'ok'
    assert {e['source'] for e in status['quality_events']} == {'setups:S2', 'setups:S7', 'setups:S8'}
    assert status['stages']['setups_fast']['status'] == 'degraded'
    with market.connect(data_paths()) as conn:
        assert conn.execute("SELECT count(*) FROM quality_events WHERE stage = 'setups'").fetchone()[0] == 3
