"""Simple wallet ranking (leaderboard + stream), stream flow and the backfill publish switch."""
import json

import pandas as pd

from cdash.paths import data_paths
from cdash.serving.reader import open_current
from cdash.store import market
from cdash.wallets import aggregate, follow, rank, screen
from cdash.web.app import create_app
from tests_v2.test_web import client_for

NOW = pd.Timestamp('2026-12-08T12:00Z')
SETTINGS = dict(stream_notional=25_000, stream_days=7, account_value=10_000, vaults={'0xvault'})


def windows(pnl, vlm=1e6):
    window = dict(pnl=pnl, roi=pnl / 1e6, vlm=vlm)
    return json.dumps(dict(day=window, week=window, month=window, allTime=window))


def seed(conn):
    leaderboard = [
        # address, account value, 30d pnl, 30d volume
        ('0xcrypto1', 1e6, 500_000, 5e6), ('0xcrypto2', 1e6, 100_000, 5e6),
        ('0xequity', 2e6, 300_000, 5e6), ('0xboth', 3e6, 900_000, 5e6),
        ('0xmm', 1e6, 800_000, 5e8),  # turnover 500x -> mm_hft
        ('0xvault', 1e7, 700_000, 5e6), ('0xloser', 1e6, -50_000, 5e6),
        ('0xsmall', 5_000, 50_000, 1e5), ('0xquiet', 1e6, 50_000, 1e6),
    ]
    for address, value, pnl, vlm in leaderboard:
        conn.execute("INSERT INTO leaderboard_daily(date,address,account_value,windows,source) "
                     "VALUES (?,?,?,?,'synthetic')", [NOW.date(), address, value, windows(pnl, vlm)])
    activity = [
        ('0xcrypto1', 'hl:BTC', 100_000, 60_000, 40_000), ('0xcrypto2', 'hl:ETH', 30_000, 0, 30_000),
        ('0xequity', 'hl:xyz:NVDA', 200_000, 150_000, 50_000),
        ('0xboth', 'hl:BTC', 50_000, 50_000, 0), ('0xboth', 'hl:xyz:NVDA', 80_000, 0, 80_000),
        ('0xmm', 'hl:BTC', 900_000, 450_000, 450_000), ('0xvault', 'hl:BTC', 900_000, 0, 900_000),
        ('0xloser', 'hl:BTC', 90_000, 0, 90_000), ('0xsmall', 'hl:BTC', 90_000, 0, 90_000),
        ('0xquiet', 'hl:BTC', 1_000, 1_000, 0),  # below the $25k segment threshold
    ]
    for address, instrument, notional, buy, sell in activity:
        conn.execute('''INSERT INTO wallet_activity(date,address,instrument_id,notional_usd,trades,
            buy_notional_usd,sell_notional_usd,first_ts,last_ts) VALUES (?,?,?,?,10,?,?,?,?)''',
            [NOW.date(), address, instrument, notional, buy, sell,
             NOW - pd.Timedelta(hours=2), NOW - pd.Timedelta(hours=1)])


def screened(conn, addresses, *, style='swing', closes=20):
    rows = [dict(address=a, screened_at=NOW, window_days=7., fills=40, orders=30, span_days=7., capped=False,
                 orders_per_day=4.3, taker_share=.5, markets=2, closes=closes, win_rate=.6, profit_factor=2.,
                 avg_win=100., avg_loss=50., closed_pnl=1000., style=style, error=None) for a in addresses]
    market.upsert(conn, 'wallet_screen', pd.DataFrame(rows), ['address'])


