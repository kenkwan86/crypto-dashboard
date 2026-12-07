"""Offline fixtures and hand-computed regressions for plan 7.6."""

import json
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest

from cdash.paths import data_paths
from cdash.sources.hyperliquid import Hyperliquid, SourceFailure
from cdash.store import market
from cdash.wallets.common import milliseconds, ts
from cdash.wallets.fetch import WalletFetcher
from cdash.wallets.metrics import metrics
from cdash.wallets.pnl import daily_series
from cdash.wallets.prints import build_prints
from cdash.wallets.trips import round_trips

FIXTURES = Path(__file__).parent / 'fixtures' / 'hl'
NOW = pd.Timestamp('2026-12-07T12:00Z')
START = NOW.normalize() - pd.Timedelta(days=29)
BASE = milliseconds(START)
DAY = 86_400_000


def fill(tid, *, time=BASE, start=0, size=1, side='B', pnl=0, fee=0,
         coin='BTC', price=100, oid=None, twap=None, maker=False):
    return dict(tid=tid, time=time, startPosition=str(start), sz=str(size), side=side,
                closedPnl=str(pnl), fee=str(fee), coin=coin, px=str(price),
                oid=tid if oid is None else oid, twapId=twap, crossed=not maker)


def funding(time, amount, coin='BTC'):
    return dict(time=time, delta=dict(type='funding', coin=coin, usdc=str(amount)))


class BudgetSpy:
    def __init__(self):
        self.weights = []
        self.backoffs = []

    def take(self, weight):
        self.weights.append(weight)

    def backoff_429(self, attempt, retry_after):
        self.backoffs.append((attempt, retry_after))


def fetcher(responses, now=NOW, cache=None):
    requests = []
    responses = iter(responses)

    def handle(request):
        requests.append(json.loads(request.content))
        response = next(responses)
        return response if isinstance(response, httpx.Response) else httpx.Response(200, json=response)

    budget = BudgetSpy()
    client = Hyperliquid(budget, transport=httpx.MockTransport(handle))
    return WalletFetcher(client, now=now, role_cache=cache), requests, budget


