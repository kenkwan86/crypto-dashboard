"""Synthetic API books and offline persistence, no forward prices."""

import json
from pathlib import Path

import httpx
import pandas as pd
import pytest
from typer.testing import CliRunner

from cdash.cli import app
from cdash.paths import data_paths
from cdash.setups.costs import parse_book, sample, select_markets
from cdash.sources.hyperliquid import Hyperliquid
from cdash.store import market

BOOK = json.loads((Path(__file__).parent / 'fixtures/costs/l2_book.json').read_text())
NOW = pd.to_datetime(BOOK['time'], unit='ms', utc=True)


def test_book_math():
    result = parse_book(BOOK, 'BTC', NOW)
    assert result['half_spread_bp'] == 100
    sell10 = 10000 / (100 + 100/98)
    assert result['walk_10k_bp'] == pytest.approx((101 - sell10)/200*10000)
    buy50, sell50 = 50000/(100+39900/102), 50000/(100+40100/98)
    assert result['walk_50k_bp'] == pytest.approx((buy50-sell50)/200*10000)


@pytest.mark.parametrize('kind', ['empty','crossed','unordered','nan','negative','coin','future','stale'])
def test_invalid_books(kind):
    book = json.loads(json.dumps(BOOK))
    if kind == 'empty':
        book['levels'][0] = []
    elif kind == 'crossed':
        book['levels'][0][0]['px'] = '103'
    elif kind == 'unordered':
        book['levels'][0].reverse()
    elif kind == 'nan':
        book['levels'][0][0]['sz'] = 'NaN'
    elif kind == 'negative':
        book['levels'][0][0]['sz'] = '-1'
    elif kind == 'coin':
        book['coin'] = 'ETH'
    else:
        book['time'] += 1 if kind == 'future' else -300001
    with pytest.raises(ValueError):
        parse_book(book, 'BTC', NOW)


def seed():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        for coin, asset, oi, age in [('BTC','crypto',100,0), ('ETH','crypto',50,0),
                                      ('xyz:X','equity',200,0), ('OLD','fx',500,16)]:
            conn.execute('INSERT INTO instruments (instrument_id,venue,base,asset_class,first_seen_at) VALUES (?,?,?,?,?)',
                         ['hl:'+coin, 'hl',coin,asset,NOW])
            conn.execute('INSERT INTO market_snapshots (instrument_id,ts,oi_usd) VALUES (?,?,?)',
                         ['hl:'+coin,NOW-pd.Timedelta(minutes=age),oi])
        # A future OI must not change the as-of rank.
        conn.execute('INSERT INTO market_snapshots (instrument_id,ts,oi_usd) VALUES (?,?,?)',
                     ['hl:ETH', NOW+pd.Timedelta(hours=1), 1000])
    return paths


class BudgetSpy:
    def __init__(self):
        self.weights, self.backoffs = [], []

    def take(self, weight):
        self.weights.append(weight)

    def backoff_429(self, attempt, retry_after):
        self.backoffs.append((attempt, retry_after))


def test_sampler_budget_selection_failure_and_persistence():
    paths = seed()
    with market.connect(paths) as conn:
        assert select_markets(conn, NOW, 1) == [('hl:xyz:X','equity'), ('hl:BTC','crypto_major')]
    budget, calls = BudgetSpy(), []

    def respond(request):
        body = json.loads(request.content)
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(429, headers={'Retry-After':'1'})
        if body['coin'] == 'xyz:X':
            return httpx.Response(200, json={'coin':'xyz:X','time':BOOK['time'],'levels':[[],[]]})
        return httpx.Response(200, json=BOOK)

    hl = Hyperliquid(budget, transport=httpx.MockTransport(respond))
    output = []
    try:
        assert sample(paths, NOW, markets=1, hl=hl, emit=output.append, observed_now=lambda: NOW) == 3
    finally:
        hl.close()
    assert budget.weights == [2,2,2]
    assert budget.backoffs == [(0,1)]
    assert all(x['type'] == 'l2Book' for x in calls)
    with market.connect(paths) as conn:
        assert conn.execute('SELECT instrument_id,half_spread_bp FROM cost_samples').fetchall() == [('hl:BTC',100)]
        assert conn.execute('SELECT count(*) FROM quality_events').fetchone()[0] == 1
    assert any('median=100.0000 p75=100.0000' in line for line in output)
    assert any('equity: unavailable' in line for line in output)


def test_thin_book_keeps_null_walks():
    book = json.loads(json.dumps(BOOK))
    book['levels'] = [[side[0]] for side in book['levels']]
    row = parse_book(book,'BTC',NOW)
    assert row['walk_10k_bp'] is None
    assert row['walk_50k_bp'] is None
    assert row['half_spread_bp'] == 100


def test_empty_sampler_and_cli_validation():
    paths = data_paths()
    class NoRequests:
        def request(self, *args, **kwargs):
            pytest.fail('Empty selection must not request')
    assert sample(paths, NOW, hl=NoRequests(), emit=lambda _: None) == 1
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM quality_events').fetchone()[0] == 1
    result = CliRunner().invoke(app, ['costs','sample','--markets','0'])
    assert result.exit_code == 2


def test_thin_samples_persist_nulls_and_repeated_books_are_idempotent():
    paths = seed()
    budget = BudgetSpy()

    def respond(request):
        book = json.loads(json.dumps(BOOK))
        book['coin'] = json.loads(request.content)['coin']
        book['levels'] = [[side[0]] for side in book['levels']]
        return httpx.Response(200, json=book)

    hl = Hyperliquid(budget, transport=httpx.MockTransport(respond))
    try:
        for _ in range(2):
            assert sample(paths, NOW, markets=1, hl=hl, emit=lambda _: None,
                          observed_now=lambda: NOW) == 3
    finally:
        hl.close()
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM cost_samples').fetchone()[0] == 2
        assert conn.execute('SELECT walk_10k_bp,walk_50k_bp FROM cost_samples').fetchall() == [(None,None)]*2
        assert conn.execute("SELECT count(*) FROM quality_events WHERE severity='warning'").fetchone()[0] == 4
