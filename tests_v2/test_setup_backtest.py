"""Offline synthetic research experiments, never a live data root."""
import hashlib
import json

import duckdb
import numpy as np
import pandas as pd
import pytest
from typer.testing import CliRunner

from cdash.cli import app
from cdash.paths import data_paths
from cdash.setups import triggers
from cdash.setups.backtest import (
    assess,
    backtest,
    cluster_events,
    costs_hash,
    grade,
    random_baseline,
    run_setup,
    sign_flip_p,
    windows,
)
from cdash.setups.config import setups_hash
from cdash.setups.data import Data, utc
from cdash.store import app_db, market


@pytest.fixture
def conn():
    connection = duckdb.connect(':memory:')
    connection.execute("SET TimeZone='UTC'")
    market.run_migrations(connection)
    yield connection
    connection.close()


def instrument(conn, iid='binance:BTCUSDT', venue='binance', asset='crypto_major', dex='main'):
    conn.execute('''INSERT INTO instruments (instrument_id, venue, base, asset_class, dex,
        listed_at, session_calendar, underlying) VALUES (?, ?, 'BTC', ?, ?, '2020-01-01', 'NYSE', 'BTC')''',
                 [iid, venue, asset, dex])
    conn.execute("INSERT INTO universe_membership(as_of, instrument_id) VALUES ('2020-01-01', ?)", [iid])


def prices(conn, times, values, iid='binance:BTCUSDT', snapshots=False):
    frame = pd.DataFrame({'instrument_id': iid, 'ts': times, 'ingested_at': times})
    if snapshots:
        frame['mark_px'] = values
        frame['oracle_px'] = 100.0
        frame['at_oi_cap'] = True
        table, keys = 'market_snapshots', ['instrument_id', 'ts']
    else:
        frame['interval'], frame['close'] = '1h', values
        table, keys = 'candles', ['instrument_id', 'interval', 'ts']
    market.upsert(conn, table, frame, keys)


def test_transitive_clustering_and_market_equal_weights():
    t = utc('2026-01-01')
    frame = triggers.result([(t, 'a', 1, '{}'), (t + pd.Timedelta('23h'), 'a', 1, '{}'),
                             (t + pd.Timedelta('23h30min'), 'b', 1, '{}'),
                             (t + pd.Timedelta('47h'), 'b', 1, '{}'),
                             (t + pd.Timedelta('71h'), 'b', 1, '{}')])
    assert cluster_events(frame, pd.Timedelta('24h')).event.tolist() == [0, 0, 0, 0, 1]


def test_seed_and_permutation():
    a = random_baseline([10, 20, -30], [1, 2, 3])
    assert a.shape == (1000, 3)
    np.testing.assert_array_equal(a, random_baseline([10, 20, -30], [1, 2, 3]))
    assert sign_flip_p([1] * 10) == 1 / 1024
    assert sign_flip_p([-1] * 10) == 1
    assert sign_flip_p(np.ones(30)) < .05


@pytest.mark.parametrize('effect', [True, False])
def test_planted_effect_and_noise_from_duckdb(conn, effect):
    instrument(conn)
    iid = 'binance:BTCUSDT'
    times = pd.date_range('2026-01-01', periods=4000, freq='h', tz='UTC')
    rng = np.random.default_rng(31)
    # Independent, separated events; a planted next-day effect is absent in the null.
    returns = rng.normal(0, .0001, len(times))
    trigger_indices = np.arange(10, 3900, 96)
    if effect:
        for i in trigger_indices:
            returns[i + 2:i + 26] = .002
    prices(conn, times, 100 * np.exp(np.cumsum(returns)))
    frame = triggers.result([(times[i], iid, 1, json.dumps({'mode': 'historical'})) for i in trigger_indices])
    data = Data(conn, times[-1] + pd.Timedelta('2h'))
    events, records, _ = grade(data, frame, triggers.registration('S1'), '24h', times[0])
    outcome = assess(events, triggers.registration('S1'))
    assert outcome['status'] == ('passed' if effect else 'failed')
    assert len(events) == len(trigger_indices)
    assert all(r['entry_ts'] > r['trigger_ts'] for r in records)
    assert all(r['cost'] == 11.0 for r in records)
    assert all(r['outcome'] == pytest.approx(r['gross'] - 11) for r in records)


