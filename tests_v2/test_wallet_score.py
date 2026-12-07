"""Offline scoring acceptance checks; no API transport other than MockTransport."""
import copy
import json

import httpx
import pandas as pd
import pytest

from cdash.ops.budget import Budget
from cdash.paths import data_paths
from cdash.sources.hyperliquid import Hyperliquid
from cdash.store import app_db, market
from cdash.wallets.score import (
    PacedBudget,
    classify,
    estimate_weight,
    load_config,
    persistence,
    pool,
    rank,
    score,
    screen,
    select_sets,
)
from tests_v2.test_wallet_math import BudgetSpy, fill

NOW = pd.Timestamp('2026-12-07T01:00Z')


def setup():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
    with app_db.connect(paths, write=True):
        pass
    return paths


def candidate(paths, address='0xstream', day=None):
    with market.write_session(paths, 'test') as conn:
        conn.execute('''INSERT INTO wallet_activity (date,address,instrument_id,notional_usd,last_ts)
            VALUES (?, ?, 'hl:BTC', 30000, ?)''', [day or NOW.date(), address, day or NOW])


def row(address='a', segment='crypto', **changes):
    result = dict(address=address, segment=segment, **{'class': 'directional'},
                  underwater=False, venue_count=1, metrics=dict(
                      realized_pnl=10000, trips_closed=12, maker_share=.1, active_days=12,
                      pnl=10000, market_adjusted_sharpe=2, profitable_day_share=.6,
                      profit_factor=4, best_trip_share=.2, max_drawdown=1000,
                      median_holding_hours=3))
    result['metrics'].update(changes)
    return result


def test_pool_stream_only_leaderboard_pins_and_future():
    paths = setup()
    candidate(paths)
    candidate(paths, 'future', NOW + pd.Timedelta(days=1))
    with market.write_session(paths, 'test') as conn:
        conn.execute('''INSERT INTO leaderboard_daily(date,address,account_value,windows,observed_at)
            VALUES (?, 'leader', 12000, ?, ?)''',
            [NOW.date(), json.dumps({'month': {'pnl': 500, 'roi': .1}}), NOW])
        assert pool(conn, {'pin'}, now=NOW, config=load_config()) == {
            '0xstream': 'stream', 'leader': 'leaderboard', 'pin': 'pinned'}


