"""Offline wallet routes, app state, budgets and serving selection."""
import json
import subprocess
import sys

import pandas as pd
import pytest

from cdash.paths import data_paths
from cdash.serving.publish import Artifact
from cdash.serving.wallets import build
from cdash.store import app_db, market
from cdash.web.app import create_app
from tests_v2.test_serving import NOW, write
from tests_v2.test_web import client_for

ADDRESS = '0x123456789012345678901234567890123456abcd'


def generation(count=1):
    rows = [dict(address=ADDRESS if n == 0 else '0x' + f'{n:040x}', segment=segment,
                 quality_rank=n+1, tradytics_rank=n+1, followed=True, control=False,
                 **{'class': 'directional'}, pnl=42, win_rate=.7, profit_factor=2,
                 covered_from=NOW, covered_to=NOW, ceiling_hit=False, underwater=False,
                 as_of=NOW, source='synthetic wallet observations', mark_as_of=NOW.isoformat(),
                 coverage_note='BTC: HL 1h candle closes (synthetic)')
            for segment in ('crypto', 'equity_macro') for n in range(count)]
    observation = dict(address=ADDRESS, instrument='hl:BTC', ts=NOW.isoformat(),
                       source='synthetic wallet observations', as_of=NOW.isoformat(),
                       size=1, liquidation_price=90, notional_usd=100, side='B', label='open',
                       first_seen_at=NOW.isoformat(), last_fill_ts=NOW.isoformat())
    profile = dict(address=ADDRESS, daily=json.dumps([dict(date=NOW.isoformat(), segment='crypto', account_value=100)]),
                   trips=json.dumps([observation]), positions=json.dumps([observation]),
                   prints=json.dumps([observation]), markets=json.dumps(['hl:BTC']), as_of=NOW, source='synthetic')
    return write(data_paths(), wallet_rankings=Artifact('history', pd.DataFrame(rows)),
                 wallet_profiles=Artifact('intraday', pd.DataFrame([profile])),
                 prints_feed=Artifact('intraday', pd.DataFrame([observation])))


@pytest.mark.parametrize('populated', [False, True])
def test_routes_and_unknown(populated):
    if populated:
        generation()
    with client_for(create_app()) as client:
        for route in ['/wallets', '/flow', '/consensus']:
            response = client.get(route)
            assert response.status_code == 200
            assert len(response.content) < 500_000
        assert 'traders worth following' in client.get('/wallets').text
        assert client.get('/wallet/unknown').status_code == 404
        response = client.get('/wallet/' + ADDRESS)
        assert response.status_code == (200 if populated else 404)
        if populated:
            assert 'Open positions' in response.text
            assert 'BTC: HL 1h candle closes (synthetic)' in response.text
            assert 'liquidation prices' in response.text
            assert len(response.content) < 500_000
            assert '0x1234…abcd' in client.get('/flow').text
            assert '0x1234…abcd' not in client.get('/flow?side=A').text
            assert '0x1234…abcd' not in client.get('/flow?label=add').text
            assert '0x1234…abcd' not in client.get('/flow?instrument=hl:ETH').text


def test_labels_pins_and_origin():
    generation()
    with client_for(create_app()) as client:
        base = '/wallet/' + ADDRESS
        for origin in (None, 'null', 'https://evil.invalid', 'http://testserver.evil'):
            headers = {'origin': origin} if origin else {}
            assert client.post(base + '/label', data={'label': 'no'}, headers=headers).status_code == 403
        headers = {'origin': 'http://testserver'}
        assert client.post(base + '/label', data={'label': '<script>mine</script>'}, headers=headers).status_code == 200
        assert '&lt;script&gt;mine&lt;/script&gt;' in client.get(base).text
        assert client.post(base + '/pin', data={'pinned': '1'}, headers=headers).status_code == 200
        with app_db.connect(data_paths()) as conn:
            assert conn.execute('SELECT label FROM wallet_labels').fetchone()[0] == '<script>mine</script>'
            assert conn.execute('SELECT address FROM pinned_wallets').fetchone()[0] == ADDRESS
        assert 'Unpin' in client.get(base).text
        client.post(base + '/pin', data={'pinned': '0'}, headers=headers)
        with app_db.connect(data_paths()) as conn:
            assert not conn.execute('SELECT * FROM pinned_wallets').fetchall()


def test_rankings_budget_and_persistence():
    generation(250)
    with client_for(create_app()) as client:
        response = client.get('/wallets')
        assert len(response.content) < 500_000
        assert 'ranking-panel' in response.text


