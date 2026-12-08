"""Market page contract checks using only synthetic serving generations."""

import json
import sqlite3
import subprocess
import sys

import pandas as pd
import pytest

from cdash.paths import data_paths
from cdash.serving.publish import Artifact
from cdash.serving.reader import Snapshot, open_current
from cdash.web.app import create_app
from cdash.web.pages import build_page, chart_panel, daily_brief, panel
from tests_v2.test_serving import NOW, write
from tests_v2.test_web import client_for

ROUTES = {
    '/': ['No daily brief has been generated yet', 'Live setups', 'Leverage map', 'Followed wallets',
          'Cascade monitor', 'OI movers', 'Regime context'],
    '/crypto': ['Crypto majors', 'Crypto universe', 'Funding / hour', 'Funding z90',
                'Basis Binance − HL', 'Crowding', 'Rolling 24h liquidations'],
    '/tradfi': ['Index perps', 'Single-stock and ETF perps', 'Pre-IPO perps', 'Commodity perps',
                'Cash reference', 'Followed-wallet consensus'],
    '/leverage': ['OI by asset class', 'OI over time — Venue', 'OI up / price flat',
                  'Build leaderboard', 'Unwind leaderboard', 'Whale liquidation clusters'],
    '/liquidations': ['Daily liquidations', 'Flush events', 'Flush after-effects', 'not independent'],
    '/regime': ['Regime score and components', 'descriptive only', 'DVOL', 'Term structure and 25-delta skew', 'Vol spread'],
    '/lab': ['Forward returns by regime bucket', 'survivorship bias', 'availability timestamps'],
}

COLUMN_LABELS = {'Funding / hour', 'Funding z90', 'Basis Binance − HL', 'Crowding', 'Cash reference'}


def populated(extra=None):
    common = {'source': 'synthetic source', 'as_of': NOW, 'ts': NOW}
    latest = pd.DataFrame([
        dict(common, instrument_id='hl:BTC', base='BTC', asset_class='crypto', bucket='crypto majors',
             mark_px=100., prev_day_px=100., oi_usd=2e6, oi_change_24h=.1, oi_delta_24h=1e5,
             funding_per_hour=.00001, funding_annualised=.0876, funding_baseline=False),
        dict(common, instrument_id='hl:xyz:NVDA', base='NVDA', asset_class='equity', bucket='equity',
             mark_px=120., prev_day_px=100., oi_usd=3e6, oi_change_24h=-.1, oi_delta_24h=-1e5,
             funding_per_hour=.00000625, funding_annualised=.05475, funding_baseline=True),
    ])
    history = pd.DataFrame([
        dict(common, component='snapshot', instrument_id='hl:BTC', mark_px=100., oracle_px=80., oi_usd=2e6, premium=.001),
        dict(common, component='cash', instrument_id='hl:xyz:NVDA', date='2026-12-04', close=100.),
    ])
    artifacts = {
        'latest_snapshots': latest,
        'market_detail_series': history,
        'offhours_board': pd.DataFrame([dict(common, instrument_id='hl:xyz:NVDA', cash_session_open=False,
                                           cash_close=100., cash_date='2026-12-04', cash_source='HUD synthetic',
                                           move_since_cash_close=.2, calendar_source='synthetic calendar')]),
        'funding_history_hourly': pd.DataFrame([dict(common, instrument_id='hl:BTC', hour=NOW, funding_per_hour=.00001)]),
        'oi_history_hourly': pd.DataFrame([dict(common, hour=NOW, bucket='crypto majors', venue='hl', oi_usd=2e6)]),
        'regime': pd.DataFrame([dict(common, regime=.5, funding_z=.4)]),
        'options_metrics': pd.DataFrame([dict(common, currency='BTC', component='dvol', close=50.)]),
        'crypto_cross_section': pd.DataFrame([{**common, 'symbol': 'BTC', 'funding_z90': 1.2,
                                             'binance_hyperliquid_apr_%': 2.5,
                                             'binance_bybit_apr_%': -1.5, 'crowding': 'context fixture'}]),
        'flush_events': pd.DataFrame([dict(common, symbol='BTC', usd=123., ratio=.0001, z=3., side='long')]),
        'liquidations_daily': pd.DataFrame([dict(common, symbol='BTC', day=NOW, long_usd=123., short_usd=456.)]),
    }
    artifacts.update(extra or {})
    return write(data_paths(), **{key: Artifact('intraday' if key in {'latest_snapshots', 'offhours_board'} or isinstance(value, dict) else 'history', value) for key, value in artifacts.items()})


