"""Simple wallet ranking (leaderboard + stream), stream flow and the backfill publish switch."""
import json

import pandas as pd

from cdash.paths import data_paths
from cdash.serving.reader import open_current
from cdash.store import market
from cdash.wallets import aggregate, follow, rank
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


def ranked(rows):
    return {(r['segment'], r['address']): r for r in rows}


def test_segments_classes_and_ranks():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        seed(conn)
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
    assert rank.run(paths, NOW) == 0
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
        assert 'top wallets by 30-day PnL' in page and 'Arrives in phase' not in page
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
