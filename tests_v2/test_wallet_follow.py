"""Following uses synthetic HTTP and storage, including stream misses and deferrals."""
import json
from pathlib import Path

import httpx
import pandas as pd
import pytest
from typer.testing import CliRunner

from cdash.cli import app
from cdash.ops.budget import Budget
from cdash.ops.locks import FileLock
from cdash.paths import data_paths
from cdash.sources.hyperliquid import Hyperliquid
from cdash.store import market
from cdash.wallets import aggregate, follow
from cdash.wallets.common import milliseconds
from tests_v2.test_budget import Clock
from tests_v2.test_wallet_math import BudgetSpy

NOW = pd.Timestamp('2026-12-07T12:00Z')
FIXTURE = json.loads((Path(__file__).parent / 'fixtures/hl/follow_synthetic.json').read_text())


def setup():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        for address, control in [('a', False), ('b', True)]:
            conn.execute('''INSERT INTO wallet_scores(date,address,segment,as_of,followed,control)
                VALUES (?,?,'crypto',?,?,?)''',
                [NOW.date(), address, NOW-pd.Timedelta(hours=2), not control, control])
            conn.execute('INSERT INTO wallet_follow_progress '
                         '(address,positions_at,all_venues_at,fills_at) VALUES (?,?,?,?)',
                         [address, NOW-pd.Timedelta(minutes=5), NOW, NOW-pd.Timedelta(minutes=5)])
            conn.execute('''INSERT INTO wallet_positions(ts,address,instrument,size,notional_usd)
                VALUES (?,?,'hl:BTC',1,100)''', [NOW-pd.Timedelta(minutes=5), address])
        conn.execute("INSERT INTO wallet_seen VALUES ('a',?)", [NOW])
    return paths


def client():
    requests = []
    def handle(request):
        with FileLock(data_paths().db_lock).acquire(0):
            pass
        p = json.loads(request.content)
        requests.append(p)
        if p['type'] == 'clearinghouseState':
            return httpx.Response(200, json=FIXTURE['empty_account'])
        return httpx.Response(200, json=FIXTURE['fills'])
    return Hyperliquid(BudgetSpy(), transport=httpx.MockTransport(handle)), requests


def test_scoped_positions_seen_fills_hourly_sweep_and_first_seen():
    paths = setup()
    hl, calls = client()
    try:
        result = follow.fetch(paths, NOW, hl, ['', 'xyz', 'io'])
        assert not result.errors
        assert [(p['user'], p['dex']) for p in calls if p['type'] == 'clearinghouseState'] == [('a',''),('b','')]
        assert [p['user'] for p in calls if p['type'] == 'userFillsByTime'] == ['a']
        with market.write_session(paths, 'test') as conn:
            follow.write(conn, result)
            assert conn.execute('SELECT sum(size) FROM wallet_positions WHERE ts=?', [NOW]).fetchone() == (0,)
            assert conn.execute('SELECT first_seen_at FROM prints').fetchone()[0] == NOW
        calls.clear()
        later = NOW+pd.Timedelta(minutes=5)
        result = follow.fetch(paths, later, hl, [], hourly=True)
        assert [p['user'] for p in calls] == ['b', 'a']
        assert all(p['startTime'] <= milliseconds(NOW) for p in calls)
        with market.write_session(paths, 'test') as conn:
            follow.write(conn, result)
            assert conn.execute("SELECT first_seen_at FROM prints WHERE address='a'").fetchone()[0] == NOW
    finally:
        hl.close()


def test_time_box_defers_without_losing_seen_wallet():
    paths = setup()
    hl, calls = client()
    try:
        result = follow.fetch(paths, NOW, hl, [''], deadline=100, clock=lambda: 100)
        assert 'deferred' in result.errors['wallet-follow:deferred']['message']
        assert not calls
        with market.write_session(paths, 'test') as conn:
            follow.write(conn, result)
        result = follow.fetch(paths, NOW, hl, [''])
        assert any(p.get('user') == 'a' and p['type'] == 'userFillsByTime' for p in calls)
    finally:
        hl.close()


