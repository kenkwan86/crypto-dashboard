"""Serving contract, causal selection and reuse, using synthetic storage only."""
import json
from pathlib import Path

import pandas as pd
import pytest

from cdash.paths import data_paths
from cdash.pipeline.tick import publish
from cdash.serving.artifacts import HISTORY, build, cash_session
from cdash.serving.reader import open_current
from cdash.store import market

NOW = pd.Timestamp('2026-12-07T16:00Z')


def seed(conn):
    market.upsert(conn, 'instruments', pd.DataFrame([
        dict(instrument_id='hl:xyz:NVDA', asset_class='equity', base='NVDA', underlying='NVDA',
             session_calendar='NYSE', venue='hl', dex='xyz', first_seen_at=NOW-pd.Timedelta(days=10)),
        dict(instrument_id='hl:BTC', asset_class='crypto', base='BTC', venue='hl', dex='main', first_seen_at=NOW-pd.Timedelta(days=10)),
    ]), ['instrument_id'])
    rows = []
    for instrument in ['hl:xyz:NVDA', 'hl:BTC']:
        for hours, oi in [(168, 2e6), (24, 3e6), (1, 4e6), (0, 5e6), (-1, 99e6)]:
            rows.append(dict(instrument_id=instrument, ts=NOW-pd.Timedelta(hours=hours),
                             oi_usd=oi, mark_px=120, oracle_px=119, funding_rate=.00000625,
                             funding_interval_h=1, source='hyperliquid'))
    market.upsert(conn, 'market_snapshots', pd.DataFrame(rows), ['instrument_id', 'ts'])
    market.upsert(conn, 'cash_reference', pd.DataFrame([
        dict(underlying='NVDA', date='2026-12-04', close=100, source='HUD'),
        dict(underlying='NVDA', date='2026-12-07', close=999, source='HUD'),
    ]), ['underlying', 'date'])
    for n, status in enumerate(['ok', 'failed', 'failed']):
        ts = NOW-pd.Timedelta(hours=3-n)
        market.upsert(conn, 'runs', pd.DataFrame([dict(run_id=str(n), started_at=ts,
            stages=json.dumps({'hl:main': dict(status=status, rows=2)}))]), ['run_id'])


def test_all_artifacts_and_point_in_time():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        artifacts, notes = build(conn, paths, NOW, 'new', {}, history=True)
    assert set(HISTORY) <= artifacts.keys()
    for name, artifact in artifacts.items():
        if isinstance(artifact.content, pd.DataFrame):
            frame = artifact.content
            assert {'as_of', 'source'} <= set(frame), name
            for col in ('ts', 'as_of', 'observed_at', 'hour'):
                if col in frame and not frame.empty:
                    assert (pd.to_datetime(frame[col].dropna(), utc=True) <= NOW).all(), name
            if frame.empty:
                assert name in notes
    latest = artifacts['latest_snapshots'].content.set_index('instrument_id')
    assert latest.loc['hl:xyz:NVDA', 'funding_baseline']
    assert not latest.loc['hl:BTC', 'funding_baseline']
    assert latest.oi_change_1h.tolist() == [.25, .25]
    assert latest.oi_change_24h.iloc[0] == pytest.approx(2/3)
    assert latest.oi_change_7d.iloc[0] == 1.5
    cash = artifacts['offhours_board'].content.iloc[0]
    assert cash.cash_close == 100 and cash.move_since_cash_close == pytest.approx(.2)
    health = artifacts['health'].content
    assert health['per_source_status']['hl:main']['last_good_at'] == (NOW-pd.Timedelta(hours=3)).isoformat()
    assert health['per_source_status']['hl:main']['failing_streak'] == 2


def test_empty_and_history_links():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        first = publish(paths, conn, NOW, 'collect', {}, history=True)
        second = publish(paths, conn, NOW+pd.Timedelta(minutes=5), 'tick', {})
    snap = open_current(paths)
    for name in HISTORY:
        assert snap.table(name).empty
        assert name in snap.manifest['notes']
        assert (paths.generations/first/f'{name}.parquet').stat().st_ino == (paths.generations/second/f'{name}.parquet').stat().st_ino
    assert snap.json('health')['generation_id'] == second