@pytest.mark.parametrize('has_data', [False, True])
def test_market_routes(has_data):
    if has_data:
        populated()
    with client_for(create_app()) as client:
        for route, labels in ROUTES.items():
            response = client.get(route)
            assert response.status_code == 200, (route, response.text)
            for label in labels:
                if not has_data and label in COLUMN_LABELS:
                    continue  # empty tables show their empty note, not column headers
                assert label in response.text, (route, label)
        assert client.get('/m/missing').status_code == 404
        detail = client.get('/m/hl:BTC')
        assert detail.status_code == (200 if has_data else 404)
        if has_data:
            for label in ['Price history', 'OI history', 'Funding history', 'Premium history', 'Recent followed-wallet prints', 'Setup history']:
                assert label in detail.text
            tradfi = client.get('/tradfi').text
            assert 'pinned at baseline' in tradfi and 'HUD synthetic' in tradfi
            assert '+20.00%' in tradfi
            crypto = client.get('/crypto').text
            assert '+0.10 bp' in crypto and '+8.76%' in crypto
            home = client.get('/').text
            positions = [home.index(label) for label in ROUTES['/']]
            assert positions == sorted(positions)
            assert 'Off-hours move board' in home
            assert 'synthetic source' in home and str(NOW.date()) in home
    assert not data_paths().db_path.exists()
    assert not data_paths().app_db.exists()


def test_manifest_notes_and_chart_nulls():
    snap = Snapshot(manifest={'notes': {'regime': 'Not built by collect yet.'}})
    assert panel(snap, 'regime', 'Regime')['empty'] == 'Not built by collect yet.'
    data = pd.DataFrame({'ts': [NOW, NOW], 'value': [1., float('nan')], 'source': ['fixture'] * 2, 'as_of': [NOW] * 2})
    chart = chart_panel(snap, 'regime', 'Example', [('value', 'Value')], data=data)['chart']
    assert chart['data'][0]['y'] == [1., None]
    json.dumps(chart, allow_nan=False)


def test_brief_is_read_only_and_cutoff_bound():
    paths = data_paths()
    paths.root.mkdir(parents=True)
    with sqlite3.connect(paths.app_db) as conn:
        conn.execute('CREATE TABLE briefs (as_of TEXT, kind TEXT, body TEXT)')
        conn.executemany('INSERT INTO briefs VALUES (?, ?, ?)', [
            (NOW.isoformat(), 'daily', '<script>safe escaped body</script>'),
            ((pd.Timestamp(NOW) + pd.Timedelta(days=1)).isoformat(), 'daily', 'future brief'),
        ])
    before = paths.app_db.read_bytes()
    result = daily_brief(paths, pd.Timestamp(NOW))
    html = ' '.join(str(card['html']) for card in result['cards'])
    assert 'safe escaped body' in html and 'future brief' not in html and '<script>' not in html
    populated()
    with client_for(create_app()) as client:
        text = client.get('/').text
        assert '&lt;script&gt;safe escaped body&lt;/script&gt;' in text
        assert 'future brief' not in text
    assert paths.app_db.read_bytes() == before