def test_hourly_all_venues_and_failed_position_keeps_old_observation():
    paths = setup()
    hl, calls = client()
    try:
        with market.write_session(paths, 'test') as conn:
            conn.execute('UPDATE wallet_follow_progress SET all_venues_at=?', [NOW-pd.Timedelta(hours=2)])
        result = follow.fetch(paths, NOW, hl, ['', 'xyz', 'io'])
        assert len([p for p in calls if p['type'] == 'clearinghouseState']) == 6
        with market.write_session(paths, 'test') as conn:
            follow.write(conn, result)
            assert conn.execute('SELECT count(*) FROM wallet_follow_progress WHERE all_venues_at=?', [NOW]).fetchone() == (2,)
    finally:
        hl.close()


def test_aggregate_math_bands_flow_and_control_events():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        conn.execute('DELETE FROM wallet_positions')
        for address, size, entry, liq in [('a', 2, 80, 95), ('b', 10, 70, 101), ('c', -1, 110, 105)]:
            if address == 'c':
                conn.execute("INSERT INTO wallet_scores(date,address,segment,as_of,followed,control) VALUES (?,'c','crypto',?,true,false)", [NOW.date(), NOW-pd.Timedelta(hours=2)])
            for hours, scale in [(24, .25), (1, .5), (0, 1)]:
                conn.execute('''INSERT INTO wallet_positions(ts,address,instrument,size,notional_usd,entry,liquidation_price)
                    VALUES (?,?,'hl:BTC',?,?,?,?)''',
                    [NOW-pd.Timedelta(hours=hours), address, size*scale, size*scale*100, entry, liq])
            conn.execute('''INSERT INTO prints(address,print_id,instrument,first_seen_at,last_fill_ts,side,label,notional_usd)
                VALUES (?,'1','hl:BTC',?,?,'B','open',6000)''', [address, NOW, NOW])
        conn.execute("INSERT INTO market_snapshots(instrument_id,ts,mark_px) VALUES ('hl:BTC',?,100)", [NOW])
        out = aggregate.build(conn, NOW, config=dict(min_wallets=2, notional_usd=10000))
        c = out['consensus'].iloc[0]
        assert c.net_notional_usd == 100
        assert (c.long_wallets, c.short_wallets) == (1, 1)
        assert c.change_1h == 50 and c.change_24h == 75
        # Dominant (long) side only: wallet a long 2 @ 80; mark 100 -> longs +25%.
        assert c.side == 'long' and c.average_entry == 80
        assert c.side_pnl_pct == pytest.approx(.25)
        assert out['liquidation_bands'].notional_usd.sum() == 300
        assert len(out['prints_feed']) == 2
        assert out['consensus_events'].cohort.tolist() == ['followed']
        out = aggregate.build(conn, NOW+pd.Timedelta(minutes=5), config=dict(min_wallets=1, notional_usd=5000))
        assert sorted(out['consensus_events'].cohort) == ['control','followed']
        assert out['consensus_events'].first_seen_at.min() == NOW
        # Replay cannot manufacture an extra event inside the same four-hour window.
        assert len(aggregate.build(conn, NOW+pd.Timedelta(minutes=10), config=dict(min_wallets=1, notional_usd=5000))['consensus_events']) == 2


def test_bulk_cannot_starve_realtime_and_report(monkeypatch):
    clock = Clock()
    paths = data_paths()
    bulk = Budget(paths, clock=clock, sleep=clock.sleep, priority='bulk', part='score')
    realtime = Budget(paths, clock=clock, sleep=clock.sleep, part='tick')
    for minute in range(4):
        clock.now = minute*60
        assert all(bulk.take(100, wait=False) for _ in range(5))
        assert not bulk.take(1, wait=False)
        assert realtime.take(300, wait=False)
    report = realtime.report(pd.Timestamp(0, tz='UTC'))
    assert report['peak_per_minute'] == 800
    assert report['parts'] == {'score': 2000, 'tick': 1200}
    result = CliRunner().invoke(app, ['wallets', 'budget-report', '--since', '1970-01-01T00:00:00Z'])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)['peak_per_minute'] == 800