def test_future_observation_and_membership_cannot_trigger(conn):
    instrument(conn)
    iid = 'binance:BTCUSDT'
    times = pd.date_range('2026-01-01', periods=800, freq='h', tz='UTC')
    prices(conn, times, np.full(800, 100.0))
    frame = pd.DataFrame({'instrument_id': iid, 'ts': times, 'ingested_at': times,
                          'oi_usd': np.r_[np.full(775, 100.), np.full(25, 120.)]})
    market.upsert(conn, 'market_snapshots', frame, ['instrument_id', 'ts'])
    cutoff = times[770]
    before = triggers.triggers_S3(conn, times[0], times[-1], cutoff)
    assert before.empty
    after = triggers.triggers_S3(conn, times[0], times[-1], times[-1])
    assert not after.empty
    assert after.trigger_ts.min() >= times[775]
    # A later observation carrying an earlier ts still cannot enter the old test.
    conn.execute('UPDATE market_snapshots SET ingested_at = ? WHERE ts >= ?', [times[-1] + pd.Timedelta('1D'), times[775]])
    assert triggers.triggers_S3(conn, times[0], times[-1], times[-1]).empty
    conn.execute('UPDATE market_snapshots SET ingested_at = ts')
    conn.execute('DELETE FROM universe_membership')
    conn.execute('INSERT INTO universe_membership(as_of, instrument_id) VALUES (?, ?)', [times[-1] + pd.Timedelta('1D'), iid])
    assert triggers.triggers_S3(conn, times[0], times[-1], times[-1]).empty


def test_query_cutoffs_are_bound(conn):
    class Audit:
        def __init__(self):
            self.calls = []

        def execute(self, query, params=None):
            self.calls.append((query, params))
            return conn.execute(query, params) if params is not None else conn.execute(query)
    audit = Audit()
    data = Data(audit, utc('2026-01-01'))
    for table in ('candles', 'funding', 'market_snapshots', 'liquidations'):
        data.rows(table)
    queries = [(q, p) for q, p in audit.calls if 'ORDER BY ts' in q]
    assert len(queries) == 4
    assert all('ts <= ?' in q and p[0] == utc('2026-01-01') for q, p in queries)


def test_missing_wallets_and_empty_wallets(conn):
    for drop in (False, True):
        if drop:
            conn.execute('DROP TABLE wallet_scores')
        frame = triggers.triggers_S7(conn, '2026-12-07', '2027-01-01', '2027-01-01')
        assert frame.empty
        assert 'insufficient data: wallet tables not available' in frame.attrs['limitations']
        result = run_setup(conn, triggers.registration('S7'), '2027-01-01')
        assert result['status'] == 'incubating'
        assert result['events'] == 0


def test_missing_exit_is_not_filled_and_costs_apply(conn):
    instrument(conn)
    times = pd.date_range('2026-01-01', periods=60, freq='h', tz='UTC')
    prices(conn, times, np.arange(60) + 100.)
    data = Data(conn, times[-1] + pd.Timedelta('1h'))
    w = windows(data, 'S1', 'binance:BTCUSDT', {'mode': 'historical'}, '24h', times[0])
    assert w.iloc[0].cost == 11
    assert w.iloc[0].gross == pytest.approx(2400)
    conn.execute('DELETE FROM candles WHERE ts = ?', [times[24]])
    data = Data(conn, times[-1] + pd.Timedelta('1h'))
    w = windows(data, 'S1', 'binance:BTCUSDT', {'mode': 'historical'}, '24h', times[0])
    assert times[1] not in set(w.entry_ts)


def test_funding_realized_settlements_and_two_venue_costs(conn):
    instrument(conn)
    instrument(conn, 'hl:BTC', 'hl')
    times = pd.date_range('2026-01-01', periods=100, freq='h', tz='UTC')
    for iid, interval, rate in [('hl:BTC', 1, .001), ('binance:BTCUSDT', 8, .0008)]:
        frame = pd.DataFrame({'instrument_id': iid, 'ts': times[::interval], 'rate': rate,
                              'interval_h': interval, 'kind': 'settled'})
        market.upsert(conn, 'funding', frame, ['instrument_id', 'ts'])
    w = windows(Data(conn, times[-1]), 'S6', 'hl:BTC', {'other': 'binance:BTCUSDT'}, '72h', times[0])
    assert w.iloc[0].gross == pytest.approx((.072 - .0072) * 10000)
    assert w.iloc[0].cost == pytest.approx(9.6 + 11)
    conn.execute('DELETE FROM funding WHERE instrument_id = ? AND ts = ?', ['hl:BTC', times[20]])
    w = windows(Data(conn, times[-1]), 'S6', 'hl:BTC', {'other': 'binance:BTCUSDT'}, '72h', times[0])
    assert times[0] not in set(w.entry_ts)


