"""Recorded public responses and fake HTTP only; every write uses the tmp data root."""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pandas as pd
import pytest
from typer.testing import CliRunner

from cdash.cli import app
from cdash.config import load_instruments
from cdash.ops.budget import Budget
from cdash.ops.locks import FileLock, LockBusy
from cdash.paths import data_paths
from cdash.pipeline.tick import tick
from cdash.sources.hyperliquid import (
    Hyperliquid,
    SourceFailure,
    parse_meta_ctxs,
    parse_perp_dexs,
    request_weight,
)
from cdash.store import market

FIXTURES = Path(__file__).parent / 'fixtures/hl'
NOW = datetime(2026, 12, 7, 8, 32, tzinfo=UTC)


def fixture(name):
    return json.loads((FIXTURES / f'{name}.json').read_text())


@pytest.mark.parametrize('instrument_id', [
    'hl:abcd:USA500', 'hl:cash:USA500', 'hl:flx:USA100', 'hl:flx:USA500',
    'hl:km:SMALL2000', 'hl:km:US500', 'hl:km:USTECH',
    'hl:mkts:SMALL2000', 'hl:mkts:US500', 'hl:mkts:USTECH',
    'hl:xyz:SP500', 'hl:xyz:XYZ100', 'hl:xyz:VIX',
])
def test_us_indices_have_cash_sessions(instrument_id):
    classification = load_instruments().instruments[instrument_id]
    assert classification.asset_class == 'index'
    assert classification.session_calendar == 'NYSE'


def test_reviewed_etf_commodity_and_non_us_sessions():
    instruments = load_instruments().instruments
    for name, asset_class, calendar in [('TLT', 'equity', 'NYSE'), ('HO', 'commodity', 'none')]:
        classification = instruments[f'hl:xyz:{name}']
        assert classification.asset_class == asset_class
        assert classification.underlying == name
        assert classification.session_calendar == calendar
    non_us = [classification for instrument_id, classification in instruments.items()
              if instrument_id.rsplit(':', 1)[-1] in {'JPN225', 'JP225', 'KR200', 'NIFTY', 'IBOV'}]
    assert non_us
    assert all(classification.session_calendar == 'none' for classification in non_us)


class Clock:
    def __init__(self):
        self.value = NOW.timestamp()
        self.sleeps = []

    def __call__(self):
        return self.value

    def sleep(self, delay):
        self.sleeps.append(delay)
        self.value += delay


def make_client(handler):
    clock = Clock()
    budget = Budget(data_paths(), clock=clock, sleep=clock.sleep)
    return Hyperliquid(budget, transport=httpx.MockTransport(handler), sleep=clock.sleep), clock


def handler(request):
    payload = json.loads(request.content)
    kind, dex = payload['type'], payload.get('dex', '')
    # Demonstrate that HTTP never happens under the exclusive database lock.
    with FileLock(data_paths().db_lock, shared=True).acquire(0):
        pass
    if kind == 'perpDexs':
        return httpx.Response(200, json=[None, {'name': 'xyz'}, {'name': 'io'}])
    if kind == 'metaAndAssetCtxs':
        return httpx.Response(200, json=fixture('metaAndAssetCtxs_' + (dex or 'main')))
    if kind == 'perpsAtOpenInterestCap':
        return httpx.Response(200, json=['BTC'] if not dex else [])
    raise AssertionError(kind)


@pytest.mark.parametrize(('dex', 'count'), [('', 235), ('xyz', 153), ('io', 27)])
def test_parse_recorded(dex, count):
    payload = fixture('metaAndAssetCtxs_' + (dex or 'main'))
    frame = parse_meta_ctxs(payload, dex, NOW)
    assert len(frame) == count
    assert set(frame.dex) == {dex or 'main'}
    assert frame.instrument_id.iloc[0] == 'hl:' + payload[0]['universe'][0]['name']
    assert (frame.oi_usd == frame.open_interest * frame.mark_px).all()
    assert (frame.funding_interval_h == 1).all()
    assert frame.delisted.tolist() == [m.get('isDelisted', False) for m in payload[0]['universe']]
    assert frame.funding_rate.iloc[0] == float(payload[1][0]['funding'])


