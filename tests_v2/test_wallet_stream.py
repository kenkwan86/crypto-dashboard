# ruff: noqa: B023
# Ported v1 callbacks run inside each subTest before advancing the loop.
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx
import pandas as pd
import pyarrow.parquet as pq

from cdash.wallets.stream import (
    Aggregator,
    WalletStream,
    fetch_markets,
    load_state,
    select_markets,
    write_batch,
)

NOW = pd.Timestamp('2026-12-08T00:00:01Z')
MESSAGE = {'channel': 'trades', 'data': [
    {'coin': 'xyz:NVDA', 'tid': 1, 'users': ['0xABC', '0xDEF'],
     'px': '100', 'sz': '2', 'time': 1796688059000},
    {'coin': 'xyz:NVDA', 'tid': 2, 'users': ['0xABC', '0xDEF'],
     'px': '101', 'sz': '3', 'time': 1796688059999},
]}


def market_fixture():
    main = [{'name': f'C{i}'} for i in range(32)] + [
        {'name': 'DEAD', 'isDelisted': True}]
    contexts = [{'openInterest': str(100 - i), 'markPx': str(i + 1)}
                for i in range(32)] + [{'openInterest': '1e9', 'markPx': '100'}]
    return [None, {'name': 'xyz'}, {'name': 'abc'}], {
        '': [{'universe': main}, contexts],
        'xyz': [{'universe': [{'name': 'xyz:NVDA'},
                              {'name': 'xyz:OLD', 'isDelisted': True}]},
                [{'dayNtlVlm': '0'}, {}]],
        'abc': [{'universe': [{'name': 'abc:GOLD'}]}, [{}]],
    }