def test_oi_cap_nonrelease_is_a_miss(conn):
    instrument(conn, 'hl:BTC', 'hl')
    times = pd.date_range('2026-12-07', periods=300, freq='5min', tz='UTC')
    prices(conn, times, np.linspace(102, 100, 300), 'hl:BTC', True)
    w = windows(Data(conn, times[-1]), 'S8', 'hl:BTC', {'mode': 'forward'}, '24h', times[0])
    assert len(w)
    assert w.gross.eq(0).all()
    assert (w.gross - w.cost).lt(0).all()


def test_all_results_recorded_with_hashes_and_read_only_market():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
    before = hashlib.sha256(paths.db_path.read_bytes()).hexdigest()
    results = backtest(paths, utc('2026-12-07'), emit=lambda text: None)
    assert {r['setup_id'] for r in results} == {f'S{i}' for i in range(1, 9)} | {'archive_crowding', 'archive_regime'}
    assert all(r['status'] == ('descriptive' if r['setup_id'].startswith('archive_') else 'incubating') for r in results)
    with app_db.connect(paths) as db:
        saved = db.execute('SELECT * FROM setup_results').fetchall()
    assert len(saved) == 10
    assert all(r['setups_hash'] == setups_hash() and r['costs_hash'] == costs_hash() for r in saved)
    assert all(json.loads(r['summary_json']) for r in saved)
    assert hashlib.sha256(paths.db_path.read_bytes()).hexdigest() == before
    result = CliRunner().invoke(app, ['setups', 'backtest', '--setup', 'S7'])
    assert result.exit_code == 0, result.output
    assert 'incubating' in result.output


def test_s8_end_to_end_planted_effect_passes(conn):
    instrument(conn, 'hl:BTC', 'hl')
    times = pd.date_range('2026-12-07', periods=288 * 100, freq='5min', tz='UTC')
    values = np.full(len(times), 100.)
    cap = np.zeros(len(times), dtype=bool)
    for i in range(0, 288 * 98, 576):
        values[i:i + 2] = 102.
        cap[i] = True
    prices(conn, times, values, 'hl:BTC', True)
    frame = pd.DataFrame({'instrument_id': 'hl:BTC', 'ts': times, 'at_oi_cap': cap})
    market.upsert(conn, 'market_snapshots', frame, ['instrument_id', 'ts'])
    result = run_setup(conn, triggers.registration('S8'), times[-1])
    assert result['status'] == 'passed'
    assert result['events'] >= 30
    assert result['summary']['specs']['primary']['hit_rate'] == 1


def test_s7_consensus_uses_prior_rank_and_first_seen(conn):
    conn.execute('ALTER TABLE wallet_scores ADD COLUMN scored_at TIMESTAMPTZ')
    instrument(conn, 'hl:BTC', 'hl')
    for address in ('a', 'b', 'c'):
        conn.execute('''INSERT INTO wallet_scores(date, address, segment, covered_from, covered_to,
            followed, control_cohort) VALUES ('2026-12-08', ?, 'crypto', '2026-11-08',
            '2026-12-08', true, false)''', [address])
        conn.execute('''INSERT INTO prints(address, print_id, instrument, first_seen_at,
            last_fill_ts, notional_usd, side, label) VALUES (?, 'p', 'hl:BTC',
            '2026-12-10 03:00:00+00', '2026-12-10 02:59:00+00', 40000, 'B', 'open')''', [address])
    conn.execute("UPDATE wallet_scores SET scored_at = date + INTERVAL '1 day'")
    before = triggers.triggers_S7(conn, '2026-12-07', '2026-12-11', '2026-12-10 02:00Z')
    assert before.empty
    after = triggers.triggers_S7(conn, '2026-12-07', '2026-12-11', '2026-12-11')
    assert len(after) == 1
    assert after.iloc[0].trigger_ts == utc('2026-12-10 03:00Z')
    conn.execute("UPDATE wallet_scores SET scored_at = '2026-12-11'")
    assert triggers.triggers_S7(conn, '2026-12-07', '2026-12-11', '2026-12-11').empty