def test_hourly_reserve_and_deadline():
    clock = Clock()
    paths = data_paths()
    hourly = Budget(paths, clock=clock, sleep=clock.sleep, priority='hourly')
    assert hourly.take(650, wait=False)
    assert not hourly.take(1, wait=False)
    realtime = Budget(paths, clock=clock, sleep=clock.sleep)
    assert realtime.take(150, wait=False)
    realtime.deadline = 0
    with pytest.raises(TimeoutError):
        realtime.take(1)


def test_recent_fills_scope_venues_and_failed_checks_do_not_close_positions():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        for days, instrument in [(6, 'hl:xyz:NVDA'), (8, 'hl:io:OLD')]:
            conn.execute('INSERT INTO wallet_fills(address,tid,ts,instrument) VALUES (?,?,?,?)',
                         ['a', str(days), NOW-pd.Timedelta(days=days), instrument])
    calls = []
    def handle(request):
        p = json.loads(request.content)
        calls.append(p)
        return httpx.Response(400)
    hl = Hyperliquid(BudgetSpy(), transport=httpx.MockTransport(handle))
    try:
        result = follow.fetch(paths, NOW, hl, ['', 'xyz', 'io'])
        assert {p['dex'] for p in calls if p['type'] == 'clearinghouseState'} == {'', 'xyz'}
        assert result.degraded
        assert not result.tables.get('wallet_positions')
        with market.write_session(paths, 'test') as conn:
            follow.write(conn, result)
            assert conn.execute('SELECT sum(size) FROM wallet_positions').fetchone() == (2,)
    finally:
        hl.close()


def test_first_seen_not_fill_time_drives_events_and_future_is_excluded():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        # A fill that occurred recently but was observed before the ranking is ineligible.
        conn.execute('''INSERT INTO prints(address,print_id,instrument,first_seen_at,last_fill_ts,
            side,label,notional_usd) VALUES ('a','old','hl:BTC',?,?,'B','open',9000)''',
                     [NOW-pd.Timedelta(hours=3), NOW])
        conn.execute('''INSERT INTO prints(address,print_id,instrument,first_seen_at,last_fill_ts,
            side,label,notional_usd) VALUES ('a','future','hl:BTC',?,?,'B','open',9000)''',
                     [NOW+pd.Timedelta(minutes=5), NOW])
        assert aggregate.build(conn, NOW, config=dict(min_wallets=1, notional_usd=5000))['consensus_events'].empty
        out = aggregate.build(conn, NOW+pd.Timedelta(minutes=5), config=dict(min_wallets=1, notional_usd=5000))
        assert len(out['consensus_events']) == 1
        assert out['consensus_events'].first_seen_at.iloc[0] == NOW+pd.Timedelta(minutes=5)


def test_flow_comes_from_stream_not_followed_fills():
    """Flow moved to ranked-wallet stream activity (tests_v2/test_wallet_rank.py); fills alone add none."""
    paths = setup()
    hl, _ = client()
    try:
        result = follow.fetch(paths, NOW, hl, [], hourly=True)
        with market.write_session(paths, 'test') as conn:
            follow.write(conn, result)
            out = aggregate.build(conn, NOW)
            assert out['flow'].empty
            assert {'net_usd', 'wallet_addresses'} <= set(out['flow'].columns)
    finally:
        hl.close()


def test_tick_previews_spool_follows_and_logs_each_part():
    from cdash.pipeline.tick import tick
    from tests_v2.test_hyperliquid import handler, make_client

    paths = setup()
    with market.write_session(paths, 'test') as conn:
        conn.execute('DELETE FROM wallet_seen')
    pd.DataFrame([dict(ts=NOW, address='a', instrument_id='hl:BTC', side='buy',
                       notional_usd=6000., trades=1)]).to_parquet(paths.wallet_trades/'pending.parquet')
    requests = []
    def handle(request):
        p = json.loads(request.content)
        requests.append(p)
        if p['type'] == 'userFillsByTime':
            with FileLock(paths.db_lock).acquire(0):
                pass
            return httpx.Response(200, json=FIXTURE['fills'])
        if p['type'] == 'clearinghouseState':
            return httpx.Response(200, json=FIXTURE['empty_account'])
        return handler(request)
    hl, _ = make_client(handle)
    try:
        assert tick(paths, NOW, client=hl) == 0
        assert [p['user'] for p in requests if p['type'] == 'userFillsByTime'] == ['a']
        assert not (paths.wallet_trades/'pending.parquet').exists()
        with market.connect(paths) as conn:
            assert conn.execute('SELECT count(*) FROM prints').fetchone() == (1,)
            stages = json.loads(conn.execute("SELECT stages FROM runs WHERE job='tick'").fetchone()[0])
            assert stages['budget']['market_weight'] > 0
            assert stages['budget']['wallet_weight'] > 0
        report = hl.budget.report(pd.Timestamp('2026-12-07T00:00Z'))
        assert set(report['parts']) == {'tick-market', 'tick-wallet-follow'}
        assert report['peak_per_minute'] <= 800
    finally:
        hl.close()