def test_profile_artifact_selection_and_cutoff():
    paths = data_paths()
    paths.ensure()
    with app_db.connect(paths, write=True) as conn:
        conn.execute('INSERT INTO pinned_wallets VALUES (?, ?)', (ADDRESS, NOW.isoformat()))
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        for address, rank in [('top', 100), ('outside', 101)]:
            conn.execute('''INSERT INTO wallet_scores(date,address,segment,as_of,quality_rank,metrics)
                VALUES (?,?,'crypto',?,?,?)''', [NOW.date(), address, NOW, rank, json.dumps(dict(pnl=42, coverage_note='BTC: missing hourly marks', mark_as_of=NOW.isoformat()))])
        conn.execute('INSERT INTO wallet_daily(address,date,segment,account_value) VALUES (?,?,?,?)',
                     [ADDRESS, NOW.date(), 'crypto', 123])
        conn.execute('INSERT INTO wallet_daily(address,date,segment,account_value) VALUES (?,?,?,?)',
                     [ADDRESS, (NOW+pd.Timedelta(days=1)).date(), 'crypto', 999])
        conn.execute("INSERT INTO wallet_rank_persistence VALUES (?, 'crypto', .2, NULL, 'Observed overlap')", [(NOW-pd.Timedelta(days=7)).date()])
        conn.execute("INSERT INTO wallet_rank_persistence VALUES (?, 'crypto', NULL, NULL, 'Awaiting ranked history')", [NOW.date()])
        conn.execute("INSERT INTO wallet_rank_persistence VALUES (?, 'crypto', .4, .6, 'Observed overlap')", [(NOW-pd.Timedelta(days=30)).date()])
        rankings, persistence, profiles = build(conn, paths, NOW)
    assert persistence.week_share.tolist() == [.4, .2]
    assert persistence.month_share.dropna().tolist() == [.6]
    assert set(profiles.address) == {ADDRESS, 'top'}
    assert rankings.pnl.tolist() == [42, 42]
    assert rankings.coverage_note.tolist() == ['BTC: missing hourly marks'] * 2
    assert rankings.mark_as_of.tolist() == [NOW.isoformat()] * 2
    assert json.loads(profiles.set_index('address').loc[ADDRESS, 'daily'])[0]['account_value'] == 123


def test_web_wallets_do_not_import_duckdb():
    result = subprocess.run([sys.executable, '-c',
        "import sys; import cdash.web.app; assert 'duckdb' not in sys.modules"], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_flow_uses_generation_day():
    write(data_paths(), flow=Artifact('intraday', pd.DataFrame([
        dict(instrument='hl:OLD', session_day='2026-12-06', bought_usd=12, source='synthetic', as_of=NOW),
        dict(instrument='hl:TODAY', session_day='2026-12-07', bought_usd=34, source='synthetic', as_of=NOW)])))
    with client_for(create_app()) as client:
        text = client.get('/flow').text
        today = text[text.index('today (UTC)'):text.index('last 7 days')]
        assert '>TODAY<' in today and '>OLD<' not in today


def test_wallet_actions_roll_up_slices_per_wallet_market_and_side():
    from types import SimpleNamespace

    from cdash.web.wallets import wallet_actions
    now = pd.Timestamp('2026-12-08T08:00Z')
    prints = pd.DataFrame([
        dict(address='0xa', instrument='hl:BTC', side='B', label='open', notional_usd=1000., size=1., avg_px=1000.,
             first_fill_ts=now - pd.Timedelta(minutes=30), last_fill_ts=now - pd.Timedelta(minutes=29), source='s', as_of=now),
        dict(address='0xa', instrument='hl:BTC', side='B', label='add', notional_usd=3000., size=2., avg_px=1500.,
             first_fill_ts=now - pd.Timedelta(minutes=10), last_fill_ts=now - pd.Timedelta(minutes=9), source='s', as_of=now),
        dict(address='0xa', instrument='hl:BTC', side='B', label='open', notional_usd=9000., size=9., avg_px=1000.,
             first_fill_ts=now - pd.Timedelta(hours=6), last_fill_ts=now - pd.Timedelta(hours=6), source='s', as_of=now),
    ])
    snapshot = SimpleNamespace(table=lambda name: None, manifest={})
    actions = wallet_actions(snapshot, prints, now)
    row = actions.iloc[0]
    assert len(actions) == 1 and row.prints == 2 and row.notional_usd == 4000
    assert row.vwap == (1000 + 3000) / 3 and row.labels == 'open, add'