@pytest.mark.parametrize('time,opened', [
    ('2026-12-05T16:00Z', False), ('2026-12-25T16:00Z', False),
    ('2026-12-07T14:29Z', False), ('2026-12-07T14:30Z', True),
    ('2026-12-07T20:59Z', True), ('2026-12-07T21:00Z', False),
    ('2027-07-05T15:00Z', False), ('2026-12-24T18:00Z', False),
    ('2026-07-06T13:30Z', True),
])
def test_cash_session(time, opened):
    is_open, closed, source = cash_session(pd.Timestamp(time))
    assert is_open is opened
    assert closed <= pd.Timestamp(time)
    assert source


def test_generation_cache_no_reads_and_mutation_isolation(monkeypatch):
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        publish(paths, conn, NOW, 'test', {})
    first = open_current(paths)
    original = first.table('latest_snapshots')
    original.loc[:, 'oi_usd'] = -1
    def no_read(*args, **kwargs):
        raise AssertionError('Cached generation must not reread files')
    monkeypatch.setattr(Path, 'read_bytes', no_read)
    second = open_current(paths)
    assert second.table('latest_snapshots').oi_usd.gt(0).all()
    assert second.generation_id == first.generation_id


def test_source_changes_and_missing_cash():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        conn.execute("UPDATE market_snapshots SET source='other' WHERE ts < ?", [NOW])
        conn.execute('DELETE FROM cash_reference')
        artifacts, _ = build(conn, paths, NOW, 'test', {})
    assert artifacts['latest_snapshots'].content.oi_change_1h.isna().all()
    assert artifacts['offhours_board'].content.note.tolist() == ['no cash reference']


def test_health_event_overrides_good_stage_and_recovers():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        market.upsert(conn, 'quality_events', pd.DataFrame([
            dict(run_id='0', source='hl:main:partial', ts=NOW-pd.Timedelta(hours=3), severity='error'),
            dict(run_id='future', source='future', ts=NOW+pd.Timedelta(hours=1), severity='error'),
        ]), ['run_id', 'source', 'ts'])
        artifacts, _ = build(conn, paths, NOW, 'new', {})
        state = artifacts['health'].content['per_source_status']['hl:main']
        assert state['last_good_at'] is None and state['failing_streak'] == 3
        recovered, _ = build(conn, paths, NOW, 'recovered', {'hl:main': {'status': 'ok', 'rows': 1}})
    sources = recovered['health'].content['per_source_status']
    assert sources['hl:main']['last_good_at'] == NOW.isoformat()
    assert sources['hl:main']['failing_streak'] == 0
    assert 'future' not in sources


def test_real_built_generation_pages_and_health():
    from cdash.web.app import NAV_GROUPS, create_app
    from tests_v2.test_web import client_for

    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        publish(paths, conn, NOW, 'test', {}, history=True)
    with client_for(create_app()) as client:
        for route in [p for _, pages in NAV_GROUPS for _, p in pages] + ['/m/hl:BTC']:
            assert client.get(route).status_code == 200
        health = client.get('/health').text
        assert '13:00 UTC' in health
        assert 'Hyperliquid · failed' in health


def test_funding_history_and_liquidation_overlap():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        market.upsert(conn, 'funding', pd.DataFrame([
            dict(instrument_id='hl:BTC', ts=NOW-pd.Timedelta(hours=h), rate=.008,
                 interval_h=8, source='hyperliquid', kind='settled') for h in [-1, 0, 1, 24*31]
        ]), ['instrument_id', 'ts'])
        market.upsert(conn, 'instruments', pd.DataFrame([
            dict(instrument_id='coinalyze:BTC', base='BTC', legacy_symbol='BTC', venue='coinalyze')
        ]), ['instrument_id'])
        day = NOW.floor('D')-pd.Timedelta(days=1)
        rows = [dict(instrument_id='coinalyze:BTC', ts=day+pd.Timedelta(hours=h),
                     interval='1h', long_usd=1, short_usd=2, source='coinalyze') for h in range(24)]
        rows.append(dict(instrument_id='coinalyze:BTC', ts=day, interval='1d',
                         long_usd=999, short_usd=999, source='coinalyze'))
        market.upsert(conn, 'liquidations', pd.DataFrame(rows), ['instrument_id', 'ts', 'interval'])
        artifacts, _ = build(conn, paths, NOW, 'test', {}, history=True)
    funding = artifacts['funding_history_hourly'].content
    assert len(funding) == 2
    assert funding.funding_per_hour.eq(.001).all()
    liq = artifacts['liquidations_daily'].content
    assert liq.long_usd.tolist() == [24]
    assert liq.short_usd.tolist() == [48]


