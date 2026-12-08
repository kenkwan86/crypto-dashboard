"""Briefs: facts come only from the serving generation and app.db; claude is mocked."""

import json
import subprocess
from types import SimpleNamespace

import pandas as pd
import pytest
from typer.testing import CliRunner

from cdash import briefs
from cdash.cli import app as cli
from cdash.paths import data_paths
from cdash.serving.publish import Artifact
from cdash.setups.data import utc
from cdash.store import app_db, market
from cdash.web.app import create_app
from cdash.web.pages import daily_brief
from tests_v2.test_serving import NOW, write
from tests_v2.test_web import client_for

LATER = NOW + pd.Timedelta('1h')
BODY = 'Bottom line: positioning is calm.\n' + 'Detail line with facts. ' * 19 + 'Done.'


def generation():
    leverage = pd.DataFrame([dict(bucket='crypto majors', hl_oi_usd=2e6, observed_at=NOW, source='hl meta',
                                  hl_oi_change_24h=.05)])
    regime = pd.DataFrame([dict(ts=NOW, regime=.4, source='regime build'), dict(ts=NOW - pd.Timedelta('1D'), regime=.2)])
    state = {'as_of': NOW.isoformat(), 'source': 'app.db', 'gaps': [],
             'setups': [{'id': 'S8', 'name': 'OI cap', 'status': 'incubating', 'horizon': '24h',
                         'open_alerts': [], 'records': []}]}
    return write(data_paths(), leverage_map=Artifact('intraday', leverage), regime=Artifact('history', regime),
                 movers=Artifact('intraday', pd.DataFrame(columns=['instrument_id', 'period'])),
                 setups_state=Artifact('intraday', state))


def fake_claude(calls, *, code=0, out=BODY, error=None):
    def run(command, **kwargs):
        calls.append(SimpleNamespace(command=command, **kwargs))
        if error:
            raise error
        return subprocess.CompletedProcess(command, code, stdout=out, stderr='not logged in' if code else '')
    return run


def stored(kind='daily'):
    with app_db.connect(data_paths()) as conn:
        return [dict(r) for r in conn.execute('SELECT * FROM briefs WHERE kind = ? ORDER BY created_at', [kind])]


def test_facts_carry_as_of_and_source_and_gaps_are_listed():
    generation()
    bundle = briefs.daily_bundle(data_paths(), LATER)
    assert bundle['generation_id'] and bundle['facts']
    for fact in bundle['facts']:
        assert fact['as_of'] and fact['source'] and fact['age_hours'] is not None, fact['id']
    ids = {f['id'] for f in bundle['facts']}
    assert {'leverage_map', 'regime', 'setups'} <= ids
    leverage = next(f for f in bundle['facts'] if f['id'] == 'leverage_map')
    assert leverage['source'] == 'hl meta' and leverage['age_hours'] == 1.0
    # Never invented: what the generation lacks is named, not filled.
    gaps = ' '.join(bundle['gaps'])
    for title in ('Rolling 24h liquidations by coin', 'Off-hours move board', 'Followed-wallet consensus',
                  'Biggest 24h OI and funding movers'):
        assert title in gaps
    assert 'Source health' in gaps
    json.dumps(bundle, allow_nan=False)


def test_old_generation_is_a_gap():
    generation()
    bundle = briefs.daily_bundle(data_paths(), NOW + pd.Timedelta('9h'))
    assert any('9.0 hours old' in g for g in bundle['gaps'])


def test_daily_brief_calls_claude_without_tools_and_stores(monkeypatch):
    generation()
    calls = []
    monkeypatch.setattr(briefs.subprocess, 'run', fake_claude(calls))
    assert briefs.daily(data_paths(), LATER) == 0
    (call,) = calls
    assert call.command[1:3] == ['-p', '--model'] and call.command[3] == 'sonnet'
    assert call.command[-2:] == ['--tools', ''] and call.timeout == 600
    assert 'Use only the supplied facts' in call.input and 'leverage_map' in call.input
    assert 'gaps' in call.input and 'No setup has passed its test yet' in call.input
    (row,) = stored()
    assert row['status'] == 'ok' and row['body'] == BODY and row['model'] == 'sonnet'
    assert row['generation_id'] and json.loads(row['facts_json'])['facts']
    assert pd.Timestamp(row['as_of']) == pd.Timestamp(NOW)
    text = (data_paths().briefs / '2026-12-07-daily.md').read_text()
    assert 'Bottom line' in text and 'As of' in text