def test_all_page_builders_without_duckdb():
    populated()
    result = subprocess.run([sys.executable, '-c', '''
import sys
import pandas as pd
from cdash.paths import data_paths
from cdash.serving.reader import open_current
from cdash.web.pages import build_page
paths = data_paths()
snapshot = open_current(paths)
for route in ['/', '/crypto', '/tradfi', '/leverage', '/liquidations', '/regime', '/lab', '/m/']:
    build_page(snapshot, route, paths, now=pd.Timestamp(snapshot.as_of), instrument='hl:BTC')
assert 'duckdb' not in sys.modules
'''], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_closed_cash_and_divergence_selection():
    populated()
    snap = open_current(data_paths())
    sections, _ = build_page(snap, '/leverage', data_paths(), now=pd.Timestamp(NOW))
    divergence = next(s for s in sections if s['title'].startswith('OI up'))
    assert len(divergence['rows']) == 1
    assert divergence['rows'][0][0]['text'] == 'BTC'


def test_basis_units_and_oracle_context():
    populated()
    snap = open_current(data_paths())
    sections, _ = build_page(snap, '/crypto', data_paths(), now=pd.Timestamp(NOW))
    universe = next(s for s in sections if s['title'] == 'Crypto universe')
    row = dict(zip(universe['columns'], universe['rows'][0], strict=True))
    assert row['Basis Binance − HL (APR pts)']['text'] == '2.5'
    assert row['Basis Binance − Bybit (APR pts)']['text'] == '-1.5'
    sections, _ = build_page(snap, '/m/', data_paths(), now=pd.Timestamp(NOW), instrument='hl:BTC')
    premium = next(s for s in sections if s['title'] == 'Premium history')
    trace = next(t for t in premium['chart']['data'] if 'Mark / oracle' in t['name'])
    assert trace['y'] == [.25]
    assert 'not an observed spot trade' in premium['note']
    assert str(NOW.date()) in premium['chart']['layout']['meta']['as_of']


def test_real_builder_generation_routes():
    from cdash.pipeline.tick import publish
    from cdash.store import market
    from tests_v2.test_artifacts import NOW as CUTOFF
    from tests_v2.test_artifacts import seed

    paths = data_paths()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        publish(paths, conn, CUTOFF, 'test', {}, history=True)
    with client_for(create_app()) as client:
        for route in [*ROUTES, '/m/hl:BTC', '/m/hl:xyz:NVDA']:
            response = client.get(route)
            assert response.status_code == 200, route
        assert 'pinned at baseline' in client.get('/tradfi').text
        assert 'No usable inputs at or before as_of.' in client.get('/lab').text
        assert 'Completed cash close' in client.get('/m/hl:xyz:NVDA').text


def test_tables_are_bounded_and_counts_are_supplied():
    data = pd.DataFrame({'instrument_id': [f'hl:COIN{i}' for i in range(250)]})
    result = panel(Snapshot(), 'latest_snapshots', 'Universe', data=data)
    assert len(result['rows']) == 200
    assert result['total'] == 250
    result = panel(Snapshot(), 'history', 'History', data=data, limit=200)
    assert len(result['rows']) == 200
    assert result['shown'] == 200 and result['total'] == 250


def test_large_generation_page_budgets_and_limits():
    from cdash.serving.artifacts import build
    from cdash.store import market
    from tests_v2.test_artifacts import NOW as cutoff

    paths = data_paths()
    with market.write_session(paths, 'size') as conn:
        market.run_migrations(conn)
        instruments = pd.DataFrame([dict(instrument_id=f'hl:COIN{i}', venue='hl', base=f'COIN{i}',
                                         asset_class='crypto') for i in range(700)])
        market.upsert(conn, 'instruments', instruments, ['instrument_id'])
        observations = instruments[['instrument_id']].assign(ts=cutoff, source='hyperliquid', oi_usd=2e6,
                                                            funding_rate=.00001, funding_interval_h=1)
        market.upsert(conn, 'market_snapshots', observations, ['instrument_id', 'ts'])
        artifacts, _ = build(conn, paths, cutoff, 'size', {})
    daily = pd.DataFrame([dict(symbol=f'COIN{i}', day=cutoff-pd.Timedelta(days=d),
                               long_usd=123., short_usd=234., source='synthetic Coinalyze', as_of=cutoff)
                          for i in range(700) for d in range(100)])
    artifacts['liquidations_daily'] = Artifact('history', daily)
    artifacts['liquidations_hourly'] = Artifact('intraday', pd.DataFrame([
        dict(ts=cutoff-pd.Timedelta(hours=h), long_usd=123., short_usd=234.,
             source='synthetic Coinalyze', as_of=cutoff) for h in range(1, 25)]))
    write(paths, **artifacts)
    with client_for(create_app()) as client:
        home = client.get('/')
        liquidations = client.get('/liquidations')
        assert home.status_code == liquidations.status_code == 200
        assert len(home.content) < 400_000
        assert len(liquidations.content) < 1_000_000
        assert 'All crypto markets' in home.text
        assert 'Showing 200 of 700' in client.get('/crypto').text
        assert home.text.count('class="pchart"') == 1


def test_provider_prefixes_and_jobs():
    from cdash.web.app import health_context
    from cdash.web.health import provider
    assert provider('hl:cash:SPX') == 'Hyperliquid'
    assert provider('coinalyze:funding:CASHCAT') == 'Coinalyze'
    assert provider('hl:leaderboard') == 'Leaderboard'
    assert provider('hud:closes') == 'HUD closes'
    assert provider('unknown:cash') == 'Other'
    health = {'per_source_status': {'backfill-hl:BTC': {'status': 'failed'}}, 'run_times': [
        {'job': 'backfill-hl', 'status': 'failed', 'started_at': '2026-12-06T00:00:00Z'},
        {'job': 'backfill-hl', 'status': 'ok', 'started_at': '2026-12-07T00:00:00Z'}]}
    write(data_paths(), health=Artifact('intraday', health))
    context = health_context(open_current(data_paths()), NOW)
    assert len(context['jobs']) == 1
    assert context['jobs'][0]['status'] == 'ok'
    assert not any(context['source_groups'].values())
    with client_for(create_app(data_paths())) as client:
        assert '<summary>Jobs</summary>' in client.get('/health').text


def test_stale_listings_and_aggregate_funding_heat():
    populated()
    latest = open_current(data_paths()).table('latest_snapshots')
    latest['stale'] = True
    latest['stale_since'] = NOW-pd.Timedelta(minutes=30)
    latest['listing_hidden'] = False
    aggregate = latest.iloc[[0]].copy()
    aggregate['instrument_id'] = 'coinalyze:BTC'
    aggregate['oi_usd'] = 1e12
    aggregate['stale'] = False
    latest = pd.concat([latest, aggregate], ignore_index=True)
    write(data_paths(), latest_snapshots=Artifact('intraday', latest))
    with client_for(create_app(data_paths())) as client:
        for route in ['/crypto', '/tradfi', '/m/hl:BTC']:
            body = client.get(route).text
            assert 'stale since ' in body
            assert 'class="stale-observation"' in body
        home = client.get('/').text
        assert '/m/coinalyze:BTC' not in home
        assert '/m/hl:BTC' not in home
        crypto = client.get('/crypto').text
        assert 'All-exchange OI (Coinalyze)' in crypto
        assert '/m/coinalyze:BTC' not in crypto