def test_reader_lru_keeps_three_generations():
    from cdash.serving import reader
    from tests_v2.test_serving import write

    paths = data_paths()
    ids = [write(paths, n) for n in range(4)]
    for generation in ids:
        reader._open(paths.generations / generation, False)
    keys = list(reader._CACHE)
    assert len(keys) == 3
    assert [key[1] for key in keys] == ids[-3:]


def test_fallback_calendar_outside_supported_years(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, 'pandas_market_calendars', None)
    opened, closed, note = cash_session(pd.Timestamp('2028-01-03T15:00Z'))
    assert opened is None and closed is None
    assert 'unavailable' in note


@pytest.mark.parametrize('stages', [{'errors': []}, [], None, 4, 'legacy',
                                    {'source': {}, 'bad': False},
                                    {'source': {'status': [], 'rows': []}}])
def test_import_run_health_accepts_any_json_shape(stages):
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        market.upsert(conn, 'runs', pd.DataFrame([dict(
            run_id='import-v1', job='import-v1', started_at=NOW,
            stages=json.dumps(stages), rows=json.dumps(['legacy']))]), ['run_id'])
        publish(paths, conn, NOW, 'collect', {}, history=True)
    states = open_current(paths).json('health')['per_source_status']
    assert 'errors' not in states and 'bad' not in states
    if 'source' in states:
        assert states['source']['status'] == 'unknown'
        assert states['source']['last_good_at'] is None


def test_rolling_liquidations_complete_hours_and_partial_coverage():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        market.upsert(conn, 'instruments', pd.DataFrame([
            dict(instrument_id=f'coinalyze:{coin}', base=coin) for coin in ['BTC', 'ETH']
        ]), ['instrument_id'])
        rows = [dict(instrument_id='coinalyze:BTC', ts=NOW-pd.Timedelta(hours=h),
                     interval='1h', long_usd=1, short_usd=2, source='coinalyze')
                for h in range(-1, 26)]
        rows += [dict(instrument_id='coinalyze:BTC', ts=NOW-pd.Timedelta(hours=24),
                      interval='1d', long_usd=999, short_usd=999, source='coinalyze'),
                 dict(instrument_id='coinalyze:ETH', ts=NOW-pd.Timedelta(hours=2),
                      interval='1h', long_usd=4, short_usd=None, source='coinalyze')]
        market.upsert(conn, 'liquidations', pd.DataFrame(rows), ['instrument_id', 'ts', 'interval'])
        publish(paths, conn, NOW+pd.Timedelta(minutes=15), 'tick', {})
    snap = open_current(paths)
    data = snap.table('liquidations_24h').set_index('symbol')
    assert data.loc['BTC', ['long_usd', 'short_usd', 'total_usd']].tolist() == [24, 48, 72]
    assert data.loc['BTC', 'coverage'] == 'complete'
    assert data.loc['BTC', 'window_end'] == NOW
    assert data.loc['ETH', 'observed_hours'] == 1
    assert data.loc['ETH', 'coverage'].startswith('partial')
    assert pd.isna(data.loc['ETH', 'total_usd'])
    from cdash.web.pages import build_page
    for route in ['/', '/crypto']:
        sections, _ = build_page(snap, route, paths, now=NOW)
        table = next(s for s in sections if 'rolling 24h' in s['title'].lower())
        assert len(table['rows']) == 2
        assert 'coinalyze' in table['provenance']


