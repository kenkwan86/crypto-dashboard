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
        assert 'ranking is noise' in client.get('/wallets').text
        assert client.get('/wallet/unknown').status_code == 404
        response = client.get('/wallet/' + ADDRESS)
        assert response.status_code == (200 if populated else 404)
        if populated:
            assert 'Marked equity curve' in response.text
            assert 'BTC: HL 1h candle closes (synthetic)' in response.text
            assert 'BTC: HL 1h candle closes (synthetic)' in client.get('/wallets').text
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
        for address, rank in [('top', 200), ('outside', 201)]:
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


@pytest.mark.parametrize('share, warning', [(.2, True), (.3, False), (.8, False)])
def test_measured_persistence_banner(share, warning):
    generation()
    write(data_paths(), rank_persistence=Artifact('history', pd.DataFrame([
        dict(segment='crypto', week_share=share, date=NOW, source='synthetic', as_of=NOW),
        dict(segment='equity_macro', week_share=share, date=NOW, source='synthetic', as_of=NOW)])))
    with client_for(create_app()) as client:
        text = client.get('/wallets').text
        assert ('ranking is noise' in text) == warning
        assert ('below 30%' in text) == warning


def test_flow_uses_generation_day():
    write(data_paths(), flow=Artifact('intraday', pd.DataFrame([
        dict(instrument='hl:OLD', session_day='2026-12-06', bought_usd=12, source='synthetic', as_of=NOW),
        dict(instrument='hl:TODAY', session_day='2026-12-07', bought_usd=34, source='synthetic', as_of=NOW)])))
    with client_for(create_app()) as client:
        text = client.get('/flow').text
        assert 'hl:TODAY' in text
        assert 'hl:OLD' not in text