def test_model_comes_from_settings(monkeypatch):
    generation()
    monkeypatch.setenv('CDASH_BRIEF_MODEL', 'opus')
    from cdash.settings import get_settings
    get_settings.cache_clear()
    calls = []
    monkeypatch.setattr(briefs.subprocess, 'run', fake_claude(calls))
    briefs.daily(data_paths(), LATER)
    assert calls[0].command[3] == 'opus' and stored()[0]['model'] == 'opus'


@pytest.mark.parametrize('kwargs,reason', [
    ({'code': 1}, 'claude failed (1): not logged in'),
    ({'out': 'short'}, 'only 5 characters'),
    ({'error': subprocess.TimeoutExpired('claude', 600)}, 'timed out after 600 seconds'),
    ({'error': FileNotFoundError('claude')}, 'could not be started'),
])
def test_failure_is_stored_with_reason(monkeypatch, kwargs, reason):
    generation()
    monkeypatch.setattr(briefs.subprocess, 'run', fake_claude([], **kwargs))
    assert briefs.daily(data_paths(), LATER) == 1
    (row,) = stored()
    assert row['status'] == 'failed' and reason in row['reason'] and row['body'] is None
    assert not list(data_paths().briefs.glob('*.md'))


def test_no_generation_fails_without_calling_claude(monkeypatch):
    calls = []
    monkeypatch.setattr(briefs.subprocess, 'run', fake_claude(calls))
    assert briefs.daily(data_paths(), LATER) == 1
    assert not calls and 'No serving generation' in stored()[0]['reason']


def test_home_shows_latest_brief_then_failure(monkeypatch):
    generation()
    monkeypatch.setattr(briefs.subprocess, 'run', fake_claude([]))
    briefs.daily(data_paths(), LATER)
    with client_for(create_app()) as client:
        home = client.get('/').text
        assert 'Bottom line: positioning is calm.' in home and 'as of 07 Dec 2026' in home
    monkeypatch.setattr(briefs.subprocess, 'run', fake_claude([], code=1))
    briefs.daily(data_paths(), LATER + pd.Timedelta('1s'))
    with client_for(create_app()) as client:
        home = client.get('/').text
        assert 'latest daily brief failed' in home and 'not logged in' in home
        assert 'Bottom line: positioning is calm.' in home  # last good brief follows
    before = data_paths().app_db.read_bytes()
    assert 'failed' in daily_brief(data_paths(), utc(NOW))['note']
    assert data_paths().app_db.read_bytes() == before


def seed_week():
    """Wallet scores a week apart, universe snapshots, and graded alerts, as written by other jobs."""
    paths = data_paths()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        for day, followed in (('2026-11-30', ['a', 'b']), ('2026-12-07', ['b', 'c'])):
            for address in ('a', 'b', 'c'):
                conn.execute("INSERT INTO wallet_scores (date, address, segment, followed) VALUES (?, ?, 'crypto', ?)",
                             [day, address, address in followed])
        conn.execute("INSERT INTO wallet_rank_persistence (date, segment, week_share, month_share) "
                     "VALUES ('2026-12-07', 'crypto', .8, NULL)")
        for as_of, members in (('2026-11-30', ['hl:BTC', 'hl:OLD']), ('2026-12-07', ['hl:BTC', 'hl:NEW'])):
            for member in members:
                conn.execute('INSERT INTO universe_membership (as_of, instrument_id) VALUES (?, ?)', [as_of, member])
    with app_db.connect(paths, write=True) as conn:
        conn.execute('''INSERT INTO alerts (alert_id, setup, instrument_id, ts, horizon_h, status, setups_hash, direction)
            VALUES ('w1', 'S8', 'hl:BTC', '2026-12-04T00:00:00.000000Z', 24, 'graded', 'h', 1)''')
        conn.execute("INSERT INTO alert_grades (alert_id, horizon_h, graded_at, return_net, outcome, hit) "
                     "VALUES ('w1', 24, '2026-12-05T00:00:00.000000Z', 12.5, 'win', 1)")