def test_dexs_and_validation():
    names = parse_perp_dexs(fixture('perpDexs'))
    assert names[0] == '' and 'xyz' in names and 'io' in names
    payload = fixture('metaAndAssetCtxs_main')
    payload[1].pop()
    with pytest.raises(ValueError):
        parse_meta_ctxs(payload, '', NOW)
    with pytest.raises(ValueError):
        parse_meta_ctxs(fixture('metaAndAssetCtxs_main'), 'xyz', NOW)
    with pytest.raises(ValueError):
        parse_meta_ctxs(fixture('metaAndAssetCtxs_main'), '', NOW.replace(tzinfo=None))


def test_weights_and_actual_response_charge():
    assert request_weight('userFills', 2000) == 120
    assert request_weight('userFills', 1) == 21
    assert request_weight('candleSnapshot', 61) == 22
    assert request_weight('clearinghouseState') == 2
    assert request_weight('userRole') == 60
    client, _ = make_client(lambda _: httpx.Response(200, json=[{}] * 2000))
    try:
        client.request('userFills')
        state = json.loads(data_paths().hl_budget.read_text())
        assert state['weight_used'] == 120
    finally:
        client.close()


def test_429_retry():
    attempts = []

    def respond(request):
        attempts.append(request)
        return (httpx.Response(429, headers={'Retry-After': '3'}) if len(attempts) == 1
                else httpx.Response(200, json=[None]))

    client, clock = make_client(respond)
    try:
        assert client.fetch_perp_dexs() == ['']
        assert len(attempts) == 2 and clock.sleeps == [3]
        assert json.loads(data_paths().hl_budget.read_text())['weight_used'] == 40
    finally:
        client.close()


def test_parse_failure_safe_diagnostics():
    body = b'{"private": "do not log me"}'
    client, _ = make_client(lambda _: httpx.Response(200, content=body))
    try:
        with pytest.raises(SourceFailure) as caught:
            client.fetch_meta_ctxs('', NOW)
        assert caught.value.response_bytes == len(body)
        assert caught.value.response_sha256 == hashlib.sha256(body).hexdigest()
        assert 'private' not in str(caught.value)
    finally:
        client.close()


def test_tick_idempotent_classification_and_first_seen():
    client, _ = make_client(handler)
    paths = data_paths()
    try:
        assert tick(paths, NOW, client=client) == 0
        assert tick(paths, NOW, client=client) == 0
        with market.connect(paths) as conn:
            assert conn.execute('SELECT count(*) FROM market_snapshots').fetchone()[0] == 415
            assert conn.execute('SELECT count(*) FROM instruments').fetchone()[0] == 415
            assert conn.execute("SELECT asset_class, underlying, session_calendar FROM instruments "
                                "WHERE instrument_id = 'hl:xyz:NVDA'").fetchone() == ('equity', 'NVDA', 'NYSE')
            assert conn.execute("SELECT at_oi_cap FROM market_snapshots WHERE instrument_id = 'hl:BTC'").fetchone()[0]
            assert conn.execute('SELECT DISTINCT ts FROM market_snapshots').fetchone()[0] == NOW.replace(minute=30)
        assert tick(paths, NOW + timedelta(minutes=5), client=client) == 0
        with market.connect(paths) as conn:
            assert conn.execute('SELECT DISTINCT first_seen_at, listed_at FROM instruments').fetchall() == [(NOW, NOW)]
            assert conn.execute('SELECT count(*) FROM market_snapshots').fetchone()[0] == 830
    finally:
        client.close()


@pytest.mark.parametrize('failed_kind', ['metaAndAssetCtxs', 'perpsAtOpenInterestCap'])
def test_partial_failure(failed_kind):
    def respond(request):
        payload = json.loads(request.content)
        if payload.get('dex') == 'xyz' and payload['type'] == failed_kind:
            return httpx.Response(500, text='sensitive body')
        return handler(request)

    client, _ = make_client(respond)
    try:
        assert tick(data_paths(), NOW, client=client) == 3
        with market.connect(data_paths()) as conn:
            assert conn.execute('SELECT count(*) FROM quality_events').fetchone()[0] == 1
            assert conn.execute('SELECT status FROM runs').fetchone()[0] == 'degraded'
            count = conn.execute("SELECT count(*) FROM market_snapshots WHERE instrument_id LIKE 'hl:xyz:%'").fetchone()[0]
            assert count == (0 if failed_kind == 'metaAndAssetCtxs' else 153)
            if count:
                assert conn.execute("SELECT count(*) FROM market_snapshots WHERE instrument_id LIKE 'hl:xyz:%' AND at_oi_cap IS NULL").fetchone()[0] == count
        assert 'sensitive body' not in (data_paths().status / 'tick.json').read_text()
    finally:
        client.close()