class WalletStreamTests(unittest.TestCase):
    def test_restart_skips_written_trades_and_preserves_same_ms_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'activity'
            status = Path(tmp) / 'status.json'
            first = WalletStream(root, status)
            first.aggregator.add(MESSAGE, NOW)
            self.assertEqual(first.aggregator.marks, {})
            self.assertFalse(first.state_path.exists())
            first.flush(NOW)
            mark_time = MESSAGE['data'][1]['time']
            self.assertEqual(json.loads(first.state_path.read_text()), {
                'xyz:NVDA': {'time': mark_time, 'tids': [2]}})

            second = WalletStream(root, status)
            same_ms = dict(MESSAGE['data'][1], tid=3)
            second.aggregator.add(dict(channel='trades', data=[
                *MESSAGE['data'], same_ms,
                dict(MESSAGE['data'][0], tid=4, users=None),
                dict(MESSAGE['data'][0], coin='BTC')]), NOW)
            self.assertEqual(second.aggregator.skipped_trades_total, 0)
            self.assertIn(('xyz:NVDA', 4), second.aggregator.recent)
            self.assertEqual(second.aggregator.frame().trades.tolist(), [1, 1, 1, 1])
            second.flush(NOW)
            self.assertEqual(load_state(first.state_path)['xyz:NVDA']['tids'], {2, 3})

            third = WalletStream(root, status)
            newer = dict(same_ms, tid=5, time=mark_time + 1)
            third.aggregator.add(dict(channel='trades', data=[
                *MESSAGE['data'], same_ms, newer]), NOW)
            self.assertEqual(third.aggregator.frame().trades.tolist(), [1, 1])
            self.assertEqual(third.aggregator.frame().notional_usd.tolist(), [303., 303.])
            third.flush(NOW)
            self.assertEqual(load_state(first.state_path)['xyz:NVDA'],
                             {'time': mark_time + 1, 'tids': {5}})

    def test_failed_batch_does_not_advance_existing_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = WalletStream(Path(tmp) / 'activity', Path(tmp) / 'status.json')
            service.aggregator.add(MESSAGE, NOW)
            service.flush(NOW)
            original = service.state_path.read_bytes()
            service.aggregator.add(dict(channel='trades', data=[
                dict(MESSAGE['data'][1], tid=3, time=MESSAGE['data'][1]['time'] + 1)]), NOW)
            with patch('cdash.wallets.stream.write_batch', side_effect=OSError('disk')):
                with self.assertRaises(OSError):
                    service.flush(NOW)
            self.assertEqual(service.state_path.read_bytes(), original)
            self.assertEqual(service.aggregator.marks, load_state(service.state_path))
            self.assertFalse(service.aggregator.frame().empty)

    def test_failed_state_write_retries_without_duplicate_batch(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = WalletStream(Path(tmp) / 'activity', Path(tmp) / 'status.json')
            service.aggregator.add(MESSAGE, NOW)
            with patch('cdash.wallets.stream.write_status', side_effect=OSError('disk')):
                with self.assertRaises(OSError):
                    service.flush(NOW)
            self.assertTrue(service.aggregator.frame().empty)
            self.assertFalse(service.state_path.exists())
            service.flush(NOW)
            self.assertEqual(len(list(service.root.rglob('*.parquet'))), 1)
            self.assertEqual(load_state(service.state_path), service.aggregator.marks)

    def test_missing_or_unreadable_state_logs_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / '_state.json'
            for contents in (None, '{', '[]', '{"BTC": {"time": 1, "tids": null}}'):
                if contents is not None:
                    path.write_text(contents)
                with self.assertLogs('cdash.wallets.stream', level='WARNING') as logs:
                    self.assertEqual(load_state(path), {})
                self.assertEqual(len(logs.output), 1)

    def test_market_selection(self):
        dexes, snapshots = market_fixture()
        markets = select_markets(dexes, snapshots)
        self.assertEqual(set(markets), {'xyz:NVDA', 'abc:GOLD'} |
                         {f'C{i}' for i in range(2, 32)})
        self.assertEqual(markets, sorted(markets))
        with self.assertRaises(KeyError):
            select_markets(dexes, {'': snapshots['']})

    def test_aggregation_and_replay_across_flush(self):
        agg = Aggregator()
        agg.add(MESSAGE, NOW)
        agg.add(MESSAGE, NOW)
        frame = agg.drain().set_index('side')
        self.assertEqual(len(frame), 2)
        self.assertEqual(frame.loc['buy', 'address'], '0xabc')
        self.assertEqual(frame.loc['sell', 'address'], '0xdef')
        self.assertTrue((frame.notional_usd == 503.0).all())
        self.assertTrue((frame.trades == 2).all())
        minute = pd.Timestamp(MESSAGE['data'][0]['time'], unit='ms', tz='UTC').floor('min')
        self.assertTrue((frame.ts == minute).all())
        agg.add(MESSAGE, NOW)
        self.assertTrue(agg.drain().empty)

    def test_malformed_trade_is_counted_once_and_good_trade_survives(self):
        bad_fields = [dict(users=None), dict(users='ab'), dict(users=['buyer']),
                      dict(users=[1, 'seller']), dict(px='bad'), dict(sz={}),
                      dict(px='nan'), dict(px='-2', sz='-3'), dict(time='bad'),
                      dict(time=None), dict(time=10**30)]
        for fields in bad_fields + [None]:
            with self.subTest(fields=fields):
                agg = Aggregator()
                bad = dict(MESSAGE['data'][0])
                if fields is None:
                    del bad['users']
                else:
                    bad.update(fields)
                message = dict(channel='trades', data=[bad, MESSAGE['data'][1]])
                with self.assertLogs('cdash.wallets.stream', level='WARNING'):
                    agg.add(message, NOW)
                frame = agg.frame()
                self.assertEqual(frame.trades.tolist(), [1, 1])
                self.assertEqual(frame.notional_usd.tolist(), [303.0, 303.0])
                self.assertEqual(agg.skipped_trades_total, 1)
                agg.add(message, NOW)
                pd.testing.assert_frame_equal(agg.frame(), frame)
                self.assertEqual(agg.skipped_trades_total, 1)

    def test_status_includes_skipped_trades(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = WalletStream(Path(tmp) / 'activity', Path(tmp) / 'status.json')
            message = dict(channel='trades', data=[
                dict(MESSAGE['data'][0], users=None), MESSAGE['data'][1]])
            with self.assertLogs('cdash.wallets.stream', level='WARNING'):
                service.aggregator.add(message, NOW)
            service.flush(NOW)
            self.assertEqual(json.loads(service.status_path.read_text())['skipped_trades_total'], 1)
            service.aggregator.add(message, NOW)
            self.assertTrue(service.aggregator.frame().empty)
            self.assertEqual(service.aggregator.skipped_trades_total, 1)

    def test_malformed_warning_is_throttled(self):
        agg = Aggregator()
        with patch('cdash.wallets.stream.LOG.warning') as warning:
            for tid, seconds in enumerate([0, 10, 59, 60]):
                bad = dict(MESSAGE['data'][0], tid=tid, users=None)
                agg.add(dict(channel='trades', data=[bad]),
                        NOW + pd.Timedelta(seconds=seconds))
            self.assertEqual(warning.call_count, 2)
        self.assertEqual(agg.skipped_trades_total, 4)

    def test_dedupe_is_bounded_and_includes_coin(self):
        agg = Aggregator(recent_limit=2)
        first = MESSAGE['data'][0]
        agg.add({'channel': 'trades', 'data': [first, dict(first, coin='BTC')]}, NOW)
        self.assertEqual(len(agg.drain()), 4)
        agg.add({'channel': 'trades', 'data': [dict(first, tid=3)]}, NOW)
        self.assertEqual(len(agg.recent), 2)
        self.assertNotIn(('xyz:NVDA', 1), agg.recent)

    def test_batch_schema_date_and_unique_names(self):
        agg = Aggregator()
        agg.add(MESSAGE, NOW)
        frame = agg.drain()
        with tempfile.TemporaryDirectory() as tmp:
            paths = [write_batch(frame, Path(tmp), NOW) for _ in range(2)]
            self.assertNotEqual(*paths)
            for path in paths:
                self.assertEqual(path.parent, Path(tmp))
                self.assertRegex(path.name, r'^20261208T000001-[0-9a-f]{6}\.parquet$')
                read = pd.read_parquet(path)
                self.assertEqual(list(read.columns),
                                 ['ts', 'address', 'instrument_id', 'side', 'notional_usd', 'trades'])
                self.assertEqual(str(read.ts.dt.tz), 'UTC')
                self.assertEqual(str(read.notional_usd.dtype), 'float64')
                self.assertEqual(str(read.trades.dtype), 'int64')
                schema = pq.read_schema(path)
                for name in ('address', 'instrument_id', 'side'):
                    self.assertIn(str(schema.field(name).type), ('string', 'large_string'))
                pd.testing.assert_frame_equal(read, frame)
            self.assertFalse(list(Path(tmp).rglob('*.tmp')))

    def test_empty_batch_does_not_create_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / 'activity'
            self.assertIsNone(write_batch(Aggregator().drain(), root, NOW))
            self.assertFalse(root.exists())

    def test_failed_write_retains_aggregation(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = WalletStream(Path(tmp) / 'activity', Path(tmp) / 'status.json')
            service.aggregator.add(MESSAGE, NOW)
            with patch('cdash.wallets.stream.write_batch', side_effect=OSError('disk')):
                with self.assertRaises(OSError):
                    service.flush(NOW)
            self.assertEqual(len(service.aggregator.frame()), 2)
            service.flush(NOW)
            self.assertTrue(service.aggregator.frame().empty)


class AsyncWalletStreamTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def loop_factory():
        from tests_v2.test_web import PollingSelector
        return asyncio.SelectorEventLoop(selector=PollingSelector())

    async def test_refresh_uses_generation_without_http(self):
        from types import SimpleNamespace

        service = WalletStream(clock=lambda: NOW)
        snapshot = SimpleNamespace(kind='generation', generation_id='test', stale_note=None)
        with patch('cdash.wallets.stream.open_current', return_value=snapshot), \
                patch('cdash.wallets.stream.snapshot_markets', return_value=['BTC']) as select, \
                patch('cdash.wallets.stream.fetch_markets', new_callable=AsyncMock) as fetch, \
                patch('cdash.wallets.stream.asyncio.sleep', side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await service.refresh(None)
        fetch.assert_not_awaited()
        select.assert_called_once_with(snapshot, NOW)
        self.assertEqual(service.markets, {'BTC'})
        self.assertEqual(service.status['market_source'], 'serving:test')

    async def test_refresh_names_no_generation_fallback(self):
        service = WalletStream(clock=lambda: NOW)
        with patch('cdash.wallets.stream.fetch_markets', return_value=['BTC']) as fetch, \
                patch('cdash.wallets.stream.asyncio.sleep', side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await service.refresh(None)
        fetch.assert_awaited_once_with(None)
        self.assertEqual(service.status['market_source'], 'http fallback: no serving generation')

    async def test_fetch_with_mock_http(self):
        dexes, snapshots = market_fixture()
        requests = []

        def respond(request):
            payload = json.loads(request.content)
            requests.append(payload)
            data = dexes if payload['type'] == 'perpDexs' else snapshots[payload['dex']]
            return httpx.Response(200, json=data)

        from cdash.ops.budget import Budget
        from cdash.paths import data_paths
        from cdash.sources.hyperliquid import Hyperliquid

        client = Hyperliquid(Budget(data_paths()), transport=httpx.MockTransport(respond))
        try:
            self.assertEqual(await fetch_markets(client), select_markets(dexes, snapshots))
        finally:
            client.close()
        self.assertEqual(len(requests), 4)

    async def test_subscription_changes_keep_socket(self):
        service = WalletStream()
        service.markets = {'BTC', 'xyz:NVDA'}
        subscribed = {'BTC', 'OLD'}
        ws = AsyncMock()
        await service.subscriptions(ws, subscribed)
        messages = [json.loads(call.args[0]) for call in ws.send.call_args_list]
        self.assertEqual([(m['method'], m['subscription']['coin']) for m in messages],
                         [('unsubscribe', 'OLD'), ('subscribe', 'xyz:NVDA')])
        self.assertEqual(subscribed, service.markets)
        await service.subscriptions(ws, subscribed)
        self.assertEqual(ws.send.await_count, 2)

    async def test_reconnect_replay_keeps_dedupe(self):
        with tempfile.TemporaryDirectory() as tmp:
            service = WalletStream(Path(tmp) / 'activity', Path(tmp) / 'status.json')
            service.markets = {'xyz:NVDA'}
            ws = AsyncMock()
            ws.recv.side_effect = [json.dumps(MESSAGE), OSError('closed'),
                                   json.dumps(MESSAGE), OSError('closed')]
            connection = AsyncMock()
            connection.__aenter__.return_value = ws
            with patch('cdash.wallets.stream.connect', return_value=connection) as connect, \
                    patch('cdash.wallets.stream.asyncio.sleep',
                          side_effect=[None, asyncio.CancelledError()]) as sleep:
                with self.assertRaises(asyncio.CancelledError):
                    await service.listen()
            self.assertEqual(service.status['reconnects_total'], 2)
            self.assertFalse(service.status['connected'])
            self.assertEqual(service.aggregator.frame().trades.tolist(), [2, 2])
            self.assertEqual([call.args[0] for call in sleep.call_args_list], [5, 10])
            self.assertEqual(connect.call_count, 2)
            self.assertEqual(connect.call_args.kwargs['ping_interval'], 20)
            self.assertIn('OSError', json.loads(service.status_path.read_text())['last_error'])

    async def test_periodic_flush_retries_failed_write(self):
        for status_fails in (False, True):
            with self.subTest(status_fails=status_fails), tempfile.TemporaryDirectory() as tmp:
                service = WalletStream(Path(tmp) / 'activity', Path(tmp) / 'status.json',
                                       clock=lambda: NOW)
                service.aggregator.add(MESSAGE, NOW)
                original = service.aggregator.frame()
                sleeps = 0

                async def sleep(seconds):
                    nonlocal sleeps
                    self.assertEqual(seconds, 60)
                    sleeps += 1
                    if sleeps == 2:
                        pd.testing.assert_frame_equal(service.aggregator.frame(), original)
                        self.assertEqual(service.status['last_error'], 'periodic flush: OSError')
                        if not status_fails:
                            status = json.loads(service.status_path.read_text())
                            self.assertEqual(status['last_error'], 'periodic flush: OSError')
                    if sleeps == 3:
                        raise asyncio.CancelledError()

                from cdash.wallets.stream import write_batch, write_status
                attempts = 0

                def batch(*args):
                    nonlocal attempts
                    attempts += 1
                    if attempts == 1:
                        raise OSError('disk')
                    return write_batch(*args)

                def status(*args):
                    if status_fails and attempts == 1:
                        raise OSError('disk')
                    return write_status(*args)

                with patch('cdash.wallets.stream.asyncio.sleep', side_effect=sleep), \
                        patch('cdash.wallets.stream.write_batch', side_effect=batch), \
                        patch('cdash.wallets.stream.write_status', side_effect=status):
                    with self.assertRaises(asyncio.CancelledError):
                        await service.flush_loop()
                self.assertTrue(service.aggregator.frame().empty)
                paths = list(service.root.rglob('*.parquet'))
                self.assertEqual(len(paths), 1)
                pd.testing.assert_frame_equal(pd.read_parquet(paths[0]), original)

    async def test_shutdown_flushes_and_writes_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            service = WalletStream(root / 'activity', root / 'status.json', clock=lambda: NOW)
            stop = asyncio.Event()

            async def listen():
                service.status['connected'] = True
                service.aggregator.add(MESSAGE, NOW)
                stop.set()
                await asyncio.Future()

            async def idle(*args):
                await asyncio.Future()

            with patch.object(service, 'listen', listen), patch.object(service, 'refresh', idle):
                await service.run(stop)
            paths = list((root / 'activity').rglob('*.parquet'))
            self.assertEqual(len(paths), 1)
            self.assertEqual(len(pd.read_parquet(paths[0])), 2)
            self.assertTrue(service.aggregator.frame().empty)
            status = json.loads((root / 'status.json').read_text())
            self.assertEqual(status, dict(last_flush_utc=NOW.isoformat(), last_batch_rows=2,
                                         connected=False, markets=0, reconnects_total=0,
                                         skipped_trades_total=0, last_error=None))
            self.assertFalse(list(root.rglob('*.tmp')))


if __name__ == '__main__':
    unittest.main()