def test_candle_publication_lag_and_removed_membership(conn):
    instrument(conn)
    instrument(conn, 'binance:ETHUSDT')
    times = pd.date_range('2026-01-01', periods=3, freq='h', tz='UTC')
    prices(conn, times, [100., 101., 102.])
    data = Data(conn, times[1])
    assert list(data.price('binance:BTCUSDT')) == [100.]
    conn.execute('INSERT INTO universe_membership(as_of, instrument_id) VALUES (?, ?)', [times[1], 'binance:ETHUSDT'])
    data = Data(conn, times[-1])
    assert data.member('binance:BTCUSDT', times).tolist() == [True, False, False]


def test_s3_volatility_does_not_subtract_price_costs(conn):
    instrument(conn)
    times = pd.date_range('2026-01-01', periods=250, freq='h', tz='UTC')
    prices(conn, times, np.exp(np.arange(250) * .001) * 100)
    w = windows(Data(conn, times[-1] + pd.Timedelta('1h')), 'S3', 'binance:BTCUSDT',
                {'mode': 'historical'}, '24h', times[0])
    assert len(w)
    assert w.cost.eq(0).all()
    assert w.reported_fee_bp.eq(11).all()
    assert np.allclose(w.gross, 0, atol=1e-14)


def test_snapshot_ingest_lag_never_reuses_trigger_snapshot(conn):
    instrument(conn, 'hl:BTC', 'hl')
    times = pd.date_range('2026-12-07', periods=300, freq='5min', tz='UTC')
    prices(conn, times, np.r_[102., 101., np.full(298, 100.)], 'hl:BTC', True)
    conn.execute("UPDATE market_snapshots SET ingested_at = ts + INTERVAL '30 seconds', at_oi_cap = false")
    data = Data(conn, times[-1] + pd.Timedelta('1h'))
    t = times[0] + pd.Timedelta('30s')
    frame = triggers.result([(t, 'hl:BTC', 1, json.dumps({'mode': 'forward', 'version': '5min'}))])
    _, records, _ = grade(data, frame, triggers.registration('S8'), '24h', times[0])
    assert records[0]['entry_ts'] == times[1]
    assert records[0]['gross'] == pytest.approx(100.)


def test_s1_hourly_cascade_ignores_daily_rows(conn):
    instrument(conn)
    instrument(conn, 'coinalyze:BTC', 'coinalyze')
    times = pd.date_range('2026-01-01', periods=800, freq='h', tz='UTC')
    values = np.full(800, 100.)
    values[749] = 90.
    prices(conn, times, values)
    oi = np.full(800, 100.)
    oi[750] = 90.
    market.upsert(conn, 'market_snapshots', pd.DataFrame({
        'instrument_id': 'binance:BTCUSDT', 'ts': times, 'ingested_at': times, 'oi_usd': oi}), ['instrument_id', 'ts'])
    liquidations = 2 + np.sin(np.arange(800))
    liquidations[749] = 1000
    frame = pd.DataFrame({'instrument_id': 'coinalyze:BTC', 'ts': times, 'interval': '1h',
                          'long_usd': liquidations, 'short_usd': 0.})
    market.upsert(conn, 'liquidations', frame, ['instrument_id', 'ts', 'interval'])
    hits = triggers.triggers_S1(conn, times[0], times[-1], times[-1])
    assert len(hits) == 1
    assert hits.iloc[0].trigger_ts == times[750]
    assert hits.iloc[0].direction == 1
    conn.execute('UPDATE liquidations SET long_usd = 2 WHERE ts < ?', [times[749]])
    assert triggers.triggers_S1(conn, times[0], times[-1], times[-1]).empty
    conn.execute("UPDATE liquidations SET interval = '1d'")
    assert triggers.triggers_S1(conn, times[0], times[-1], times[-1]).empty