@pytest.mark.parametrize('discovery_failed', [True, False])
def test_total_failure(discovery_failed):
    def respond(request):
        if discovery_failed or json.loads(request.content)['type'] != 'perpDexs':
            return httpx.Response(500)
        return handler(request)
    client, _ = make_client(respond)
    try:
        assert tick(data_paths(), NOW, client=client) == 1
        with market.connect(data_paths()) as conn:
            assert conn.execute('SELECT status FROM runs').fetchone()[0] == 'failed'
            assert conn.execute('SELECT count(*) FROM market_snapshots').fetchone()[0] == 0
    finally:
        client.close()


def test_db_busy_and_run_busy(monkeypatch):
    def busy(paths, job, wait_s):
        assert wait_s == 60
        raise LockBusy()
    client, _ = make_client(handler)
    try:
        monkeypatch.setattr(market, 'write_session', busy)
        assert tick(data_paths(), NOW, client=client) == 75
        status = json.loads((data_paths().status / 'tick.json').read_text())
        assert status['quality_events'][-1]['source'] == 'db'
        with FileLock(data_paths().job_lock('tick')).acquire(0), pytest.raises(SystemExit) as caught:
            tick(data_paths(), NOW, client=client)
        assert caught.value.code == 75
    finally:
        client.close()


def test_config_and_validate_coverage():
    config = load_instruments()
    assert config.normalize('kPEPE') == ('PEPE', 1000)
    assert config.normalize('hyna:1000PEPE') == ('PEPE', 1000)
    assert config.classify('hl:BTC', 'main').asset_class == 'crypto'
    assert config.classify('hl:xyz:UNKNOWN', 'xyz').asset_class == 'unclassified'
    for coin in ['SKHX', 'SMSN', 'KIOXIA']:
        item = config.classify('hl:xyz:' + coin, 'xyz')
        assert item.underlying and item.session_calendar == 'none'
    assert config.instruments['hl:xyz:SOXL'].note
    result = CliRunner().invoke(app, ['validate'])
    assert result.exit_code == 0, result.output
    for meta in fixture('metaAndAssetCtxs_xyz')[0]['universe']:
        key = 'hl:' + meta['name']
        assert key in config.instruments
        if config.instruments[key].asset_class == 'unclassified':
            assert key in result.output


def test_unknown_and_delisting_observations():
    from cdash.ingest.markets import ingest_markets

    payload = [{'universe': [{'name': 'xyz:UNKNOWN', 'maxLeverage': 2, 'isDelisted': True}]},
               [fixture('metaAndAssetCtxs_xyz')[1][0]]]
    frame = parse_meta_ctxs(payload, 'xyz', NOW)
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        for now in [NOW, NOW + timedelta(minutes=5)]:
            ingest_markets(conn, frame, None, load_instruments(), now, 'test')
        row = conn.execute("SELECT asset_class, first_seen_at, listed_at, delisted_at FROM instruments").fetchone()
        assert row == ('unclassified', NOW, NOW, NOW)
    result = CliRunner().invoke(app, ['validate'])
    assert 'hl:xyz:UNKNOWN' in result.output


def test_invalid_config(tmp_path):
    from pydantic import ValidationError

    path = tmp_path / 'instruments.yaml'
    path.write_text('venue_defaults: {}\nbase_normalization: []\ninstruments:\n  hl:BAD:\n    asset_class: nonsense\n')
    with pytest.raises(ValidationError):
        load_instruments(path)


def test_empty_venue():
    frame = parse_meta_ctxs([{'universe': []}, []], 'empty', NOW)
    assert frame.empty and 'instrument_id' in frame.columns
    assert pd.api.types.is_datetime64_any_dtype(parse_meta_ctxs(
        fixture('metaAndAssetCtxs_main'), '', NOW).ts)