def test_weekly_runs_grading_and_universe_then_reviews(monkeypatch):
    generation()
    seed_week()
    steps = []
    from cdash.setups import live
    monkeypatch.setattr(live, 'run', lambda paths, now, **kw: steps.append(('grading', kw)) or 0)
    monkeypatch.setattr('cdash.universe.universe', lambda paths, now, **kw: steps.append(('universe', {})) or 0)
    calls = []
    monkeypatch.setattr(briefs.subprocess, 'run', fake_claude(calls, out='# Week\n' + 'review text ' * 30))
    assert briefs.weekly(data_paths(), utc('2026-12-07T15:00'), emit=lambda text: None) == 0
    assert steps == [('grading', {'emit': steps[0][1]['emit'], 'evaluate': False}), ('universe', {})]
    facts = {f['id']: f for f in json.loads(stored('weekly')[0]['facts_json'])['facts']}
    assert facts['followed_set']['value']['crypto'] == {
        'latest_ranking': '2026-12-07', 'compared_with': '2026-11-30', 'entered': ['c'], 'exited': ['a'],
        'followed_now': 2}
    assert facts['universe_changes']['value']['added'] == ['hl:NEW']
    assert facts['universe_changes']['value']['removed'] == ['hl:OLD']
    assert facts['week_alerts']['value'][0]['return_net'] == 12.5
    assert {r['setup'] for r in facts['setup_records']['value']} >= {'S7', 'S8'}
    assert facts['rank_persistence']['value'][0]['week_share'] == .8
    for fact in facts.values():
        assert fact['as_of'] and fact['source']
    assert 'weekly review' in calls[0].input
    assert (data_paths().briefs / '2026-12-07-weekly.md').exists()


def test_weekly_step_failures_become_gaps(monkeypatch):
    generation()
    from cdash.setups import live

    def boom(*args, **kwargs):
        raise RuntimeError('network down')

    monkeypatch.setattr(live, 'run', lambda *a, **k: 0)
    monkeypatch.setattr('cdash.universe.universe', boom)
    monkeypatch.setattr(briefs.subprocess, 'run', fake_claude([], out='# Week\n' + 'x ' * 150))
    assert briefs.weekly(data_paths(), utc('2026-12-07T15:00'), emit=lambda text: None) == 0
    gaps = json.loads(stored('weekly')[0]['facts_json'])['gaps']
    assert any('Universe rebuild did not complete' in g for g in gaps)


def test_cli_commands_exist(monkeypatch):
    monkeypatch.setattr(briefs.subprocess, 'run', fake_claude([]))
    runner = CliRunner()
    assert runner.invoke(cli, ['brief']).exit_code == 1  # no generation: stored failure, nonzero exit
    assert stored()[0]['status'] == 'failed'
    assert 'weekly' in runner.invoke(cli, ['--help']).output


STRUCTURED = json.dumps(dict(
    bottom_line='Leverage is calm and **no setup** has passed.',
    sections=[dict(title='What changed overnight', headline='OI fell 4%.', points=['Majors <b>down</b> 4.1%.']),
              dict(title='Wallets', headline='', points=['One wallet sold $1.4M BTC.'])]))


def test_structured_daily_brief_is_stored_as_json_and_renders_as_cards(monkeypatch):
    generation()
    calls = []
    monkeypatch.setattr(briefs.subprocess, 'run', fake_claude(calls, out='```json\n' + STRUCTURED + '\n```'))
    assert briefs.daily(data_paths(), LATER) == 0
    body = json.loads(stored()[-1]['body'])
    assert body['bottom_line'].startswith('Leverage is calm') and len(body['sections']) == 2
    assert '## Wallets' in (data_paths().briefs / '2026-12-07-daily.md').read_text()
    cards = daily_brief(data_paths(), utc(LATER))['cards']
    assert [c['title'] for c in cards] == ['Bottom line', 'What changed overnight', 'Wallets']
    assert cards[0]['lead'] and '<strong>no setup</strong>' in cards[0]['html']
    assert '&lt;b&gt;' in cards[1]['html']  # model text is never raw HTML


def test_markdown_brief_falls_back_to_one_card_per_heading():
    from cdash.web.pages import brief_cards
    cards = brief_cards('## Bottom line\nCalm.\n\n## Wallets\n- one\n- two')
    assert [c['title'] for c in cards] == ['Bottom line', 'Wallets'] and cards[0]['lead']
    assert briefs.structured_brief('not json at all') is None


def test_daily_rows_are_dated_by_the_end_of_their_day():
    from types import SimpleNamespace
    frame = pd.DataFrame({'ts': [pd.Timestamp('2026-12-07T00:00Z')], 'regime': [-0.5], 'source': ['x']})
    snap = SimpleNamespace(table=lambda name: frame, manifest={}, as_of='2026-12-08T07:30:00+00:00')
    bundle = briefs.Bundle('daily', pd.Timestamp('2026-12-08T07:30Z'), snap)
    bundle.table('regime', 'regime', 'Regime', period=pd.Timedelta(days=1))
    bundle.table('regime', 'regime_raw', 'Regime')
    dated, raw = bundle.facts
    assert dated['age_hours'] == 7.5 and raw['age_hours'] == 31.5
