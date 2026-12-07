"""Recorded pages, inclusive boundaries, native provenance and offline budgets."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pandas as pd
import pytest

from cdash.paths import data_paths
from cdash.pipeline.backfill import backfill, candle_pages, funding_pages
from cdash.sources.hyperliquid import Hyperliquid, request_weight
from cdash.store import market

FIXTURES = Path(__file__).parent / 'fixtures/hl'
NOW = pd.Timestamp('2026-12-08', tz='UTC')


def fixture(name):
    return json.loads((FIXTURES / (name + '.json')).read_text())


def client_for(pages):
    requests = []
    iterator = iter(pages)
    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(200, json=next(iterator))
    budget = MagicMock()
    return Hyperliquid(budget, transport=httpx.MockTransport(handle)), requests, budget


def test_funding_inclusive_paging_same_ms_and_budget():
    data = fixture('fundingHistory_xyzNVDA')
    pages = [data[:20] + [data[19]], data[19:], data[-1:]]
    client, requests, budget = client_for(pages)
    try:
        rows = [row for page in funding_pages(client, 'xyz:NVDA', 0, int(NOW.timestamp()*1000))
                for row in page]
    finally:
        client.close()
    result = pd.DataFrame(rows).drop_duplicates(['instrument_id', 'ts'])
    assert len(result) == len(data)
    assert [r['startTime'] for r in requests] == [0, data[19]['time'], data[-1]['time']]
    assert sum(c.args[0] for c in budget.take.call_args_list) == sum(
        request_weight('fundingHistory', len(page)) for page in pages)
    assert result.kind.unique().tolist() == ['settled']
    assert result.interval_h.unique().tolist() == [1]


def test_candles_recorded_and_window_cap_budget():
    data = fixture('candles_xyzSP500_1d')
    client, requests, budget = client_for([data + [data[-1]], []])
    try:
        rows = [row for page in candle_pages(client, 'xyz:SP500', '1d', 0,
                                             int(NOW.timestamp()*1000)) for row in page]
    finally:
        client.close()
    assert len(rows) == len(data)
    assert len(requests) == 2
    for request in requests:
        req = request['req']
        assert req['endTime'] - req['startTime'] < 5000 * 86_400_000
    assert requests[1]['req']['endTime'] == requests[0]['req']['startTime'] - 1
    assert sum(c.args[0] for c in budget.take.call_args_list) == 40 + 5
    assert rows[0]['close'] == float(data[0]['c'])


def test_backfill_resume_and_partial_failure():
    data = fixture('fundingHistory_xyzNVDA')
    paths = data_paths()
    client, requests, _ = client_for([data[:20], {'bad': 'page'}])
    try:
        assert backfill(paths, NOW, kind='funding', coins=['xyz:NVDA'], hl=client,
                        emit=lambda _: None) == 3
    finally:
        client.close()
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM funding').fetchone()[0] == 20
        assert conn.execute('SELECT count(*) FROM quality_events').fetchone()[0] == 1
    client, requests, _ = client_for([data[19:], data[-1:]])
    try:
        assert backfill(paths, NOW, kind='funding', coins=['xyz:NVDA'], hl=client,
                        emit=lambda _: None) == 0
    finally:
        client.close()
    assert requests[0]['startTime'] == data[19]['time']
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM funding').fetchone()[0] == len(data)
        assert conn.execute('SELECT DISTINCT writer, kind, interval_h FROM funding').fetchall() == [('cdash', 'settled', 1)]


@pytest.mark.parametrize('interval', ['1h', '1d'])
def test_candle_backfill_storage(interval):
    paths = data_paths()
    step = pd.Timedelta(hours=1) if interval == '1h' else pd.Timedelta(days=1)
    start = int((NOW-step).timestamp()*1000)
    row = dict(fixture('candles_xyzSP500_1d')[0], t=start, T=int(NOW.timestamp()*1000)-1,
               i=interval)
    client, requests, _ = client_for([[row], []])
    try:
        assert backfill(paths, NOW, kind='candles', interval=interval, coins=['xyz:SP500'],
                        hl=client, emit=lambda _: None) == 0
    finally:
        client.close()
    assert len(requests) == (1 if interval == '1h' else 2)
    with market.connect(paths) as conn:
        assert conn.execute('SELECT interval, writer, source FROM candles').fetchall() == [
            (interval, 'cdash', 'hyperliquid:candleSnapshot')]


def test_reject_wrong_coin_and_future_funding():
    data = fixture('fundingHistory_xyzNVDA')
    for row in [dict(data[0], coin='BTC'), dict(data[0], time=int(NOW.timestamp()*1000)+1)]:
        client, _, _ = client_for([[row]])
        try:
            with pytest.raises(ValueError):
                list(funding_pages(client, 'xyz:NVDA', 0, int(NOW.timestamp()*1000)))
        finally:
            client.close()


def test_candle_pages_cover_more_than_one_full_window():
    row = fixture('candles_xyzSP500_1d')[0]
    end = int(NOW.timestamp()*1000)
    step = 86_400_000
    recent = dict(row, t=end-step, T=end-1)
    older = dict(row, t=end-5001*step, T=end-5000*step-1)
    client, requests, budget = client_for([[recent], [older], []])
    try:
        pages = list(candle_pages(client, 'xyz:SP500', '1d', 0, end))
    finally:
        client.close()
    assert len(pages) == 2 and len(requests) == 3
    assert pages[1][0]['ts'] < pages[0][0]['ts']
    assert sum(c.args[0] for c in budget.take.call_args_list) == 62


def test_backfill_main_venue_and_discovery_date_does_not_truncate():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        conn.execute("INSERT INTO instruments (instrument_id, venue, listed_at) VALUES ('hl:BTC', 'hl', ?)", [NOW])
    data = fixture('fundingHistory_xyzNVDA')
    data = [dict(row, coin='BTC') for row in data]
    client, requests, _ = client_for([data, data[-1:]])
    try:
        assert backfill(paths, NOW, kind='funding', coins=['BTC'], days=10,
                        hl=client, emit=lambda _: None) == 0
    finally:
        client.close()
    assert requests[0]['coin'] == 'BTC'
    assert requests[0]['startTime'] == int((NOW-pd.Timedelta(days=10)).timestamp()*1000)


def test_cli_backfill_options(monkeypatch):
    from typer.testing import CliRunner

    from cdash.cli import app

    call = MagicMock(return_value=0)
    monkeypatch.setattr('cdash.pipeline.backfill.backfill', call)
    runner = CliRunner()
    assert runner.invoke(app, ['backfill', 'hl-funding', '--days', '7', '--coins', 'BTC',
                               '--coins', 'xyz:NVDA']).exit_code == 0
    assert call.call_args.kwargs['coins'] == ['BTC', 'xyz:NVDA']
    assert runner.invoke(app, ['backfill', 'hl-candles', '--interval', '1d']).exit_code == 0
    assert call.call_args.kwargs['interval'] == '1d'
    assert runner.invoke(app, ['backfill', 'hl-candles', '--interval', '5m']).exit_code == 2
    assert runner.invoke(app, ['backfill', 'hl-funding', '--days', '0']).exit_code == 2
