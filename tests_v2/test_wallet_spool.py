"""Offline end-to-end tick checks, with recorded market responses and tmp spool."""
import importlib

import pandas as pd
import pytest

from cdash.paths import data_paths
from cdash.pipeline.tick import tick
from cdash.serving.reader import open_current
from cdash.store import market
from cdash.wallets.stream import Aggregator, snapshot_markets, write_batch
from tests_v2.test_hyperliquid import NOW, handler, make_client
from tests_v2.test_wallet_stream import MESSAGE


def batch(paths):
    agg = Aggregator()
    agg.add(MESSAGE, NOW)
    return write_batch(agg.frame(), paths.wallet_trades, NOW)


def test_two_batches_retry_and_commit_delete_crash(monkeypatch):
    paths = data_paths()
    first, second = batch(paths), batch(paths)
    saved = first.read_bytes()
    (paths.wallet_trades / 'partial.parquet.tmp').write_bytes(b'partial')
    (paths.wallet_trades / '_ignored.parquet').write_bytes(b'private')
    client, _ = make_client(handler)
    try:
        assert tick(paths, NOW, client=client) == 0
        assert not first.exists() and not second.exists()
        with market.connect(paths) as conn:
            rows = conn.execute('SELECT address, instrument_id, notional_usd, trades, '
                                'buy_notional_usd, sell_notional_usd, first_ts, last_ts '
                                'FROM wallet_activity ORDER BY address').fetchall()
            assert [(r[0], *r[1:6]) for r in rows] == [
                ('0xabc', 'hl:xyz:NVDA', 1006., 4, 1006., 0.),
                ('0xdef', 'hl:xyz:NVDA', 1006., 4, 0., 1006.)]
            assert all(r[6] == r[7] for r in rows)
            assert conn.execute('SELECT count(*) FROM wallet_seen').fetchone() == (2,)
            assert conn.execute('SELECT DISTINCT discovery_source FROM wallets').fetchall() == [('stream',)]
            assert conn.execute('SELECT count(*) FROM spool_ingested').fetchone() == (2,)
        # Restore the already-committed batch to model death before unlink.
        first.write_bytes(saved)
        assert tick(paths, NOW, client=client) == 0
        assert not first.exists()
        with market.connect(paths) as conn:
            assert conn.execute('SELECT sum(notional_usd), sum(trades) FROM wallet_activity').fetchone() == (2012., 8)
            assert conn.execute('SELECT count(*) FROM wallet_seen').fetchone() == (0,)
        assert (paths.wallet_trades / 'partial.parquet.tmp').exists()
        assert (paths.wallet_trades / '_ignored.parquet').exists()
    finally:
        client.close()


def test_tick_rollback_retains_batch(monkeypatch):
    paths = data_paths()
    pending = batch(paths)
    pipeline = importlib.import_module('cdash.pipeline.tick')
    publish = pipeline.publish
    monkeypatch.setattr(pipeline, 'publish', lambda *args: (_ for _ in ()).throw(RuntimeError('stop')))
    client, _ = make_client(handler)
    try:
        with pytest.raises(RuntimeError, match='stop'):
            tick(paths, NOW, client=client)
        assert pending.exists()
        with market.connect(paths) as conn:
            for table in ('wallet_activity', 'wallets', 'wallet_seen', 'spool_ingested'):
                assert conn.execute(f'SELECT count(*) FROM {table}').fetchone() == (0,)
        monkeypatch.setattr(pipeline, 'publish', publish)
        assert tick(paths, NOW, client=client) == 0
        assert not pending.exists()
    finally:
        client.close()


def test_serving_markets_and_no_duckdb_access(monkeypatch):
    paths = data_paths()
    client, _ = make_client(handler)
    try:
        assert tick(paths, NOW, client=client) == 0
    finally:
        client.close()
    monkeypatch.setattr(market, 'connect', lambda *a, **k: pytest.fail('stream opened DuckDB'))
    snap = open_current(paths)
    coins = snapshot_markets(snap, NOW)
    frame = snap.table('latest_snapshots')
    assert len([coin for coin in coins if ':' not in coin]) == 30
    assert {coin for coin in coins if ':' in coin} == set(
        frame.loc[frame.dex != 'main', 'instrument_id'].str.removeprefix('hl:'))
    with pytest.raises(ValueError, match='future'):
        snapshot_markets(snap, pd.Timestamp(NOW) - pd.Timedelta(seconds=1))


def test_stream_cli(monkeypatch):
    from unittest.mock import AsyncMock

    from typer.testing import CliRunner

    from cdash.cli import app
    from cdash.wallets import stream

    serve = AsyncMock()
    monkeypatch.setattr(stream, 'serve', serve)
    result = CliRunner().invoke(app, ['wallets', 'stream'])
    assert result.exit_code == 0, result.exception
    serve.assert_awaited_once()