def test_s4_friday_to_monday_cash_score(conn):
    instrument(conn, 'hl:xyz:BTC', 'hl', 'equity', 'xyz')
    # 2026-12-14 is a Monday; 09:00 New York = 14:00 UTC.
    times = pd.date_range('2026-12-14 12:00Z', periods=5, freq='h')
    prices(conn, times, [100., 102., 103., 104., 105.], 'hl:xyz:BTC')
    conn.execute("INSERT INTO cash_reference(underlying, date, close) VALUES ('BTC', '2026-12-11', 100), ('BTC', '2026-12-14', 103)")
    frame = triggers.triggers_S4(conn, '2026-12-01', '2026-12-16', '2026-12-16')
    assert len(frame) == 1
    assert frame.iloc[0].trigger_ts == utc('2026-12-14 14:00Z')
    _, records, _ = grade(Data(conn, '2026-12-16'), frame, triggers.registration('S4'),
                          'Monday cash close', '2026-12-01')
    assert records[0]['gross'] == pytest.approx(300)
    assert records[0]['entry_ts'] == utc('2026-12-14 15:00Z')
    assert records[0]['cost'] == pytest.approx(21.6)


def test_random_comparison_uses_independent_events(conn):
    instrument(conn)
    times = pd.date_range('2026-01-01', periods=100, freq='h', tz='UTC')
    prices(conn, times, np.arange(100) + 100.)
    frame = triggers.result([(times[1], 'binance:BTCUSDT', 1, '{"mode":"historical"}')])
    data = Data(conn, times[-1] + pd.Timedelta('1h'))
    spec = triggers.registration('S1')
    single, _, _ = grade(data, frame, spec, '24h', times[0])
    repeated, _, _ = grade(data, pd.concat([frame] * 10), spec, '24h', times[0])
    np.testing.assert_array_equal(single.random_direction, repeated.random_direction)
    assert len(repeated) == 1


def test_wallet_persistence_has_exact_dates_and_available_ranks(conn):
    conn.execute('ALTER TABLE wallet_scores ADD COLUMN scored_at TIMESTAMPTZ')
    for day, addresses in [('2026-12-01', ['a', 'b']), ('2026-12-08', ['b', 'c']),
                           ('2026-12-31', ['a', 'c']), ('2027-01-07', ['a', 'b'])]:
        for address in addresses:
            conn.execute('''INSERT INTO wallet_scores(date, address, segment, quality_rank,
                covered_from, covered_to, scored_at) VALUES (?, ?, 'crypto', 1,
                '2026-11-01', ?, ?)''', [day, address, day, day])
    report = triggers.wallet_persistence(conn, '2026-12-31')
    segment = report['segments']['crypto']
    assert [r['retained_share'] for r in segment['top_50_persistence']['7d']] == [.5]
    assert [r['retained_share'] for r in segment['top_50_persistence']['30d']] == [.5]
    assert max(r['covered_to'] for r in segment['wallet_coverage']).startswith('2026-12-31')


def test_module_cli_registers_backtest():
    import subprocess
    import sys

    result = subprocess.run([sys.executable, '-m', 'cdash.cli', 'setups', 'backtest', '--help'],
                            capture_output=True, text=True, check=False)
    assert result.returncode == 0, result.stderr
    assert 'backtest' in result.stdout


def test_unknown_liquidation_intervals_are_excluded(conn):
    instrument(conn, 'coinalyze:BTC', 'coinalyze')
    conn.execute('''INSERT INTO liquidations(instrument_id, ts, interval, long_usd, short_usd)
        VALUES ('coinalyze:BTC', '2026-01-01', 'unknown', 1000, 0),
               ('coinalyze:BTC', '2026-01-01 01:00:00', '1h', 100, 0)''')
    rows = Data(conn, '2026-01-03').rows('liquidations')
    assert rows['interval'].tolist() == ['1h']


def test_imported_oi_uses_registered_native_publication_lag(conn):
    instrument(conn)
    conn.execute('''INSERT INTO market_snapshots(instrument_id, ts, ingested_at, oi_usd,
        import_source, source) VALUES ('binance:BTCUSDT', '2026-01-01', '2026-02-01',
        100, 'v1:open_interest/2026.parquet', 'binance')''')
    data = Data(conn, '2026-01-02')
    values = data.series('market_snapshots', 'binance:BTCUSDT', 'oi_usd')
    assert values.index.tolist() == [utc('2026-01-01 01:00Z')]
    assert values.tolist() == [100]