def fills_page(n_orders, *, fills_per_order=1, start_minutes=60, closing=True):
    """A synthetic userFillsByTime page: n_orders orders, alternately winning and losing."""
    fills = []
    for order in range(n_orders):
        for part in range(fills_per_order):
            fills.append(dict(time=int((NOW - pd.Timedelta(minutes=start_minutes - order)).value // 1_000_000),
                              coin='BTC', oid=order, tid=order * 100 + part, crossed=order % 2 == 0,
                              closedPnl=str((10 if order % 3 else -5) if closing else 0), fee='0.5'))
    return fills


def ranked(rows):
    return {(r['segment'], r['address']): r for r in rows}


def test_segments_classes_and_ranks():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        screened(conn, ['0xcrypto1', '0xcrypto2', '0xequity', '0xboth'])
        rows = ranked(rank.compute(conn, NOW, settings=SETTINGS))
    assert {k for k in rows} == {
        ('crypto', '0xcrypto1'), ('crypto', '0xcrypto2'), ('crypto', '0xboth'), ('crypto', '0xmm'),
        ('crypto', '0xvault'), ('equity_macro', '0xequity'), ('equity_macro', '0xboth')}
    assert rows[('crypto', '0xmm')]['class'] == 'mm_hft' and rows[('crypto', '0xmm')]['tradytics_rank'] is None
    assert rows[('crypto', '0xvault')]['class'] == 'vault' and not rows[('crypto', '0xvault')]['followed']
    assert [rows[('crypto', a)]['tradytics_rank'] for a in ('0xboth', '0xcrypto1', '0xcrypto2')] == [1, 2, 3]
    assert [rows[('equity_macro', a)]['tradytics_rank'] for a in ('0xboth', '0xequity')] == [1, 2]
    metrics = json.loads(rows[('equity_macro', '0xboth')]['metrics'])
    assert metrics['pnl'] == 900_000 and metrics['segment_notional_7d'] == 80_000
    assert abs(metrics['equity_share'] - 80 / 130) < 1e-9 and 'NVDA' in metrics['top_markets']
    assert all(r['followed'] for r in rows.values() if r['tradytics_rank'] is not None)


def test_run_publishes_rankings_flow_and_pages(monkeypatch):
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
    monkeypatch.setattr(rank, 'config', lambda: SETTINGS)

    class Client:
        calls = []

        def request(self, kind, *, parser, **params):
            if kind == 'userRole':  # 0xcrypto2 turns out to be a vault
                return parser({'role': 'vault' if params['user'] == '0xcrypto2' else 'user'})
            self.calls.append(params['user'])
            return parser(fills_page(30))  # not full, so one request per wallet

    client = Client()
    assert rank.run(paths, NOW, client=client) == 0
    # Candidates only: market maker, vault, loser and small wallets are never fetched.
    assert sorted(client.calls) == ['0xboth', '0xcrypto1', '0xcrypto2', '0xequity']
    with market.connect(paths) as conn:
        vault = conn.execute("SELECT class, tradytics_rank FROM wallet_scores WHERE address='0xcrypto2'").fetchall()
        assert vault == [('vault', None)]  # found by the role check and excluded
        assert screen.stale(conn, ['0xboth'], NOW + pd.Timedelta(days=1)) == []  # cached
        assert screen.stale(conn, ['0xboth'], NOW + pd.Timedelta(days=4)) == ['0xboth']
    snapshot = open_current(paths)
    rankings = snapshot.table('wallet_rankings')
    assert set(rankings.segment) == {'crypto', 'equity_macro'} and rankings.pnl.notna().all()
    with market.connect(paths) as conn:
        scores = follow.selected(conn, NOW)
        flow = aggregate.stream_flow(conn, NOW, scores).set_index('instrument')
    # Ranked directional wallets only: the market maker and the vault are left out.
    assert flow.loc['hl:BTC', 'net_usd'] == 60_000 - 40_000 + 50_000
    assert flow.loc['hl:xyz:NVDA', 'net_usd'] == 150_000 - 50_000 - 80_000
    assert flow.loc['hl:BTC', 'wallets'] == 2
    with client_for(create_app()) as client:
        page = client.get('/wallets').text
        assert 'traders worth following' in page and 'Arrives in phase' not in page
        assert client.get('/wallet/0xboth').status_code == 200
        assert client.get('/flow').status_code == 200


def test_backfill_batches_do_not_publish(monkeypatch):
    from cdash.pipeline import jobs
    from cdash.sources.result import Result
    paths = data_paths()
    paths.ensure()
    called = []
    monkeypatch.setattr(jobs, 'publish', lambda *a, **k: called.append(1) or 'gen')
    result = Result()
    result.add('funding', [dict(instrument_id='hl:BTC', ts=NOW, rate=0.0001, premium=0.0,
                                interval_h=1, kind='settled', source='synthetic')])
    assert jobs.execute(paths, 'backfill-test', NOW, lambda: [('hl:BTC', result)],
                        publish_generation=False) == 0
    assert called == []
    assert jobs.execute(paths, 'collect-test', NOW, lambda: [('hl:BTC', result)]) == 0
    assert called == [1]


def fill(conn, address, tid, oid, minutes, closed_pnl, *, fee=1.0, crossed=True, instrument='hl:BTC'):
    raw = json.dumps(dict(crossed=crossed, oid=oid, tid=tid))
    conn.execute('''INSERT INTO wallet_fills(address,tid,ts,instrument,oid,side,price,size,fee,closed_pnl,raw)
        VALUES (?,?,?,?,?,'B',100,1,?,?,?)''',
                 [address, str(tid), NOW - pd.Timedelta(minutes=minutes), instrument, str(oid), fee, closed_pnl, raw])


def test_trade_stats_count_orders_not_fills_and_score_closing_orders():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        # One opening order filled ten times, then three closing orders: +100, +50 (two fills), -30.
        for tid in range(10):
            fill(conn, '0xcrypto1', tid, 'open', 90, 0.0)
        fill(conn, '0xcrypto1', 20, 'c1', 60, 101.0)
        fill(conn, '0xcrypto1', 21, 'c2', 50, 30.0, crossed=False)
        fill(conn, '0xcrypto1', 22, 'c2', 49, 22.0, crossed=False)
        fill(conn, '0xcrypto1', 23, 'c3', 40, -29.0)
        stats = rank.trade_stats(conn, NOW)['0xcrypto1']
        rows = ranked(rank.compute(conn, NOW, settings=SETTINGS))
    assert stats['orders_per_day'] == 4 and stats['closes_7d'] == 3 and stats['style'] == 'swing'
    assert abs(stats['win_rate'] - 2 / 3) < 1e-9
    assert stats['profit_factor'] == round((100 + 50) / 30, 2)
    assert abs(stats['taker_share'] - 12 / 14) < 1e-9
    metrics = json.loads(rows[('crypto', '0xcrypto1')]['metrics'])
    assert metrics['style'] == 'swing' and metrics['closes_7d'] == 3
    assert 'style' not in json.loads(rows[('crypto', '0xcrypto2')]['metrics'])  # no fills, no stats


def test_screen_measures_orders_style_and_capped_rate():
    swing = screen.measure('0xA', fills_page(30, fills_per_order=5), NOW)
    assert swing['orders'] == 30 and swing['fills'] == 150 and not swing['capped']
    assert swing['orders_per_day'] == 30 and swing['style'] == 'swing'  # all on one active day
    assert swing['closes'] == 30 and abs(swing['win_rate'] - 20 / 30) < 1e-9
    assert swing['profit_factor'] == round((20 * 9.5 * 5) / (10 * 5.5 * 5), 2)
    # A full page spread over ~6.9 days (288/day) whose last day was busier: the higher rate wins.
    spread = fills_page(2000, start_minutes=10_000)
    for i, f in enumerate(spread):
        f['time'] = int((NOW - pd.Timedelta(minutes=10_000 - 5 * i)).value // 1_000_000)
    day = screen.measure('0xB', spread, NOW, recent=fills_page(500, start_minutes=600))
    assert day['capped'] and day['orders_per_day'] == 500 and day['style'] == 'bot'
    # A full page packed into ~1.4 days stays a bot even when its last day was quiet (a weekend).
    busy = screen.measure('0xB', fills_page(2000, start_minutes=9000), NOW, recent=[])
    assert busy['orders_per_day'] == round(2000 / (1999 / 1440), 1) and busy['style'] == 'bot'
    assert busy['closes'] == 2000  # results still come from the 7-day page
    assert screen.measure('0xC', [], NOW)['style'] == 'swing'
    opens_only = screen.measure('0xD', fills_page(5, closing=False), NOW)
    assert opens_only['closes'] == 0 and opens_only['win_rate'] is None and opens_only['profit_factor'] is None


def test_bots_and_thin_records_are_not_ranked_and_say_why():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        screened(conn, ['0xcrypto1'], style='bot')
        screened(conn, ['0xcrypto2'], closes=3)
        screened(conn, ['0xboth'])
        rows = ranked(rank.compute(conn, NOW, settings=SETTINGS))
    bot, thin, good = rows[('crypto', '0xcrypto1')], rows[('crypto', '0xcrypto2')], rows[('crypto', '0xboth')]
    assert bot['class'] == 'bot' and bot['tradytics_rank'] is None and not bot['followed']
    assert thin['tradytics_rank'] is None and 'Fewer than 10' in json.loads(thin['metrics'])['screen_note']
    assert good['tradytics_rank'] == 1 and good['followed']
    assert json.loads(good['metrics'])['style'] == 'swing'
    unscreened = json.loads(rows[('equity_macro', '0xequity')]['metrics'])
    assert unscreened['screen_note'].startswith('Not screened') and rows[('equity_macro', '0xequity')]['tradytics_rank'] is None


def test_screen_counts_a_twap_as_one_order_and_rates_per_active_day():
    twap = [dict(f, twapId=7) for f in fills_page(400)]  # 400 slices of one TWAP, one day
    assert screen.measure('0xT', twap, NOW)['orders_per_day'] == 1
    two_days = fills_page(200) + fills_page(200, start_minutes=60 * 30)  # same oids, two days
    for i, f in enumerate(two_days):
        f['oid'] = i
    row = screen.measure('0xU', two_days, NOW)
    assert row['orders_per_day'] == 200 and row['style'] == 'active'


def test_equity_rank_needs_real_hip3_activity():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
        screened(conn, ['0xcrypto1', '0xcrypto2', '0xequity', '0xboth'])
        # 0xboth: 80k of 130k in HIP-3 (62%) stays; give a crypto whale a small HIP-3 punt.
        conn.execute('''INSERT INTO wallet_activity(date,address,instrument_id,notional_usd,trades,
            buy_notional_usd,sell_notional_usd,first_ts,last_ts) VALUES (?,'0xcrypto1','hl:xyz:NVDA',30000,1,30000,0,?,?)''',
            [NOW.date(), NOW - pd.Timedelta(hours=2), NOW - pd.Timedelta(hours=1)])
        conn.execute('''INSERT INTO wallet_activity(date,address,instrument_id,notional_usd,trades,
            buy_notional_usd,sell_notional_usd,first_ts,last_ts) VALUES (?,'0xcrypto1','hl:ETH',300000,1,0,300000,?,?)''',
            [NOW.date(), NOW - pd.Timedelta(hours=2), NOW - pd.Timedelta(hours=1)])  # 30k of 430k = 7% HIP-3
        rows = ranked(rank.compute(conn, NOW, settings=SETTINGS))
    dabbler = rows[('equity_macro', '0xcrypto1')]
    assert dabbler['tradytics_rank'] is None and 'Mainly a crypto trader' in json.loads(dabbler['metrics'])['screen_note']
    assert rows[('equity_macro', '0xboth')]['tradytics_rank'] == 1


def test_rolling_day_is_not_split_by_utc_midnight():
    # 400 orders in the last 24h straddling midnight UTC: one block, 400 a day.
    late = pd.Timestamp('2026-12-08T06:00Z')
    fills = [dict(time=int((late - pd.Timedelta(minutes=3 * i)).value // 1_000_000), coin='BTC', oid=i, tid=i,
                  crossed=True, closedPnl='0', fee='0') for i in range(400)]
    assert screen.measure('0xM', fills, late)['orders_per_day'] == 400