def test_flush_after_effects_publishes_unchanged_falsifier(monkeypatch):
    from cdash.analytics import flush
    from cdash.web.pages import build_page

    panel = pd.DataFrame(dict(symbol=['BTC']*3,
        ts=[NOW-pd.Timedelta(hours=h) for h in (50, 49, 48)],
        long_z=[4., 0., 4.], short_z=[0., 4., 0.],
        long_flush=[True, False, True], short_flush=[False, True, False],
        long_usd=[1.]*3, short_usd=[2.]*3, long_ratio=[.1]*3, short_ratio=[.2]*3,
        oi_usd=[10.]*3, oi_src=['binance']*3))
    # Third endpoint is missing; exact joins must exclude it, not shift rows.
    closes = pd.DataFrame(dict(symbol=['BTC']*5,
        ts=[NOW-pd.Timedelta(hours=h) for h in (50, 49, 48, 26, 25)],
        close=[100., 100., 100., 110., 90.]))
    monkeypatch.setattr(flush, 'flush_panel', lambda: panel)
    monkeypatch.setattr(flush, 'load_hourly_closes', lambda since: closes)
    expected = flush.falsifier(panel)
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        publish(paths, conn, NOW, 'collect', {}, history=True)
    snap = open_current(paths)
    data = snap.table('flush_after_effects').set_index('sample')
    for sample in ('base', 'long', 'short'):
        for field, value in expected[sample].items():
            assert data.loc[sample, field] == value
    assert data.loc['base', 'n'] == 2
    sections, _ = build_page(snap, '/liquidations', paths, now=NOW)
    table = next(s for s in sections if s['title'].startswith('Flush after-effects'))
    assert len(table['rows']) == 3
    assert 'Binance' in table['provenance']


def test_current_freshness_boundaries_retired_and_separate_venues():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'freshness') as conn:
        market.run_migrations(conn)
        rows, instruments = [], []
        for name, venue, source, minutes, retired in [
            ('hl:fresh', 'hl', 'hyperliquid:metaAndAssetCtxs', 15, False),
            ('hl:stale', 'hl', 'hyperliquid:metaAndAssetCtxs', 16, False),
            ('hl:retired', 'hl', 'hyperliquid:metaAndAssetCtxs', 0, True),
            ('binance:fresh', 'binance', 'binance', 120, False),
            ('bybit:fresh', 'bybit', 'bybit', 0, False),
            ('binance:old', 'binance', 'v1:open_interest', 121, False),
            ('coinalyze:BTC', 'coinalyze', 'coinalyze', 0, False),
        ]:
            instruments.append(dict(instrument_id=name, venue=venue, asset_class='crypto', base='BTC',
                                    delisted_at=NOW if retired else None))
            for ts, oi in [(NOW-pd.Timedelta(minutes=minutes), 2e6), (NOW-pd.Timedelta(days=1), 1e6)]:
                rows.append(dict(instrument_id=name, ts=ts, source=source, oi_usd=oi,
                                 funding_rate=.001, funding_interval_h=1))
        market.upsert(conn, 'instruments', pd.DataFrame(instruments), ['instrument_id'])
        market.upsert(conn, 'market_snapshots', pd.DataFrame(rows), ['instrument_id', 'ts'])
        artifacts, notes = build(conn, paths, NOW, 'test', {})
    latest = artifacts['latest_snapshots'].content
    assert set(latest.loc[~latest.stale].instrument_id) == {'hl:fresh', 'binance:fresh', 'bybit:fresh', 'coinalyze:BTC'}
    assert set(latest.loc[latest.stale].instrument_id) == {'hl:stale', 'hl:retired', 'binance:old'}
    assert latest.set_index('instrument_id').loc['hl:retired', 'listing_hidden']
    leverage = artifacts['leverage_map'].content.iloc[0]
    assert leverage.hl_oi_usd == 2e6
    assert leverage.reference_oi_usd == 4e6
    assert leverage.hl_oi_change_24h == 1
    assert leverage.reference_oi_change_24h == 1
    assert 'oi_usd' not in leverage.index
    assert set(artifacts['movers'].content.instrument_id) <= set(latest.instrument_id)
    for name in ['leverage_map', 'movers']:
        assert 'Stale or retired: 3' in notes[name + '.freshness']
        assert str(NOW-pd.Timedelta(minutes=121)) in notes[name + '.freshness']