def test_s6_trigger_normalizes_duckdb_session_timezone(conn):
    instrument(conn)
    instrument(conn, 'hl:BTC', 'hl')
    conn.execute("SET TimeZone='Asia/Singapore'")
    conn.execute('''INSERT INTO funding(instrument_id, ts, rate, interval_h, kind)
        VALUES ('hl:BTC', '2026-01-01 00:00:00+00', .001, 1, 'settled'),
               ('binance:BTCUSDT', '2026-01-01 00:00:00+00', .0008, 8, 'settled')''')
    frame = triggers.triggers_S6(conn, '2026-01-01', '2026-01-02', '2026-01-02')
    assert len(frame) == 1
    assert frame.iloc[0].trigger_ts == utc('2026-01-01')


def test_market_crypto_class_uses_sampler_cost_buckets(conn):
    instrument(conn, asset='crypto')
    data = Data(conn, '2026-01-01')
    assert data.cost('binance:BTCUSDT') == 11
    conn.execute("UPDATE instruments SET base = 'SOL'")
    assert Data(conn, '2026-01-01').cost('binance:BTCUSDT') == 17.8


def test_s3_unknown_listing_age_uses_observed_lower_bound(conn):
    instrument(conn)
    conn.execute('UPDATE instruments SET listed_at = NULL')
    times = pd.date_range('2026-01-01', periods=800, freq='h', tz='UTC')
    prices(conn, times, np.full(800, 100.))
    market.upsert(conn, 'market_snapshots', pd.DataFrame({
        'instrument_id': 'binance:BTCUSDT', 'ts': times, 'ingested_at': times,
        'oi_usd': np.r_[np.full(775, 100.), np.full(25, 120.)]}), ['instrument_id', 'ts'])
    assert triggers.triggers_S3(conn, times[0], times[-1], times[700]).empty
    frame = triggers.triggers_S3(conn, times[0], times[-1], times[-1])
    assert not frame.empty
    assert any('lower bound' in note for note in frame.attrs['limitations'])


@pytest.mark.parametrize('excluded', ['unknown_listing', 'ETF'])
def test_s4_registered_universe_exclusions(conn, excluded):
    instrument(conn, 'hl:xyz:BTC', 'hl', 'equity', 'xyz')
    underlying = 'TLT' if excluded == 'ETF' else 'BTC'
    conn.execute('UPDATE instruments SET underlying = ?', [underlying])
    if excluded == 'unknown_listing':
        conn.execute('UPDATE instruments SET listed_at = NULL')
    times = pd.date_range('2026-12-14 12:00Z', periods=5, freq='h')
    prices(conn, times, [100., 102., 103., 104., 105.], 'hl:xyz:BTC')
    conn.execute("INSERT INTO cash_reference(underlying, date, close) VALUES (?, '2026-12-11', 100)", [underlying])
    assert triggers.triggers_S4(conn, '2026-12-01', '2026-12-16', '2026-12-16').empty


def test_s4_holiday_friday_is_excluded_even_with_a_reference_row(conn):
    instrument(conn, 'hl:xyz:BTC', 'hl', 'equity', 'xyz')
    times = pd.date_range('2026-07-06 11:00Z', periods=5, freq='h')
    prices(conn, times, [100., 102., 103., 104., 105.], 'hl:xyz:BTC')
    conn.execute("INSERT INTO cash_reference(underlying, date, close) VALUES ('BTC', '2026-07-03', 100)")
    assert triggers.triggers_S4(conn, '2026-07-01', '2026-07-07', '2026-07-07').empty


def test_archive_returns_are_not_lost_in_non_utc_session(conn):
    from cdash.setups.archive import archive_results

    instrument(conn)
    times = pd.date_range('2026-01-01', periods=24 * 120, freq='h', tz='UTC')
    prices(conn, times, np.arange(len(times)) + 100.)
    market.upsert(conn, 'funding', pd.DataFrame({
        'instrument_id': 'binance:BTCUSDT', 'ts': times[::24], 'interval_h': 8,
        'kind': 'settled', 'rate': .0001 + np.sin(np.arange(120)) * .00001}), ['instrument_id', 'ts'])
    market.upsert(conn, 'market_snapshots', pd.DataFrame({
        'instrument_id': 'binance:BTCUSDT', 'ts': times[::24],
        'oi_usd': np.arange(120) + 1000.}), ['instrument_id', 'ts'])
    conn.execute("SET TimeZone='Asia/Singapore'")
    results = archive_results(conn, utc('2026-05-02'), 'archive_crowding', emit=lambda text: None)
    baseline = results[0]['summary']['current'][-1]
    assert baseline['n'] == 113
    assert baseline['median_%'] > 0
    assert conn.execute("SELECT current_setting('TimeZone')").fetchone()[0] == 'Asia/Singapore'