def test_order_screen_and_classes():
    cfg = load_config()
    rows = [fill(i, time=NOW.value // 1000000, twap=10) for i in range(300)]
    assert not screen(rows, now=NOW, config=cfg)
    assert screen([{**r, 'twapId': None} for r in rows], now=NOW, config=cfg)
    assert screen([{**r, 'crossed': False} for r in rows], now=NOW, config=cfg)
    m = dict(trips_closed=12, market_adjusted_pnl=5)
    ps = [dict(instrument=str(i), notional_usd=100, size=1) for i in range(5)]
    assert classify('a', 'user', False, ps, m, cfg) == 'hedger'
    assert classify('a', 'vault', True, ps, m, cfg) == 'vault'
    assert classify('a', 'user', True, ps, m, cfg) == 'mm_hft'
    assert classify('a', 'user', False, [], m, cfg) == 'directional'


def test_rankings_hold_and_pins():
    cfg = load_config()
    rows = [row('best'), row('short', median_holding_hours=1), row('pin', pnl=-1),
            row('mm'), row('underwater')]
    rows[-2]['class'] = 'mm_hft'
    rows[-1]['underwater'] = True
    rank(rows, cfg)
    assert rows[0]['quality_rank'] == 1
    assert rows[2]['quality_rank'] is None
    assert rows[3]['tradytics_rank'] is None
    assert rows[4]['quality_rank'] is None
    select_sets(rows, {'pin'}, {}, now=NOW, config=cfg, market_venues=1)
    assert {r['address'] for r in rows if r['followed']} == {'best', 'pin'}


def test_cohort_stable_disjoint_and_budget_shrink():
    cfg = load_config()
    rows = [row(str(i), pnl=-1) for i in range(40)]
    rank(rows, cfg)
    select_sets(rows, {'0'}, None, now=NOW, config=cfg, market_venues=1)
    first = {r['address'] for r in rows if r['control']}
    second = copy.deepcopy(rows)
    select_sets(second, {'0'}, {'crypto': first}, now=NOW + pd.Timedelta(days=3),
                config=cfg, market_venues=1)
    assert {r['address'] for r in second if r['control']} == first
    assert not any(r['followed'] and r['control'] for r in rows)
    assert estimate_weight(rows, 1, cfg) <= 800
    rows = [row(str(i)) for i in range(50)]
    for r in rows:
        r['venue_count'] = 50
    rank(rows, cfg)
    assert select_sets(rows, set(), {}, now=NOW, config=cfg, market_venues=11) > 0
    assert estimate_weight(rows, 11, cfg) <= 800


def client_for(calls):
    def handle(request):
        data = json.loads(request.content)
        calls.append(data)
        kind = data['type']
        if kind in {'userFills', 'userFillsByTime'}:
            payload = [fill(1, time=(NOW - pd.Timedelta(days=2)).value // 1000000),
                       fill(2, time=(NOW - pd.Timedelta(days=1)).value // 1000000,
                            start=1, side='A', pnl=100)]
        elif kind == 'userFunding':
            payload = []
        elif kind == 'userRole':
            payload = {'role': 'user'}
        else:
            payload = {'assetPositions': [], 'marginSummary': {'accountValue': '15000'}}
        return httpx.Response(200, json=payload)
    return Hyperliquid(BudgetSpy(), transport=httpx.MockTransport(handle))


def test_scoring_resume_incremental_role_and_persistence():
    paths = setup()
    candidate(paths)
    calls = []
    with_client = client_for(calls)
    assert score(paths, now=NOW, client=with_client) == 0
    count = len(calls)
    assert score(paths, now=NOW, client=with_client) == 0
    assert len(calls) == count
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM wallet_trips').fetchone()[0] == 1
        assert conn.execute('SELECT role FROM wallets').fetchone()[0] == 'user'
        assert conn.execute('SELECT count(*) FROM wallet_scores').fetchone()[0] == 1
    assert score(paths, now=NOW + pd.Timedelta(days=1), client=with_client) == 0
    assert sum(c['type'] == 'userRole' for c in calls) == 1
    assert calls[count]['type'] == 'userFillsByTime'
    assert calls[count]['startTime'] == (NOW - pd.Timedelta(days=1)).value // 1000000
    with_client.close()


def test_limit_continues_and_failure_is_visible():
    paths = setup()
    for address in ['a', 'b', 'c']:
        candidate(paths, address)
    client = client_for([])
    for expected in [1, 2, 3]:
        assert score(paths, now=NOW, client=client, limit=1) == 0
        with market.connect(paths) as conn:
            assert conn.execute('SELECT count(*) FROM wallet_score_progress').fetchone()[0] == expected
    client.close()
    candidate(paths, 'd')
    client = Hyperliquid(BudgetSpy(), transport=httpx.MockTransport(
        lambda r: httpx.Response(400)))
    assert score(paths, now=NOW, client=client) == 3
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM quality_events').fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM wallet_score_progress WHERE address='d'").fetchone()[0] == 0
    client.close()


def test_persistence_week_and_calendar_month():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        for day, names in [('2026-11-07', ['a', 'b']), ('2026-11-14', ['a', 'c']),
                           ('2026-12-07', ['b', 'd'])]:
            for name in names:
                conn.execute('''INSERT INTO wallet_scores(date,address,segment,quality_rank,as_of)
                    VALUES (?, ?, 'crypto', 1, ?)''', [day, name, pd.Timestamp(day + 'T01:00Z')])
        persistence(conn, NOW)
        assert conn.execute("SELECT week_share,month_share FROM wallet_rank_persistence WHERE date='2026-11-07' AND segment='crypto'").fetchone() == (.5, .5)


def test_pace_and_config_validation():
    now = [0.]
    budget = PacedBudget(BudgetSpy(), 400, clock=lambda: now[0],
                         sleep=lambda delay: now.__setitem__(0, now[0] + delay))
    for _ in range(5):
        budget.take(100)
    assert now[0] == 60
    with pytest.raises(ValueError):
        load_config().model_validate({**load_config().model_dump(), 'scoring_weight_per_minute': 801})


def test_full_scoring_produces_both_rankings_with_observed_marks():
    paths = setup()
    candidate(paths)
    start = NOW.normalize() - pd.Timedelta(days=29)
    fills = []
    for i in range(12):
        at = start + pd.Timedelta(days=i, hours=2)
        fills.extend([fill(2*i, time=at.value//1000000),
                      fill(2*i+1, time=(at+pd.Timedelta(hours=3)).value//1000000,
                           start=1, side='A', pnl=1000+i*10)])
    with market.write_session(paths, 'test') as conn:
        for i in range(32):
            day = start + pd.Timedelta(days=i-1)
            if day <= NOW:
                conn.execute('''INSERT INTO wallet_accounts VALUES (?, '0xstream', '', 20000, 0, 10000)''', [day])
                conn.execute('''INSERT INTO candles(instrument_id,interval,ts,close) VALUES ('hl:BTC','1d',?,?)''',
                             [day, 100 + i + (i % 3)])
    with market.write_session(paths, 'test') as conn:
        conn.execute("INSERT INTO market_snapshots(instrument_id,ts,mark_px) VALUES ('hl:BTC',?,131)", [NOW])
    def handle(request):
        kind = json.loads(request.content)['type']
        payload = (fills if kind == 'userFills' else [] if kind == 'userFunding' else
                   {'role': 'user'} if kind == 'userRole' else
                   {'assetPositions': [], 'marginSummary': {'accountValue': '20000'}})
        return httpx.Response(200, json=payload)
    clock = [0.]
    def sleep(delay):
        clock[0] += delay
    budget = Budget(paths, clock=lambda: clock[0], sleep=sleep)
    paced = PacedBudget(budget, 400, clock=lambda: clock[0], sleep=sleep)
    client = Hyperliquid(paced, transport=httpx.MockTransport(handle))
    assert score(paths, now=NOW, client=client) == 0
    assert budget.peak_per_minute(0) <= 800
    with market.connect(paths) as conn:
        ranks = conn.execute('SELECT quality_rank,tradytics_rank,followed FROM wallet_scores').fetchone()
        assert ranks == (1, 1, True)
        assert conn.execute('SELECT count(*) FROM wallet_daily').fetchone()[0] == 30
    assert paths.current.exists()
    client.close()


def test_historical_score_never_backdates_current_positions():
    paths = setup()
    candidate(paths)
    calls = []
    client = client_for(calls)
    assert score(paths, now=NOW, client=client, historical=True) == 3
    assert not any(c['type'] == 'clearinghouseState' for c in calls)
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM wallet_positions').fetchone()[0] == 0
    client.close()


def test_crash_after_batch_commit_resumes_without_refetch(monkeypatch):
    import cdash.wallets.score as module
    paths = setup()
    candidate(paths)
    client = client_for([])
    original = module.commit_batch
    def crash(*args):
        original(*args)
        raise RuntimeError('Synthetic crash after commit')
    monkeypatch.setattr(module, 'commit_batch', crash)
    with pytest.raises(RuntimeError):
        score(paths, now=NOW, client=client)
    monkeypatch.setattr(module, 'commit_batch', original)
    client.close()
    calls = []
    client = client_for(calls)
    assert score(paths, now=NOW, client=client) == 0
    assert calls == []
    client.close()


def test_recorded_screen_fetches_outside_write_lock():
    from pathlib import Path

    from cdash.ops.locks import FileLock
    paths = setup()
    candidate(paths)
    fixtures = Path(__file__).parent / 'fixtures/hl'
    fills = json.loads((fixtures / 'userFillsByTime_sample.json').read_text())
    observed = pd.Timestamp(max(r['time'] for r in fills), unit='ms', tz='UTC')
    calls = []
    def handle(request):
        # Would fail immediately if the scoring job held the writer lock across HTTP.
        with FileLock(paths.db_lock, shared=True).acquire(0):
            pass
        data = json.loads(request.content)
        kind = data['type']
        calls.append(kind)
        if kind == 'userRole':
            payload = {'role': 'user'}
        elif kind == 'clearinghouseState':
            filename = 'clearinghouseState_xyz_sample.json' if data['dex'] else 'clearinghouseState_main_sample.json'
            payload = json.loads((fixtures / filename).read_text())
        elif kind == 'userFills':
            payload = fills
        else:
            payload = []
        return httpx.Response(200, json=payload)
    client = Hyperliquid(BudgetSpy(), transport=httpx.MockTransport(handle))
    # Seed discovery for the fixture's observation date rather than relabel its fills.
    with market.write_session(paths, 'test') as conn:
        conn.execute('UPDATE wallet_activity SET date=?,last_ts=?', [observed.date(), observed])
    assert score(paths, now=observed, client=client) in {0, 3}
    assert 'userFills' in calls and 'clearinghouseState' in calls
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM wallet_scores').fetchone()[0] > 0
    client.close()


def test_early_exit_for_order_hft_and_durable_role_ttl():
    paths = setup()
    candidate(paths)
    calls = []
    def handle(request):
        data = json.loads(request.content)
        kind = data['type']
        calls.append(kind)
        if kind in {'userFills', 'userFillsByTime'}:
            payload = [fill(i, time=NOW.value//1000000) for i in range(2000)]
        elif kind == 'userRole':
            payload = {'role': 'vault'}
        elif kind == 'clearinghouseState':
            payload = {'assetPositions': [], 'marginSummary': {'accountValue': '10000'}}
        else:
            pytest.fail('HFT screening must exit before funding or full history')
        return httpx.Response(200, json=payload)
    client = Hyperliquid(BudgetSpy(), transport=httpx.MockTransport(handle))
    assert score(paths, now=NOW, client=client) in {0, 3}
    with market.connect(paths) as conn:
        assert conn.execute('SELECT class,role FROM wallets').fetchone() == ('vault', 'vault')
    with market.write_session(paths, 'test') as conn:
        conn.execute('UPDATE wallet_activity SET date=?,last_ts=?',
                     [(NOW+pd.Timedelta(days=30)).date(), NOW+pd.Timedelta(days=30)])
    assert score(paths, now=NOW+pd.Timedelta(days=30), client=client) in {0, 3}
    assert calls.count('userRole') == 2
    assert calls.count('userFillsByTime') == 1
    client.close()


def test_quality_percentiles_and_segment_independence():
    cfg = load_config()
    rows = [row('strong'), row('weak', market_adjusted_sharpe=.1, profitable_day_share=.1,
                              profit_factor=1, pnl=5000, best_trip_share=.9, max_drawdown=3000),
            row('equity', segment='equity_macro', realized_pnl=5000)]
    rank(rows, cfg)
    assert [r['quality_rank'] for r in rows] == [1, 2, 1]
    assert [r['tradytics_rank'] for r in rows] == [1, 2, 1]