def test_collect_sweeps_without_universe_and_writes_prints():
    from cdash.pipeline.collect import collect

    paths = setup()
    hl, calls = client()
    try:
        assert collect(paths, NOW, hl=hl) == 3  # The missing universe remains visible.
        assert sorted(p['user'] for p in calls) == ['a','b']
        with market.connect(paths) as conn:
            assert conn.execute('SELECT count(*) FROM prints').fetchone() == (2,)
    finally:
        hl.close()


def test_partial_tick_defers_tail_and_oldest_wallet_resumes_first():
    paths = setup()
    clock = Clock()
    calls = []
    def handle(request):
        p = json.loads(request.content)
        calls.append(p['user'])
        clock.now += 50
        return httpx.Response(200, json=FIXTURE[
            'empty_account' if p['type'] == 'clearinghouseState' else 'fills'])
    hl = Hyperliquid(BudgetSpy(), transport=httpx.MockTransport(handle))
    try:
        result = follow.fetch(paths, NOW, hl, [''], deadline=100, clock=clock)
        assert calls == ['a', 'a']
        assert 'wallet-follow:deferred' in result.errors
        with market.write_session(paths, 'test') as conn:
            follow.write(conn, result)
        calls.clear()
        follow.fetch(paths, NOW+pd.Timedelta(minutes=5), hl, [''])
        assert calls[0] == 'b'
    finally:
        hl.close()


def test_liquidation_band_includes_both_ten_percent_boundaries():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        conn.execute("UPDATE wallet_positions SET liquidation_price=90 WHERE address='a'")
        conn.execute("UPDATE wallet_scores SET quality_rank=1 WHERE address='b'")
        conn.execute("UPDATE wallet_positions SET liquidation_price=110 WHERE address='b'")
        conn.execute("INSERT INTO market_snapshots(instrument_id,ts,mark_px) VALUES ('hl:BTC',?,100)", [NOW])
        bands = aggregate.build(conn, NOW)['liquidation_bands']
        assert bands.band_lower_pct.tolist() == [-10, 9]
        assert bands.band_upper_pct.tolist() == [-9, 10]
        assert bands.notional_usd.tolist() == [100, 100]


def test_backfilled_prints_cannot_create_out_of_sample_events():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        conn.execute('''INSERT INTO prints(address,print_id,instrument,first_seen_at,last_fill_ts,
            side,label,notional_usd) VALUES ('a','backfill','hl:BTC',?,?,'B','open',9000)''',
                     [NOW, NOW-pd.Timedelta(days=1)])
        out = aggregate.build(conn, NOW, config=dict(min_wallets=1, notional_usd=5000))
        assert len(out['prints_feed']) == 1
        assert out['consensus_events'].empty


def test_future_stream_activity_does_not_trigger_fills():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        conn.execute('UPDATE wallet_seen SET last_trade_ts=?', [NOW+pd.Timedelta(minutes=5)])
    hl, calls = client()
    try:
        follow.fetch(paths, NOW, hl, [''])
        assert all(p['type'] != 'userFillsByTime' for p in calls)
    finally:
        hl.close()