@pytest.mark.parametrize('is_funding,limit', [(False, 2000), (True, 500)])
def test_inclusive_paging_same_millisecond_no_loss_or_duplicates(is_funding, limit):
    if is_funding:
        page = [funding(BASE + i, 1, str(i)) for i in range(limit)]
        extra = funding(BASE + limit - 1, 2, 'extra')
    else:
        page = [fill(i, time=BASE + i) for i in range(limit)]
        extra = fill(limit, time=BASE + limit - 1)
    api, requests, budget = fetcher([page, [page[-1], extra]])
    method = api.funding_since if is_funding else api.fills_since
    result = method('0xstream', BASE)
    assert len(result.rows) == limit + 1
    assert result.complete
    assert requests[1]['startTime'] == page[-1]['time']  # regression: never last+1
    assert budget.weights == [20, limit // 20, 20, 1]
    api.client.close()


def test_fill_ceiling_includes_spot_count():
    pages = [[fill(i, time=BASE + i, coin='@1' if i == 0 else 'BTC')
              for i in range(n * 2000, (n + 1) * 2000)] for n in range(5)]
    api, _, _ = fetcher(pages)
    result = api.fills_since('a', BASE)
    assert result.ceiling_hit and not result.complete
    assert len(result.rows) == 9999 and result.spot_count == 1
    api.client.close()


def test_unpageable_millisecond_is_visible_hole():
    page = [fill(i) for i in range(2000)]
    api, requests, _ = fetcher([page, page])
    result = api.fills_since('a', BASE)
    assert result.paging_stalled and not result.complete
    assert len(requests) == 2 and len(result.rows) == 2000
    api.client.close()


def test_recorded_wallet_responses_and_venue_account_values():
    fills = json.loads((FIXTURES / 'userFillsByTime_sample.json').read_text())
    funds = json.loads((FIXTURES / 'userFunding_sample.json').read_text())
    main = json.loads((FIXTURES / 'clearinghouseState_main_sample.json').read_text())
    xyz = json.loads((FIXTURES / 'clearinghouseState_xyz_sample.json').read_text())
    assert len(fills) == 2000 and len(funds) == 500
    api, _, budget = fetcher([fills, [], funds, [], main, xyz])
    result = api.fills_since('a', 0)
    assert len(result.rows) + result.spot_count == len({r['tid'] for r in fills})
    assert all(not r['coin'].startswith('@') for r in result.rows)
    assert len(api.funding_since('a', 0).rows) == 500
    a, b = api.positions('a', ''), api.positions('a', 'xyz')
    assert a['account_value'] == float(main['marginSummary']['accountValue'])
    assert b['account_value'] == float(xyz['marginSummary']['accountValue'])
    assert a['account_value'] != b['account_value']
    assert all(p['instrument'].startswith('hl:xyz:') for p in b['positions'])
    assert budget.weights[-2:] == [2, 2]
    api.client.close()


def test_roles_cached_monthly_and_retry_uses_shared_budget():
    cache = {}
    api, requests, budget = fetcher([httpx.Response(429), {'role': 'subAccount',
                                  'data': {'master': '0xparent'}}, {'role': 'vault'}], cache=cache)
    assert api.role('ABC')['master'] == '0xparent'
    api.now += pd.Timedelta(days=29)
    assert api.role('abc')['role'] == 'subAccount'
    assert len(requests) == 2
    api.now += pd.Timedelta(days=1)
    assert api.role('abc')['role'] == 'vault'
    assert budget.weights == [60, 60, 60] and budget.backoffs == [(0, 0.)]
    api.client.close()


def test_bad_response_fails_without_replacing_role_cache():
    api, _, _ = fetcher([{'role': 'unknown'}, {'wrong': 1}])
    with pytest.raises(SourceFailure):
        api.role('a')
    assert api.role_cache == {}
    with pytest.raises(SourceFailure):
        api.fills_since('a', BASE)
    api.client.close()


def test_trips_flip_partial_vwap_fee_funding_and_spot():
    fixture = json.loads((FIXTURES / 'wallet_edge_cases_synthetic.json').read_text())
    rows = fixture['fills']
    trips = round_trips('a', rows[::-1] + rows, fixture['funding'], now=NOW)
    long, short, partial = trips
    assert (long['entry_vwap'], long['exit_vwap'], long['max_size']) == (100, 110, 2)
    assert (long['fees'], short['fees']) == (4, 2)
    assert (long['realized_pnl'], short['realized_pnl']) == (20, 20)
    assert long['close_ts'] == short['open_ts']
    assert (long['funding'], short['funding']) == (0, -2)
    assert short['entry_vwap'] == 110 and short['side'] == 'short'
    assert long['holding_hours'] == short['holding_hours'] == 24
    assert partial['partial'] and partial['entry_vwap'] is None
    daily = series(rows)
    m = metrics(trips, daily, rows, now=NOW, segment='crypto')
    assert m['win_rate'] == 1 and m['profit_factor'] == 10
    assert m['trips_closed'] == 2
    m = metrics(trips, series(rows, segment='equity_macro'), rows, now=NOW, segment='equity_macro')
    assert m['win_rate'] is None and m['profit_factor'] is None
    assert m['median_holding_hours'] is None


def test_trips_position_gap_is_not_a_fabricated_trip():
    rows = [fill(1, size=2),
            fill(2, time=BASE + DAY, start=2, side='A', pnl=100),
            fill(3, time=BASE + 3 * DAY, start=3, size=3, side='A', pnl=-10)]
    trips = round_trips('a', rows, now=NOW)
    gap, partial = trips
    assert trips.gaps == {'hl:BTC': 1}
    assert gap['coverage_gap'] and not gap['partial']
    assert gap['close_ts'] == ts(BASE + DAY)
    assert gap['realized_pnl'] == 100 and gap['holding_hours'] is None
    assert partial['partial'] and not partial['coverage_gap']
    assert partial['open_ts'] == partial['close_ts'] == ts(BASE + 3 * DAY)
    assert partial['realized_pnl'] == -10 and partial['entry_vwap'] is None
    result = metrics(trips, series(rows), rows, now=NOW, segment='crypto')
    assert result['trips_closed'] == 0
    assert result['win_rate'] is result['profit_factor'] is None
    assert result['median_holding_hours'] is result['best_trip_share'] is None

    # A later complete trip still contributes, without losing observed daily PnL.
    rows += [fill(4, time=BASE + 4 * DAY),
             fill(5, time=BASE + 5 * DAY, start=1, side='A', pnl=-5)]
    result = metrics(round_trips('a', rows, now=NOW), series(rows), rows,
                     now=NOW, segment='crypto')
    assert result['trips_closed'] == 1 and result['win_rate'] == 0
    assert result['profit_factor'] == 0 and result['median_holding_hours'] == 24
    assert result['pnl'] == 85


def test_gap_counts_per_instrument_and_partial_restart_from_flat():
    rows = [fill(1), fill(2, time=BASE + DAY),
            fill(3, time=BASE + 2 * DAY, start=4),
            fill(4, coin='ETH'), fill(5, coin='ETH', time=BASE + DAY, start=3)]
    trips = round_trips('a', rows[::-1] + rows, now=NOW)
    assert trips.gaps == {'hl:BTC': 2, 'hl:ETH': 1}
    btc = [t for t in trips if t['instrument'] == 'hl:BTC']
    assert len(btc) == 3
    assert btc[1]['partial'] and btc[1]['coverage_gap']
    assert btc[2]['partial'] and btc[2]['close_ts'] is None
    assert round_trips('a', [], now=NOW).gaps == {}


def test_gap_after_completed_trip_preserves_the_completed_trip():
    rows = [fill(1), fill(2, time=BASE + DAY, start=1, side='A', pnl=10),
            fill(3, time=BASE + 2 * DAY, start=3, size=4, side='A'),
            fill(4, time=BASE + 3 * DAY, start=-1, side='B', pnl=5)]
    trips = round_trips('a', rows, now=NOW)
    complete, partial, flipped = trips
    assert trips.gaps == {'hl:BTC': 1}
    assert not complete['coverage_gap'] and not complete['partial']
    assert partial['partial'] and not partial['coverage_gap']
    assert not flipped['partial'] and not flipped['coverage_gap']
    assert flipped['holding_hours'] == 24


def series(rows=(), funds=(), **kwargs):
    defaults = dict(start=START, now=NOW, segment='crypto', end_unrealized=0, account_value=1000)
    return daily_series('a', rows, funds, **(defaults | kwargs))


def test_daily_padding_realized_funding_marks_segments_and_asof():
    rows = [fill(1, pnl=20, fee=1), fill(2, coin='xyz:NVDA', pnl=100),
            fill(3, coin='@2', pnl=900), fill(4, time=milliseconds(NOW) + 1, pnl=999)]
    daily = series(rows + rows, [funding(BASE, -2)] * 2,
                   start_unrealized=10, end_unrealized=-30)
    assert len(daily) == 30
    assert daily.realized_pnl.sum() == 19
    assert daily.funding_pnl.sum() == -2
    assert daily.unrealized_pnl.sum() == -40
    assert daily.pnl.sum() == -23  # regression: not realized-only
    assert daily.pnl.iloc[1:-1].eq(0).all()
    assert not daily.daily_marks_complete.any()
    assert not daily.start_unrealized_missing.any()
    assert daily.account_value.iloc[:-1].isna().all()
    assert series(rows, segment='equity_macro').pnl.sum() == 100
    assert series().start_unrealized_missing.all()


@pytest.mark.parametrize('start,size,side,expected', [
    (0, 2, 'B', 'open'), (2, 2, 'B', 'add'), (3, 2, 'A', 'trim'),
    (2, 2, 'A', 'close'), (1, 2, 'A', 'flip'), (-1, 2, 'B', 'flip'),
    (-3, 2, 'B', 'trim'), (-2, 2, 'A', 'add')])
def test_print_labels_and_twap_grouping(start, size, side, expected):
    rows = [fill(1, start=start, size=size / 2, side=side, twap=0),
            fill(2, time=BASE + 1, start=start + size / 2 * (1 if side == 'B' else -1),
                 size=size / 2, side=side, twap=0, price=200)]
    result = build_prints('a', rows + rows, now=NOW)
    assert len(result) == 1
    assert result[0]['print_id'] == 'twap:0'
    assert result[0]['label'] == expected
    assert result[0]['size'] == size and result[0]['avg_px'] == 150


def test_print_first_seen_preserved_by_real_store_upsert():
    paths = data_paths()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        rows = [fill(1, oid=42)]
        for when, batch in [(NOW, rows), (NOW + pd.Timedelta(hours=1), rows + [
            fill(2, oid=42, start=1, time=BASE + 1)])]:
            frame = pd.DataFrame(build_prints('a', batch, now=when))
            # The step 4a migration adds richer fields. Core columns work already.
            columns = [r[1] for r in conn.execute("PRAGMA table_info('prints')").fetchall()]
            market.upsert(conn, 'prints', frame[[c for c in frame if c in columns]], ['address', 'print_id'])
        observed, size = conn.execute('SELECT first_seen_at, size FROM prints').fetchone()
        assert observed == NOW and size == 2


def test_stream_only_wallet_needs_no_leaderboard_and_orders_not_fills():
    rows = [fill(i, twap=12, oid=i, maker=(i == 0), size=10 if i == 0 else 1)
            for i in range(300)]
    daily = series(rows)
    m = metrics([], daily, rows, now=NOW, segment='crypto')
    assert m['distinct_orders_per_active_day'] == 1  # TWAP, not 300 raw fills
    assert m['active_days'] == 1
    assert m['maker_share'] == pytest.approx(10 / 309)
    assert m['twap_share'] == 1
    assert m['sharpe'] is None and m['profitable_day_share'] is None


def test_padded_sharpe_beta_drawdown_underwater_hand_computed():
    rows = [fill(i, time=BASE + DAY * i, pnl=10, oid=i) for i in range(10)]
    daily = series(rows, end_unrealized=-50,
                   daily_marks={d.date(): 0 for d in pd.date_range(START, NOW, freq='D')})
    returns = {d: (.01 if i < 10 else 0) for i, d in enumerate(daily.date)}
    m = metrics([], daily, rows, now=NOW, segment='crypto', benchmark=returns,
                average_exposure=1000, end_unrealized=-50, account_value=1000)
    expected = np.r_[np.full(10, 10.), np.zeros(19), -50.]
    assert m['pnl'] == 50 and m['max_drawdown'] == 50
    assert m['sharpe'] == pytest.approx(expected.mean() / expected.std(ddof=1) * np.sqrt(365))
    assert m['profitable_day_share'] == pytest.approx(10 / 30)
    assert m['beta'] == pytest.approx(1.25)
    assert m['market_adjusted_pnl'] == pytest.approx(50 - 1.25 * (1.01**10 - 1) * 1000)
    assert m['underwater'] and m['daily_marks_complete']
    assert m['distinct_orders_per_active_day'] == 1
    del returns[daily.date.iloc[0]]
    assert metrics([], daily, rows, now=NOW, segment='crypto', benchmark=returns,
                   average_exposure=1000)['beta'] is None


def test_initial_loss_drawdown_and_nonpositive_gain_underwater():
    daily = series([fill(1, pnl=-100)], end_unrealized=-101)
    m = metrics([], daily, [], now=NOW, segment='crypto', end_unrealized=-101, account_value=1000)
    assert m['max_drawdown'] == 201 and m['underwater']
    with pytest.raises(ValueError, match='calendar'):
        metrics([], daily.iloc[[0, -1]], [], now=NOW, segment='crypto')


def test_future_fills_excluded_from_trips_and_prints():
    rows = [fill(1), fill(2, time=milliseconds(NOW) + 1, start=1, side='A')]
    assert round_trips('a', rows, now=NOW)[0]['close_ts'] is None
    assert len(build_prints('a', rows, now=NOW)) == 1
    assert ts(BASE) == START


def test_historical_trips_do_not_enter_current_window_metrics():
    rows = [fill(1, time=BASE - 2 * DAY),
            fill(2, time=BASE - DAY, start=1, side='A', pnl=100)]
    trips = round_trips('a', rows, now=NOW)
    result = metrics(trips, series(), rows, now=NOW, segment='crypto')
    assert result['trips_closed'] == 0 and result['win_rate'] is None


def test_win_loss_profit_factor_best_trip_and_holding_hand_computed():
    rows = [fill(1), fill(2, time=BASE + DAY, start=1, side='A', pnl=30),
            fill(3, time=BASE + 2 * DAY),
            fill(4, time=BASE + 4 * DAY, start=1, side='A', pnl=-10),
            fill(5, time=BASE + 5 * DAY),
            fill(6, time=BASE + 8 * DAY, start=1, side='A', pnl=10)]
    result = metrics(round_trips('a', rows, now=NOW), series(rows), rows,
                     now=NOW, segment='crypto')
    assert result['win_rate'] == pytest.approx(2 / 3)
    assert result['profit_factor'] == 4
    assert result['best_trip_share'] == .75
    assert result['median_holding_hours'] == 48
    assert result['max_drawdown'] == 10
