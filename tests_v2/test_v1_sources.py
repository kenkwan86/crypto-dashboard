"""Offline v1 collector contracts ported to DuckDB. Analytics parity belongs to 2c."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pandas as pd
import pytest

from cdash.config import load_instruments
from cdash.ops.locks import FileLock
from cdash.paths import data_paths
from cdash.pipeline.collect import collect, sweep_candidates
from cdash.pipeline.daily import daily
from cdash.pipeline.jobs import write_result
from cdash.sources import binance_bybit as cex
from cdash.sources.coinalyze import CoinalyzeClient, parse_history
from cdash.sources.deribit import Deribit, parse_chain, parse_dvol
from cdash.sources.hyperliquid import Hyperliquid
from cdash.sources.result import Result
from cdash.store import market
from cdash.universe import instrument, latest_members, parse_markets, rank_members, universe

NOW = pd.Timestamp('2026-12-07T12:00Z')
FIXTURES = Path(__file__).parent / 'fixtures'


def fixture(folder, name='responses'):
    return json.loads((FIXTURES / folder / (name + '.json')).read_text())


def exchange():
    payload = fixture('ccxt')
    client = MagicMock()
    client.has = {'fetchFundingIntervals': True, 'fetchFundingRateHistory': True}
    for method, field in [('load_markets', 'markets'), ('fetch_tickers', 'tickers'),
                          ('fetch_funding_rates', 'rates'), ('fetch_funding_intervals', 'intervals'),
                          ('fetch_open_interest', 'oi'), ('fetch_ohlcv', 'candles'),
                          ('fetch_funding_rate_history', 'funding_history'),
                          ('fetch_open_interest_history', 'oi_history')]:
        getattr(client, method).return_value = payload[field]
    return client


def seed():
    paths = data_paths()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        rows = [instrument(venue, 'BTC', NOW, venue_id='BTCUSDT', exchange_symbol='BTC/USDT:USDT')
                for venue in ('binance', 'bybit')]
        rows += [instrument('coinalyze', 'BTC', NOW)]
        market.upsert(conn, 'instruments', pd.DataFrame(rows), ['instrument_id'])
        market.upsert(conn, 'instruments', pd.DataFrame([dict(instrument_id='hl:BTC', venue='hl',
                      dex='main', base='BTC', asset_class='crypto', first_seen_at=NOW)]), ['instrument_id'])
        market.upsert(conn, 'market_snapshots', pd.DataFrame([dict(instrument_id='hl:BTC',
                      ts=NOW, oi_usd=100000, day_ntl_vlm=2000000)]), ['instrument_id', 'ts'])
        market.upsert(conn, 'universe_membership', pd.DataFrame([
            dict(as_of=NOW, instrument_id=r['instrument_id'], rank=1) for r in rows]),
            ['as_of', 'instrument_id'])
    return paths


def coinalyze():
    payload = fixture('coinalyze')
    def handler(request):
        field = {'future-markets': 'markets', 'liquidation-history': 'liquidations',
                 'open-interest-history': 'oi'}[request.url.path.rsplit('/', 1)[-1]]
        return httpx.Response(200, json=payload[field])
    return CoinalyzeClient('synthetic', transport=httpx.MockTransport(handler), sleep=lambda _: None)


def test_collect_end_to_end_idempotence_missing_key_and_sweeps():
    paths = seed()
    clients = {v: exchange() for v in ('binance', 'bybit')}
    client = coinalyze()
    try:
        # The :22 timer still requests v1's full 24 completed Coinalyze hours.
        assert collect(paths, NOW + pd.Timedelta(minutes=22), exchanges=clients, coinalyze_client=client) == 0
        assert collect(paths, NOW + pd.Timedelta(minutes=22), exchanges=clients, coinalyze_client=client) == 0
    finally:
        client.close()
    assert clients['binance'].fetch_funding_rates.call_count == 2  # v1 minor fixes
    assert clients['binance'].fetch_funding_rate_history.call_count == 1
    assert clients['binance'].fetch_open_interest_history.call_count == 1
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM funding').fetchone() == (4,)
        assert conn.execute('SELECT distinct interval_h FROM funding').fetchall() == [(4.0,)]
        for table in ('funding', 'candles', 'liquidations'):
            assert conn.execute(f"SELECT distinct writer, import_source FROM {table}").fetchall() == [('cdash', None)]
            assert conn.execute(f'SELECT count(*) FROM {table} WHERE ingested_at IS NULL').fetchone() == (0,)
        assert conn.execute("SELECT oi_usd FROM market_snapshots WHERE instrument_id='bybit:BTCUSDT'").fetchone() == (180000,)
        assert conn.execute('SELECT count(*) FROM candles').fetchone() == (1,)
        assert conn.execute('SELECT count(*) FROM liquidations').fetchone() == (24,)
    assert paths.current.is_symlink()
    assert collect(paths, NOW, exchanges=clients) == 3
    with market.connect(paths) as conn:
        assert conn.execute("SELECT count(*) FROM quality_events WHERE source='coinalyze:key'").fetchone() == (1,)
    assert collect(paths, NOW + pd.Timedelta(hours=2), exchanges=clients) == 3
    assert clients['binance'].fetch_funding_rate_history.call_count == 2


@pytest.mark.parametrize('kinds,expected', [
    (['settled', 'live'], 'settled'), (['live', 'settled'], 'settled'),
    (['live'], 'live'), (['settled', 'settled'], 'settled'),
    ([None, 'live'], None), ([None, 'settled'], 'settled'),
])
def test_funding_kind_priority_complete_rows(kinds, expected):
    paths = seed()
    with market.write_session(paths, 'test') as conn:
        for index, kind in enumerate(kinds):
            result = Result({'funding': [dict(instrument_id='binance:BTCUSDT', ts=NOW,
                             rate=index, interval_h=index + 1, kind=kind, source='binance')]})
            write_result(conn, result, 'synthetic')
        row = conn.execute('SELECT kind, rate, interval_h FROM funding').fetchone()
        assert row[0] == expected
        assert row[2] == row[1] + 1  # no field mixing
        assert conn.execute('SELECT count(*) FROM funding').fetchone() == (1,)


def test_sweep_per_symbol_boundary_future_and_oi_coverage():
    paths = seed()
    with market.write_session(paths, 'test') as conn:
        members = latest_members(conn, NOW)
        rows = [dict(instrument_id='binance:BTCUSDT', ts=NOW-pd.Timedelta(minutes=90)),
                dict(instrument_id='bybit:BTCUSDT', ts=NOW+pd.Timedelta(hours=1))]
        market.upsert(conn, 'funding', pd.DataFrame(rows), ['instrument_id', 'ts'])
        assert sweep_candidates(conn, 'funding', members, NOW) == {'bybit:BTCUSDT', 'coinalyze:BTC'}
        assert 'binance:BTCUSDT' in sweep_candidates(conn, 'funding', members, NOW+pd.Timedelta(seconds=1))
        assert 'binance:BTCUSDT' in sweep_candidates(conn, 'market_snapshots', members, NOW)
        assert latest_members(conn, NOW-pd.Timedelta(seconds=1)).empty


@pytest.mark.parametrize('history,expected', [([], 24), (None, 0), ('invalid', 0)])
def test_liquidation_valid_quiet_history_only(history, expected):
    mapping = {'BTCUSD_PERP.A': 'BTC', 'ETHUSD_PERP.A': 'ETH'}
    rows, missing = parse_history([dict(symbol='BTCUSD_PERP.A', history=history)],
                                 mapping, NOW, liquidations=True)
    assert len(rows) == expected
    assert 'ETHUSD_PERP.A' in missing
    assert all(r['interval'] == '1h' and r['long_usd'] == 0 and r['ts'] < NOW for r in rows)


def test_liquidation_aggregation_current_hour_and_interval_keys():
    payload = fixture('coinalyze')['liquidations']
    payload += [dict(symbol='BTCUSDT_PERP.A', history=[])]
    rows, missing = parse_history(payload, {'BTCUSD_PERP.A': 'BTC', 'BTCUSDT_PERP.A': 'BTC'},
                                 NOW, liquidations=True)
    assert not missing and len(rows) == 24
    assert sum(r['long_usd'] for r in rows) == 5
    assert sum(r['short_usd'] for r in rows) == 6
    paths = seed()
    with market.write_session(paths, 'test') as conn:
        write_result(conn, Result({'liquidations': rows}), 'fixture')
        write_result(conn, Result({'liquidations': [rows[0] | dict(interval='1d', long_usd=100)]}), 'fixture')
        assert conn.execute('SELECT count(*) FROM liquidations').fetchone() == (25,)
        assert conn.execute("SELECT sum(long_usd) FROM liquidations WHERE interval='1h'").fetchone() == (5,)


def test_parse_oi_and_intervals():
    data = fixture('ccxt')
    assert cex.parse_oi(data['oi'], {'last': 90000}, 'binance:BTCUSDT', NOW)['oi_usd'] == 180000
    assert cex.parse_oi({'openInterestValue': 7}, {}, 'bybit:BTCUSDT', NOW)['oi_usd'] == 7
    with pytest.raises(ValueError):
        cex.parse_oi(data['oi'], {}, 'bybit:BTCUSDT', NOW)
    assert [cex.interval_hours(s) for s in ('8h', '4h', '1h', None)] == [8, 4, 1, None]


def test_sweep_deadline_is_shared_and_failure_does_not_lose_live_rows():
    client = exchange()
    members = pd.DataFrame([dict(exchange_symbol='BTC/USDT:USDT', instrument_id='binance:BTCUSDT')])
    result = cex.fetch(client, 'binance', members, NOW,
                       {'funding': {'binance:BTCUSDT'}, 'market_snapshots': {'binance:BTCUSDT'}},
                       1, monotonic=lambda: 2)
    assert len(result.errors) == 2
    assert result.tables['funding'][0]['kind'] == 'live'
    client.fetch_open_interest_history.assert_not_called()
    client.fetch_funding_rate_history.assert_not_called()


def test_daily_options_leaderboard_universe_and_budget():
    paths = seed()
    captured = NOW + pd.Timedelta(minutes=7)
    def handler(request):
        name = 'dvol' if request.url.path.endswith('get_volatility_index_data') else 'chain'
        payload = fixture('deribit', name)
        if name == 'chain':
            payload['result'][0]['instrument_name'] = request.url.params['currency'] + '-25DEC26-90000-C'
        return httpx.Response(200, json=payload)
    options = Deribit(transport=httpx.MockTransport(handler), clock=lambda: captured)
    budget = MagicMock()
    hl = Hyperliquid(budget, transport=httpx.MockTransport(
        lambda request: httpx.Response(200, json=fixture('hl', 'leaderboard_synthetic'))))
    try:
        for _ in range(2):
            assert daily(paths, NOW, deribit=options, hl=hl,
                         exchanges={v: exchange() for v in ('binance', 'bybit')},
                         hud=lambda now: Result()) == 0
    finally:
        options.close()
        hl.close()
    assert [call.args for call in budget.take.call_args_list] == [(20,), (20,)]
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM options_dvol').fetchone() == (2,)
        assert conn.execute('SELECT distinct ts, snapshot_day, legacy_expiry FROM options_chain').fetchall() == [(captured, NOW.floor('D'), '25DEC26')]
        assert conn.execute('SELECT date, address, account_value FROM leaderboard_daily').fetchall() == [(NOW.date(), '0xabc', 1000)]
        assert conn.execute('SELECT count(*) FROM universe_membership').fetchone() == (4,)
        assert conn.execute("SELECT count(*) FROM instruments WHERE instrument_id IN ('deribit:BTC','deribit:ETH')").fetchone() == (2,)


def test_deribit_parsers_from_synthetic_responses():
    assert len(parse_dvol(fixture('deribit', 'dvol'), 'BTC', NOW)) == 1
    chain = parse_chain(fixture('deribit', 'chain'), 'BTC', NOW)
    assert chain[0]['ts'] == NOW and chain[0]['mark_iv'] == 50


def test_universe_combines_volume_adds_oi_and_filters_markets():
    config = load_instruments()
    markets = fixture('ccxt')['markets']
    markets['STOCK/USDT:USDT'] = markets['BTC/USDT:USDT'] | dict(base='STOCK', info={'underlyingType': 'EQUITY'})
    markets['USDC/USDT:USDT'] = markets['BTC/USDT:USDT'] | dict(base='USDC')
    parsed = parse_markets(markets, 'binance', NOW, config)
    assert len(parsed) == 1
    rows = [instrument('binance', f'C{i}', NOW, exchange_symbol=f'C{i}', venue_id=f'C{i}USDT') for i in range(52)]
    tickers = {f'C{i}': {'quoteVolume': 100-i} for i in range(52)}
    hl = pd.DataFrame([dict(instrument_id='hl:C51', base='C51', oi_usd=1000, day_ntl_vlm=1),
                       dict(instrument_id='hl:C50', base='C50', oi_usd=1, day_ntl_vlm=1000)])
    membership, _ = rank_members(rows, tickers, hl, NOW)
    selected = {r['instrument_id']: r for r in membership}
    assert selected['binance:C50USDT']['rank'] == 1
    assert selected['binance:C51USDT']['rule'] == 'hl_oi_top30_reference_listed'
    assert selected['hl:C50']['volume_usd'] == 1050
    assert 'coinalyze:C51' in selected
    pepe = instrument('binance', '1000PEPE', NOW, venue_id='1000PEPEUSDT', exchange_symbol='1000PEPE/USDT:USDT')
    assert (pepe['instrument_id'], pepe['base'], pepe['legacy_symbol'], pepe['size_multiplier']) == ('binance:1000PEPEUSDT', 'PEPE', '1000PEPE', 1000)


def test_universe_uses_only_stored_as_of_hl_and_network_outside_lock():
    paths = seed()
    clients = {v: exchange() for v in ('binance', 'bybit')}
    def tickers():
        with FileLock(paths.db_lock).acquire(0):
            return fixture('ccxt')['tickers']
    clients['binance'].fetch_tickers.side_effect = tickers
    assert universe(paths, NOW, exchanges=clients) == 0
    assert universe(paths, NOW-pd.Timedelta(hours=1), exchanges=clients) == 1


def test_budgeted_leaderboard_429_and_safe_failure():
    budget = MagicMock()
    responses = [httpx.Response(429, headers={'Retry-After': '2'}),
                 httpx.Response(200, json=fixture('hl', 'leaderboard_synthetic'))]
    client = Hyperliquid(budget, transport=httpx.MockTransport(lambda _: responses.pop(0)))
    try:
        assert len(client.fetch_leaderboard(NOW)) == 1
    finally:
        client.close()
    assert budget.take.call_count == 2
    budget.backoff_429.assert_called_once_with(0, 2.0)
    result = Result()
    result.fail('fixture', RuntimeError('synthetic secret'))
    assert 'synthetic secret' not in json.dumps(result.errors)


def test_job_run_lock_busy():
    paths = seed()
    with FileLock(paths.job_lock('collect')).acquire(0), pytest.raises(SystemExit) as caught:
        collect(paths, NOW, exchanges={})
    assert caught.value.code == 75


def test_coinalyze_pacing_batches_429_and_aggregate_preference(monkeypatch):
    sleeps, requests = [], []
    responses = [httpx.Response(429, headers={'Retry-After': '2'}),
                 httpx.Response(200, json=[]), httpx.Response(200, json=[])]
    monkeypatch.setattr('cdash.sources.coinalyze.time.monotonic', lambda: 10)
    def handler(request):
        requests.append(request)
        return responses.pop(0)
    client = CoinalyzeClient('synthetic', transport=httpx.MockTransport(handler), sleep=sleeps.append)
    try:
        assert client.liquidation_history([f'C{i}' for i in range(21)], '1hour', 1, 2) == []
        assert sleeps == [2, 1.6, 1.6]
        assert len(requests[0].url.params['symbols'].split(',')) == 20
        assert requests[-1].url.params['symbols'] == 'C20'
        assert requests[-1].url.params['convert_to_usd'] == 'true'
        client.future_markets = lambda: [
            dict(symbol=s, base_asset='BTC', quote_asset='USD', is_perpetual=True)
            for s in ('BTC.A', 'BTC.B')]
        assert client.perp_symbols_for_bases({'BTC'}) == {'BTC.A': 'BTC'}
    finally:
        client.close()


def test_funding_pagination_and_intervals_reuse():
    client = exchange()
    millis = int((NOW - pd.Timedelta(hours=48)).timestamp() * 1000)
    page = [dict(timestamp=millis + i * 1000, fundingRate=.0003) for i in range(1000)]
    client.fetch_funding_rate_history.side_effect = [page, []]
    members = pd.DataFrame([dict(exchange_symbol='BTC/USDT:USDT', instrument_id='bybit:BTCUSDT')])
    result = cex.fetch(client, 'bybit', members, NOW,
                       {'funding': {'bybit:BTCUSDT'}, 'market_snapshots': set()},
                       100, monotonic=lambda: 0)
    assert not result.errors
    assert client.fetch_funding_rate_history.call_args.kwargs['since'] == page[-1]['timestamp'] + 1
    client.fetch_funding_rates.assert_called_once()
    assert all(r['interval_h'] == 4 for r in result.tables['funding'])


def test_source_failures_are_degraded_or_failed_without_disclosing_text():
    paths = seed()
    bad = exchange()
    for method in ('fetch_funding_rates', 'fetch_funding_intervals', 'fetch_tickers',
                   'fetch_open_interest', 'fetch_ohlcv', 'fetch_funding_rate_history',
                   'fetch_open_interest_history'):
        getattr(bad, method).side_effect = RuntimeError('synthetic secret')
    assert collect(paths, NOW, exchanges={'binance': bad}) == 1
    assert collect(paths, NOW, exchanges={'binance': bad, 'bybit': exchange()}) == 3
    with market.connect(paths) as conn:
        messages = str(conn.execute('SELECT message FROM quality_events').fetchall())
        assert 'synthetic secret' not in messages
        assert conn.execute("SELECT count(*) FROM funding WHERE instrument_id LIKE 'binance:%'").fetchone() == (0,)


def test_cli_loads_secrets_only_for_collect(monkeypatch):
    from typer.testing import CliRunner

    from cdash.cli import app

    loader = MagicMock()
    monkeypatch.setattr('cdash.settings.load_secrets', loader)
    monkeypatch.setattr('cdash.pipeline.collect.collect', lambda *a, **k: 3)
    monkeypatch.setattr('cdash.pipeline.daily.daily', lambda *a, **k: 0)
    monkeypatch.setattr('cdash.universe.universe', lambda *a, **k: 0)
    runner = CliRunner()
    assert runner.invoke(app, ['collect']).exit_code == 3
    assert runner.invoke(app, ['daily']).exit_code == 0
    assert runner.invoke(app, ['universe']).exit_code == 0
    loader.assert_called_once_with()


def test_migration_preserves_existing_rows_and_adds_lossless_v1_fields(tmp_path, monkeypatch):
    paths = data_paths()
    migrations = tmp_path / 'migrations'
    migrations.mkdir()
    original = market.MIGRATIONS_DIR
    (migrations / '0001_core.sql').write_text((original / '0001_core.sql').read_text())
    with market.write_session(paths, 'test') as conn:
        with monkeypatch.context() as patch:
            patch.setattr(market, 'MIGRATIONS_DIR', migrations)
            market.run_migrations(conn)
        market.upsert(conn, 'funding', pd.DataFrame([dict(instrument_id='hl:BTC', ts=NOW,
                      rate=.001, kind='settled', interval_h=1)]), ['instrument_id', 'ts'])
        assert market.run_migrations(conn) == ['0002_v1_sources', '0003_v1_import', '0004_import_merges', '0005_v1_analytics', '0006_v1_current_universe', '0007_v1_hyperliquid_scope', '0008_v1_chain_order', '0009_cash_reference', '0010_wallet_stream', '0011_wallet_scores', '0012_cost_samples', '0013_wallet_follow', '0014_wallet_screen']
        assert conn.execute('SELECT rate, writer, ingested_at, import_source FROM funding').fetchone() == (.001, None, None, None)
        for table in ('funding', 'market_snapshots', 'candles', 'liquidations', 'options_dvol', 'options_chain'):
            columns = {r[0] for r in conn.execute(f'DESCRIBE {table}').fetchall()}
            assert {'writer', 'ingested_at', 'import_source'} <= columns


def test_database_busy_returns_75_and_status_event(monkeypatch):
    from cdash.ops.locks import LockBusy

    paths = seed()
    def busy(*args, **kwargs):
        assert kwargs['wait_s'] == 300
        raise LockBusy()
    monkeypatch.setattr(market, 'write_session', busy)
    assert collect(paths, NOW, exchanges={}) == 75
    status = json.loads((paths.status / 'collect.json').read_text())
    assert status['errors'][0]['source'] == 'db'


def test_deribit_parse_failures_have_hashes_not_bodies():
    options = Deribit(transport=httpx.MockTransport(lambda _: httpx.Response(
        200, json={'result': {'private': 'synthetic payload'}})))
    try:
        result = options.fetch(NOW)
    finally:
        options.close()
    assert len(result.errors) == 4
    assert all(error['response_bytes'] > 0 and len(error['response_sha256']) == 64
               for error in result.errors.values())
    assert 'synthetic payload' not in json.dumps(result.errors)


def test_leaderboard_utc_date():
    from cdash.sources.hyperliquid import parse_leaderboard

    rows = parse_leaderboard(fixture('hl', 'leaderboard_synthetic'),
                             pd.Timestamp('2026-12-08T01:00:00+08:00'))
    assert rows[0]['date'] == NOW.date()


def test_empty_options_responses_remain_quality_holes():
    def handler(request):
        result = {'data': []} if request.url.path.endswith('get_volatility_index_data') else []
        return httpx.Response(200, json={'result': result})
    client = Deribit(transport=httpx.MockTransport(handler))
    try:
        result = client.fetch(NOW)
    finally:
        client.close()
    assert len(result.errors) == 4
    assert not any(result.tables.values())


def test_exchanges_load_only_linear_markets(monkeypatch):
    clients = cex.exchanges()
    for client in clients.values():
        assert client.options['defaultType'] == 'swap'
        assert client.options['fetchMarkets']['types'] == ['linear']
    bybit = clients['bybit']
    linear = MagicMock(return_value=[])
    monkeypatch.setattr(bybit, 'fetch_future_markets', linear)
    monkeypatch.setattr(bybit, 'fetch_spot_markets', lambda *_: pytest.fail('Spot requested'))
    monkeypatch.setattr(bybit, 'fetch_option_markets', lambda *_: pytest.fail('Options requested'))
    assert bybit.fetch_markets() == []
    linear.assert_called_once_with({'category': 'linear'})


@pytest.mark.parametrize('coverage,code', [('partial', 0), ('none', 3), ('request_failure', 3)])
def test_coinalyze_liquidation_warning_and_base_failure(coverage, code):
    paths = seed()
    payload = fixture('coinalyze')
    client = MagicMock()
    client.response_metadata = {}
    client.perp_symbols_for_bases.return_value = {
        'BTCUSD_PERP.A': 'BTC', 'BTCUSDC_PERP.A': 'BTC'}
    client.open_interest_history.return_value = [
        payload['oi'][0], dict(symbol='BTCUSDC_PERP.A', history=[])]
    if coverage == 'request_failure':
        client.liquidation_history.side_effect = RuntimeError()
    else:
        client.liquidation_history.return_value = [
            dict(symbol='BTCUSDC_PERP.A', history=None),
            payload['liquidations'][0] if coverage == 'partial'
            else dict(symbol='BTCUSD_PERP.A')]  # missing history is not quiet trading
    assert collect(paths, NOW, exchanges={v: exchange() for v in ('binance', 'bybit')},
                   coinalyze_client=client) == code
    with market.connect(paths) as conn:
        events = dict(conn.execute('SELECT source, severity FROM quality_events').fetchall())
        assert conn.execute('SELECT status FROM runs').fetchone() == ('ok' if code == 0 else 'degraded',)
        if coverage == 'request_failure':
            assert events['coinalyze:liquidations'] == 'error'
        else:
            assert events['coinalyze:liquidations:BTCUSDC_PERP.A'] == 'warning'
            if coverage == 'none':
                assert events['coinalyze:liquidations:base:BTC'] == 'error'
            else:
                assert set(events.values()) == {'warning'}
        assert conn.execute('SELECT count(*) FROM liquidations').fetchone() == (
            24 if coverage == 'partial' else 0,)
    status = json.loads((paths.status / 'collect.json').read_text())
    assert status['stages']['coinalyze']['status'] == ('ok' if code == 0 else 'degraded')


@pytest.mark.parametrize('valid, degraded', [(True, False), (False, True)])
def test_coinalyze_oi_misses_are_warnings_unless_base_has_no_valid_market(valid, degraded):
    from cdash.sources.coinalyze import fetch

    payload = fixture('coinalyze')
    client = MagicMock()
    client.response_metadata = {}
    client.perp_symbols_for_bases.return_value = {'BTCUSD_PERP.A': 'BTC', 'BTCUSDC_PERP.A': 'BTC'}
    client.liquidation_history.return_value = [
        payload['liquidations'][0], dict(symbol='BTCUSDC_PERP.A', history=[])]
    client.open_interest_history.return_value = [
        payload['oi'][0] if valid else dict(symbol='BTCUSD_PERP.A'),
        dict(symbol='BTCUSDC_PERP.A', history=None)]
    result = fetch(client, {'BTC'}, NOW)
    assert result.degraded == degraded
    assert result.errors['coinalyze:market_snapshots:BTCUSDC_PERP.A']['severity'] == 'warning'
    assert ('coinalyze:market_snapshots:base:BTC' in result.errors) == degraded
