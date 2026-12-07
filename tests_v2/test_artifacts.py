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
        assert (NOW-pd.Timedelta(hours=3)).isoformat() in health
        assert 'Last good: 2026-12-07T13:00:00+00:00' in health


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