def test_backfill_stages_do_not_replace_live_health():
    from cdash.web.health import summaries

    paths = data_paths()
    with market.write_session(paths, 'health') as conn:
        market.run_migrations(conn)
        seed(conn)
        market.upsert(conn, 'runs', pd.DataFrame([dict(run_id='backfill', job='backfill-hl-funding-batch',
            started_at=NOW, stages=json.dumps({'hl:BTC': {'status': 'failed'}}))]), ['run_id'])
        artifacts, _ = build(conn, paths, NOW, 'health', {})
    states = artifacts['health'].content['per_source_status']
    assert 'backfill-hl-funding-batch:hl:BTC' in states
    assert 'hl:BTC' not in states
    chips, groups = summaries(list(states.values()), NOW)
    assert chips[0]['last_good_at'] == NOW-pd.Timedelta(hours=3)
    assert not any('backfill' in s['source'] for group in groups.values() for s in group)


def test_reference_funding_latest_native_interval():
    paths = data_paths()
    with market.write_session(paths, 'funding-display') as conn:
        market.run_migrations(conn)
        for venue in ['binance', 'bybit', 'coinalyze']:
            iid = venue + ':BTC'
            market.upsert(conn, 'instruments', pd.DataFrame([dict(instrument_id=iid, venue=venue, base='BTC', asset_class='crypto')]), ['instrument_id'])
            market.upsert(conn, 'market_snapshots', pd.DataFrame([dict(instrument_id=iid, ts=NOW, source=venue, oi_usd=1e6)]), ['instrument_id', 'ts'])
            market.upsert(conn, 'funding', pd.DataFrame([
                dict(instrument_id=iid, ts=NOW-pd.Timedelta(hours=h), rate=rate, interval_h=4 if venue == 'bybit' else 8,
                     kind=('live' if kind == 'settled' else 'settled') if venue == 'bybit' else kind, source=venue)
                for h, rate, kind in [(2, .008, 'live'), (1, .016, 'settled'), (-1, .08, 'live')]]), ['instrument_id', 'ts'])
        artifacts, _ = build(conn, paths, NOW, 'test', {})
    rows = artifacts['latest_snapshots'].content.set_index('instrument_id')
    for venue in ['binance', 'bybit']:
        row = rows.loc[venue + ':BTC']
        expected = .004 if venue == 'bybit' else .002
        assert row.funding_per_hour == expected
        assert row.funding_annualised == expected * 8760
        assert row.funding_observed_at == NOW-pd.Timedelta(hours=1)
        assert row.funding_source == venue
    assert pd.isna(rows.loc['coinalyze:BTC', 'funding_per_hour'])


def test_listing_retirement_boundary_preserves_detail():
    paths = data_paths()
    with market.write_session(paths, 'retirement') as conn:
        market.run_migrations(conn)
        for name, age in [('boundary', pd.Timedelta(days=7)), ('old', pd.Timedelta(days=7, seconds=1))]:
            iid = 'hl:' + name
            market.upsert(conn, 'instruments', pd.DataFrame([dict(instrument_id=iid, venue='hl', base=name, asset_class='crypto')]), ['instrument_id'])
            market.upsert(conn, 'market_snapshots', pd.DataFrame([dict(instrument_id=iid, ts=NOW-age,
                source='hyperliquid:metaAndAssetCtxs', oi_usd=1e6)]), ['instrument_id', 'ts'])
        artifacts, notes = build(conn, paths, NOW, 'test', {})
    rows = artifacts['latest_snapshots'].content.set_index('instrument_id')
    assert not rows.loc['hl:boundary', 'listing_hidden']
    assert rows.loc['hl:old', 'listing_hidden']
    assert rows.stale.all()
    assert '1 delisted or inactive over 7 days' in notes['latest_snapshots.freshness']
    assert artifacts['leverage_map'].content.empty
    assert artifacts['movers'].content.empty


def test_hyperliquid_source_rename_keeps_oi_changes():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        conn.execute("UPDATE market_snapshots SET source='v1:hl_snapshots' WHERE ts < ? AND instrument_id LIKE 'hl:%'", [NOW])
        conn.execute("UPDATE market_snapshots SET source='hyperliquid:metaAndAssetCtxs' WHERE ts = ? AND instrument_id LIKE 'hl:%'", [NOW])
        artifacts, _ = build(conn, paths, NOW, 'test', {})
    latest = artifacts['latest_snapshots'].content
    hl = latest[latest.instrument_id.str.startswith('hl:')]
    assert len(hl) and hl.oi_change_1h.notna().any()