def test_failed_first_all_venue_sweep_retries_next_tick():
    import hashlib

    paths = setup()
    phase = int(hashlib.sha256(b'a').hexdigest()[:8], 16) % 12
    due = NOW + pd.Timedelta(minutes=phase*5)
    with market.write_session(paths, 'test') as conn:
        conn.execute("UPDATE wallet_follow_progress SET all_venues_at=NULL WHERE address='a'")
    bad = Hyperliquid(BudgetSpy(), transport=httpx.MockTransport(lambda _: httpx.Response(400)))
    try:
        result = follow.fetch(paths, due, bad, ['', 'xyz'])
        with market.write_session(paths, 'test') as conn:
            follow.write(conn, result)
    finally:
        bad.close()
    hl, calls = client()
    try:
        result = follow.fetch(paths, due+pd.Timedelta(minutes=5), hl, ['', 'xyz'])
        assert {p['dex'] for p in calls if p['type'] == 'clearinghouseState' and
                p['user'] == 'a'} == {'', 'xyz'}
        with market.write_session(paths, 'test') as conn:
            follow.write(conn, result)
            assert conn.execute("SELECT all_venues_due_at FROM wallet_follow_progress "
                                "WHERE address='a'").fetchone() == (None,)
    finally:
        hl.close()


def test_consensus_change_withholds_partial_historical_coverage():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        conn.execute("UPDATE wallet_scores SET followed=true,control=false WHERE address='b'")
        conn.execute('''INSERT INTO wallet_positions(ts,address,instrument,size,notional_usd)
            VALUES (?,'a','hl:BTC',1,80)''', [NOW-pd.Timedelta(hours=1)])
        consensus = aggregate.build(conn, NOW)['consensus'].iloc[0]
        assert consensus.net_notional_usd == 200
        assert pd.isna(consensus.change_1h)
        assert pd.isna(consensus.change_24h)


def test_consensus_change_counts_a_new_entry_from_zero():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        conn.execute('DELETE FROM wallet_positions')
        # a held ETH an hour ago (so it was observed) and opens BTC now: the BTC change is -500.
        conn.execute("""INSERT INTO wallet_positions(ts,address,instrument,size,notional_usd,entry)
            VALUES (?,'a','hl:ETH',1,100,100)""", [NOW - pd.Timedelta(hours=1)])
        conn.execute("""INSERT INTO wallet_positions(ts,address,instrument,size,notional_usd,entry)
            VALUES (?,'a','hl:BTC',-5,-500,110)""", [NOW])
        conn.execute("INSERT INTO market_snapshots(instrument_id,ts,mark_px) VALUES ('hl:BTC',?,100)", [NOW])
        out = aggregate.build(conn, NOW, config=dict(min_wallets=2, notional_usd=10000))
    c = out['consensus'].set_index('instrument_id').loc['hl:BTC']
    assert c.change_1h == -500 and pd.isna(c.change_24h)  # not observed 24h ago: unknown
    assert c.side == 'short' and c.side_pnl_pct == pytest.approx(1 - 100 / 110)  # short from 110, mark 100


def test_new_small_wallet_does_not_blank_the_change():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        conn.execute('DELETE FROM wallet_positions')
        # a: long 900 now, 600 an hour ago. c (newly followed, never observed before) adds 100.
        for ts, address, notional in [(NOW - pd.Timedelta(hours=1), 'a', 600), (NOW, 'a', 900), (NOW, 'c', 100)]:
            conn.execute("""INSERT INTO wallet_positions(ts,address,instrument,size,notional_usd,entry)
                VALUES (?,?,'hl:BTC',?,?,100)""", [ts, address, notional / 100, notional])
        conn.execute("INSERT INTO wallet_scores(date,address,segment,as_of,followed,control) VALUES (?,'c','crypto',?,true,false)", [NOW.date(), NOW-pd.Timedelta(hours=2)])
        conn.execute("INSERT INTO market_snapshots(instrument_id,ts,mark_px) VALUES ('hl:BTC',?,100)", [NOW])
        out = aggregate.build(conn, NOW, config=dict(min_wallets=2, notional_usd=10000))
    c = out['consensus'].set_index('instrument_id').loc['hl:BTC']
    assert c.change_1h == 300  # a's change; c (10% of gross) is left out instead of blanking it