def test_cli_tick_with_recorded_transport(monkeypatch):
    import importlib

    pipeline = importlib.import_module('cdash.pipeline.tick')
    client, _ = make_client(handler)
    monkeypatch.setattr(pipeline, 'Hyperliquid', lambda budget: client)
    result = CliRunner().invoke(app, ['tick'])
    assert result.exit_code == 0, result.exception
    with market.connect(data_paths()) as conn:
        assert conn.execute('SELECT count(*) FROM market_snapshots').fetchone()[0] == 415


def test_tick_parse_failure_records_hash():
    body = b'not-json-private-content'

    def respond(request):
        payload = json.loads(request.content)
        if payload.get('dex') == 'xyz' and payload['type'] == 'metaAndAssetCtxs':
            return httpx.Response(200, content=body)
        return handler(request)

    client, _ = make_client(respond)
    try:
        assert tick(data_paths(), NOW, client=client) == 3
        with market.connect(data_paths()) as conn:
            assert conn.execute('SELECT message, response_bytes, response_sha256 FROM quality_events').fetchone() == (
                'Response parse failed', len(body), hashlib.sha256(body).hexdigest())
        assert body.decode() not in (data_paths().status / 'tick.json').read_text()
    finally:
        client.close()


def test_tick_transaction_rolls_back(monkeypatch):
    import importlib

    pipeline = importlib.import_module('cdash.pipeline.tick')

    def broken_publish(*args):
        raise RuntimeError('Injected transaction failure')

    monkeypatch.setattr(pipeline, 'publish', broken_publish)
    client, _ = make_client(handler)
    try:
        assert tick(data_paths(), NOW, client=client) == 1
        log = (data_paths().logs / 'tick.log').read_text()
        assert 'Traceback (most recent call last)' in log
        assert 'RuntimeError: Injected transaction failure' in log
        status = json.loads((data_paths().status / 'tick.json').read_text())
        assert status['quality_events'][-1]['message'] == 'Job failed (RuntimeError)'
        with market.connect(data_paths()) as conn:
            for table in ['instruments', 'market_snapshots', 'runs']:
                assert conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0] == 0
    finally:
        client.close()


def test_tick_hourly_funding_first_sample_all_venues():
    paths = data_paths()
    rate = '0.001'

    def respond(request):
        response = handler(request)
        if json.loads(request.content)['type'] == 'metaAndAssetCtxs':
            payload = response.json()
            for ctx in payload[1]:
                ctx['funding'] = rate
                ctx['premium'] = '0.002'
            return httpx.Response(200, json=payload)
        return response

    client, _ = make_client(respond)
    hour = NOW.replace(minute=0)
    try:
        # No late replacement for a missed opening tick.
        assert tick(paths, hour - timedelta(minutes=1), client=client) == 0
        with market.connect(paths) as conn:
            assert conn.execute('SELECT count(*) FROM funding').fetchone() == (0,)
        assert tick(paths, hour, client=client) == 0
        rate = '0.003'
        for minute in (4, 5, 59):
            assert tick(paths, hour + timedelta(minutes=minute), client=client) == 0
        with market.connect(paths) as conn:
            assert conn.execute('SELECT count(*) FROM funding').fetchone() == (415,)
            assert conn.execute('SELECT DISTINCT ts, rate, interval_h, premium, kind, writer, source '
                                'FROM funding').fetchall() == [
                (hour, .001, 1, .002, 'live', 'cdash', 'hyperliquid:metaAndAssetCtxs')]
            assert conn.execute('SELECT count(*) FROM instruments i ANTI JOIN funding f '
                                'USING (instrument_id)').fetchone() == (0,)
        assert tick(paths, hour + timedelta(hours=1), client=client) == 0
        with market.connect(paths) as conn:
            assert conn.execute('SELECT count(*) FROM funding').fetchone() == (830,)
            assert conn.execute('SELECT DISTINCT rate FROM funding WHERE ts=?',
                                [hour + timedelta(hours=1)]).fetchall() == [(.003,)]
    finally:
        client.close()
