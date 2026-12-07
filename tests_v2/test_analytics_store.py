"""Compatibility views, transaction lifetime, UTC cutoffs and CLI integration."""
from contextlib import contextmanager
from unittest.mock import patch

import duckdb
import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from cdash.analytics import data_access as da
from cdash.analytics.run import run
from cdash.analytics.universe import current_universe, membership
from cdash.cli import app
from cdash.paths import data_paths
from cdash.store import market
from tests_v2.analytics_support import AnalyticsStore


@pytest.fixture
def store():
    result = AnalyticsStore()
    result.setUp()
    return result


def test_views_have_exact_v1_types_and_are_read_only(store):
    with da.read_session(store.paths) as conn:
        for table, schema in da.SCHEMAS.items():
            expected = [tuple(field.split()) for field in schema.split(', ')]
            expected.append(('ingested_at', 'TIMESTAMPTZ'))
            expected = [(name, 'TIMESTAMP WITH TIME ZONE' if kind == 'TIMESTAMPTZ' else kind)
                        for name, kind in expected]
            actual = conn.execute(f'DESCRIBE v1_{table}').fetchall()
            assert [(row[0], row[1]) for row in actual] == expected
            assert not da.table_exists(table)
        with pytest.raises(duckdb.Error):
            conn.execute("INSERT INTO funding(instrument_id, ts) VALUES ('hl:BTC', now())")
    with pytest.raises(ValueError):
        da.deduped_sql('not_a_table')


def test_hl_hourly_oi_and_funding_source_hip3_exclusion_and_legacy_names(store):
    now = pd.Timestamp('2026-01-01T12:00Z')
    with market.write_session(store.paths, 'test') as conn:
        for key, venue, dex, base, legacy in [
            ('hl:kPEPE', 'hl', 'main', 'PEPE', 'kPEPE'),
            ('hl:xyz:NVDA', 'hl', 'xyz', 'NVDA', None),
            ('coinalyze:BTC', 'coinalyze', None, 'BTC', None),
        ]:
            conn.execute('INSERT INTO instruments(instrument_id, venue, dex, base, legacy_symbol) VALUES (?, ?, ?, ?, ?)',
                         [key, venue, dex, base, legacy])
            for minute in (0, 5):
                ts = now + pd.Timedelta(minutes=minute)
                conn.execute('INSERT INTO market_snapshots(instrument_id, ts, oi_usd, funding_rate) VALUES (?, ?, 123, 999)', [key, ts])
                conn.execute('INSERT INTO funding(instrument_id, ts, rate, interval_h) VALUES (?, ?, .001, 1)', [key, ts])
        conn.execute("INSERT INTO universe_membership(as_of, instrument_id) VALUES (?, 'hl:kPEPE')", [now])
    oi = da.load_table('open_interest')
    assert set(oi.symbol) == {'kPEPE', 'BTC'}
    assert len(oi[oi.exchange == 'hyperliquid']) == 1
    assert len(oi[oi.exchange == 'coinalyze_agg']) == 2
    funding = da.load_table('funding')
    assert len(funding[funding.exchange == 'hyperliquid']) == 2
    assert (funding.rate == .001).all()
    assert set(funding._source_file) == {'cdash'}
    assert funding._legacy.all()
    assert (funding._duplicate_count == 0).all()


def test_one_read_only_connection_utc_as_of_and_cache_isolation(store):
    store.write('funding', 'import/a.parquet', [dict(symbol='BTC', exchange='binance',
                ts='2026-01-01T00:00Z', rate=.01, interval_h=8,
                ingested_at=pd.Timestamp('2026-01-01T01:00Z')),
                dict(symbol='BTC', exchange='binance', ts='2026-01-02T00:00Z', rate=99., interval_h=8)])
    original = market.connect
    calls = []

    @contextmanager
    def counted(paths, write=False):
        calls.append(write)
        with original(paths, write=write) as conn:
            yield conn

    with patch.object(market, 'connect', counted), da.read_session(store.paths, now='2026-01-01T08:00+08:00') as conn:
        assert conn.execute("SELECT current_setting('TimeZone')").fetchone()[0] == 'UTC'
        first = da.load_table('funding')
        assert len(first) == 1
        assert first.iloc[0]._source_file == 'import/a.parquet'
        assert not first.iloc[0]._legacy
        first.loc[:, 'rate'] = 100.
        with da.read_session() as nested:
            assert nested is conn
            assert da.load_table('funding').iloc[0].rate == .01
        assert calls == [False]
    assert len(da.load_table('funding')) == 2
    with pytest.raises(RuntimeError), da.read_session(store.paths, now='2026-01-01'):
        raise RuntimeError('fixture')
    assert len(da.load_table('funding')) == 2


def test_membership_is_recorded_without_backdating(store):
    now = pd.Timestamp('2026-01-02T12:00Z')
    frame = pd.DataFrame({'base': ['BTC'], 'binance_symbol': ['BTC/USDT'],
                           'bybit_symbol': [None], 'hyperliquid_symbol': [None]})
    store.write_universe(frame, now)
    store.write_universe(frame, now)  # keyed writes are idempotent
    index = pd.DatetimeIndex([now-pd.Timedelta(days=1), now+pd.Timedelta(days=1)])
    mask, recorded = membership(index, ['BTC', 'ETH'])
    assert not recorded.iloc[0]
    assert recorded.iloc[1]
    assert mask.iloc[0]['ETH']
    assert not mask.iloc[1]['ETH']
    assert current_universe(now-pd.Timedelta(seconds=1)).empty
    assert current_universe(now)['base'].tolist() == ['BTC']