@pytest.mark.parametrize('source', ['candles', 'market_snapshots', 'funding', 'listed_at'])
def test_listing_age_boundary_and_future_evidence(conn, source):
    instrument(conn)
    iid = 'binance:BTCUSDT'
    conn.execute('UPDATE instruments SET listed_at = NULL')
    first = utc('2026-01-01')
    boundary = first + pd.Timedelta('30d')
    times = pd.DatetimeIndex([boundary - pd.Timedelta('1ns'), boundary])
    if source == 'listed_at':
        conn.execute('UPDATE instruments SET listed_at = ?', [first])
    elif source == 'candles':
        prices(conn, [first], [100.])
    elif source == 'funding':
        conn.execute('INSERT INTO funding(instrument_id, ts, interval_h, rate, kind) VALUES (?, ?, 1, .001, \'settled\')', [iid, first])
    else:
        prices(conn, [first], [100.], snapshots=True)
    age = Data(conn, boundary).listing_age(iid, times)
    assert age.ge(pd.Timedelta('30d')).tolist() == [False, True]
    if source == 'market_snapshots':
        # Evidence ingested after the trigger cannot establish its listing age.
        conn.execute('UPDATE market_snapshots SET ingested_at = ?', [boundary + pd.Timedelta('1h')])
        assert Data(conn, boundary + pd.Timedelta('2h')).listing_age(iid, times).isna().all()


def test_zero_results_report_scoped_coverage_and_cli(conn):
    instrument(conn, 'hl:xyz:BTC', 'hl', 'equity', 'xyz')
    times = pd.date_range('2026-12-01', periods=3, freq='h', tz='UTC')
    market.upsert(conn, 'funding', pd.DataFrame({
        'instrument_id': 'hl:xyz:BTC', 'ts': times, 'interval_h': 1,
        'kind': 'settled', 'premium': .001}), ['instrument_id', 'ts'])
    result = run_setup(conn, triggers.registration('S5'), '2026-12-02')
    coverage = '\n'.join(result['summary']['input_coverage'])
    assert '3 rows, 1 instruments, from 2026-12-01' in coverage
    assert 'market_snapshots' in coverage and 'none stored/available' in coverage
    for i in range(1, 9):
        result = run_setup(conn, triggers.registration(f'S{i}'), '2026-12-02')
        assert result['summary']['input_coverage']
    paths = data_paths()
    with market.write_session(paths, 'test') as database:
        market.run_migrations(database)
    result = CliRunner().invoke(app, ['setups', 'backtest', '--setup', 'S4'])
    assert result.exit_code == 0, result.output
    assert 'S4: hl HIP-3 single stocks candles 1h' in result.output
    assert 'cash_reference rows: 0' in result.output


def test_archive_conclusions_follow_numbers():
    from cdash.setups.archive import CROWDING_ARCHIVE, crowding_conclusion, regime_conclusion

    table = pd.DataFrame.from_dict(CROWDING_ARCHIVE, orient='index', columns=[
        'n', 'median_%', 'mean_%', 'p25_%', 'p75_%', 'win_rate_%'])
    assert 'does not exceed' in crowding_conclusion(table)
    table.loc['crowded long', ['median_%', 'win_rate_%']] = [100., 100.]
    text = crowding_conclusion(table)
    assert 'this exceeds the archived label spread' in text
    assert 'median 7d return differs from ALL coin-days' in text
    assert 'win rate differs from ALL coin-days' in text
    assert 'unavailable' in crowding_conclusion(table.iloc[:0])
    assert 'does not exceed' in regime_conclusion(pd.DataFrame({'btc_30d_med_%': [0, 1, 2, 3, 4]}))
    assert 'this exceeds' in regime_conclusion(pd.DataFrame({'btc_30d_med_%': [0, 1, 2, 3, 10]}))
    assert 'unavailable' in regime_conclusion(pd.DataFrame())