def test_empty_analytics_cli_and_invalid_date(store):
    result = CliRunner().invoke(app, ['analytics', 'run', '--as-of', '2026-01-01T00:00Z'])
    assert result.exit_code == 0, result.output
    assert 'cross_sectional_table: 0 rows' in result.output
    assert 'as of 2026-01-01T00:00:00+00:00' in result.output
    assert CliRunner().invoke(app, ['analytics', 'run', '--as-of', 'invalid']).exit_code == 2


def test_all_analytics_outputs_on_synthetic_history(store):
    store.write_universe(pd.DataFrame({'base': ['BTC'], 'binance_symbol': ['BTC'],
                                       'bybit_symbol': ['BTC'], 'hyperliquid_symbol': ['BTC']}))
    days = pd.date_range('2024-01-01', periods=600, tz='UTC')
    hours = pd.date_range(days[-1], periods=1000, freq='h')
    times = days.union(hours)
    store.write('ohlcv', 'synthetic', [dict(symbol='BTC', exchange='binance',
        ts=ts.floor('D')+pd.Timedelta(hours=23) if ts in days[:-1] else ts,
        open=100., high=110., low=90., close=100.+np.sin(n/10), volume=10.)
        for n, ts in enumerate(times)])
    store.write('funding', 'synthetic', [dict(symbol='BTC', exchange=venue, ts=ts,
        interval_h=8 if venue != 'hyperliquid' else 1, rate=.001+np.sin(n/13)*.0001)
        for n, ts in enumerate(times) for venue in ('binance', 'bybit', 'hyperliquid')])
    store.write('open_interest', 'synthetic', [dict(symbol='BTC', exchange='binance',
        ts=ts, oi_usd=1000.+n+np.sin(n/5)*10) for n, ts in enumerate(times)])
    store.write('liquidations', 'synthetic', [dict(symbol='BTC', ts=ts, interval='1h',
        long_usd=1.+n%3, short_usd=2.+n%4) for n, ts in enumerate(hours)])
    store.write('options_dvol', 'synthetic', [dict(currency='BTC', ts=ts,
        open=50., high=51., low=49., close=50.+np.sin(n/20)) for n, ts in enumerate(times)])
    now = hours[-1]+pd.Timedelta(hours=1)
    expiry = (now+pd.Timedelta(days=30)).strftime('%d%b%y').upper()
    store.write('options_chain', 'synthetic', [dict(instrument=f'BTC-{expiry}-{strike}-{side}',
        ts=hours[-1], currency='BTC', expiry=expiry, strike=strike, option_type=side,
        mark_iv=50., open_interest=1., underlying_price=100., volume=0., ingested_at=hours[-1])
        for strike in (70., 100., 130.) for side in ('C', 'P')])
    outputs = run(data_paths(), now)
    for name in ('cross_sectional_table', 'compute_regime', 'flush_panel', 'funding_basis',
                 'chain_metrics', 'term_structure', 'vol_spread', 'crowding_labels',
                 'regime_returns', 'daily_liquidations', 'snapshot_facts'):
        assert len(outputs[name]) > 0, name
    assert outputs['snapshot']['gaps'] == {}
    assert outputs['snapshot_facts']['generated_utc'] == now.isoformat()
    with da.read_session(store.paths, now=days[100]):
        assert da.load_daily_closes().ts.max() <= days[100]


@pytest.mark.parametrize('table,target,family', [
    ('funding', 'funding', 'funding'),
    ('open_interest', 'market_snapshots', 'open_interest'),
])
def test_hl_compatibility_scope_tracks_import_ownership_and_any_membership(store, table, target, family):
    now = pd.Timestamp('2026-01-01T12:00Z')
    cases = [
        ('legacy', f'v1:{family}/2026.parquet', [], False, True),
        ('phase0', 'v1:hl_snapshots/2026.parquet', [], True, False),
        ('merged', 'v1:hl_snapshots/2026.parquet', [f'v1:{family}/2026.parquet'], False, True),
        ('native_member', None, [], True, True),
        ('native_other', None, [], False, False),
        ('native_old_provenance', None, [f'v1:{family}/2026.parquet'], False, False),
    ]
    with market.write_session(store.paths, 'test') as conn:
        for base, source, merged, member, _ in cases:
            key = 'hl:' + base
            conn.execute("INSERT INTO instruments(instrument_id, venue, dex, base) VALUES (?, 'hl', 'main', ?)", [key, base])
            fields = 'rate, interval_h' if table == 'funding' else 'oi_usd, funding_interval_h'
            conn.execute(f'INSERT INTO {target}(instrument_id, ts, import_source, merged_sources, {fields}) VALUES (?, ?, ?, ?, 100, 1)',
                         [key, now, source, merged])
            if member:
                # Membership need not precede the observation for this compatibility view.
                conn.execute('INSERT INTO universe_membership(as_of, instrument_id) VALUES (?, ?)',
                             [now + pd.Timedelta(days=10), key])
    assert set(da.load_table(table).symbol) == {base for base, _, _, _, visible in cases if visible}
