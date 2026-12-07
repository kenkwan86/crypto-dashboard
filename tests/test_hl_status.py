import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import httpx
from streamlit.testing.v1 import AppTest

from collectors import hl_markets as hl
from collectors.run_status import hl_warning

NOW = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


def hl_app(path, now):
    from pathlib import Path
    from unittest.mock import patch
    from dashboard import shared
    with patch.object(shared, 'HL_STATUS_PATH', Path(path)), \
         patch.object(shared, 'SYNC_STATUS_PATH', Path(path).with_name('missing.json')), \
         patch.object(shared, 'datetime') as clock:
        clock.now.return_value = now
        shared.render_sync_status()


class HLStatus(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'logs' / 'hl-status.json'
        for name, value in [('SNAPSHOT_DIR', self.root / 'snapshots'),
                            ('LEADERBOARD_DIR', self.root / 'leaderboard')]:
            patcher = patch.object(hl, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_collector(self, failed=(), leaderboard_failed=False, discovery_failed=False, now=NOW):
        def handle(request):
            if request.method == 'GET':
                if leaderboard_failed:
                    return httpx.Response(500, text='private response body')
                return httpx.Response(200, json={'leaderboardRows': [
                    {'ethAddress': '0xABC', 'accountValue': '100', 'windowPerformances': []}]})
            body = json.loads(request.content)
            if body['type'] == 'perpDexs':
                return httpx.Response(500 if discovery_failed else 200, json=[None, {'name': 'xyz'}])
            if (body['dex'] or 'main') in failed:
                return httpx.Response(500, text='private response body')
            return httpx.Response(200, json=[{'universe': [{'name': 'BTC'}]},
                                            [{'markPx': '100', 'openInterest': '2'}]])
        with httpx.Client(transport=httpx.MockTransport(handle)) as client:
            hl.run(client, now, self.path)
        return self.read()

    def read(self):
        return json.loads(self.path.read_text())

    def write(self, status):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(status))

    def test_success_and_already_today(self):
        status = self.run_collector()
        self.assertEqual(status['last_attempt_utc'], NOW.isoformat())
        self.assertEqual(status['last_success_utc'], NOW.isoformat())
        self.assertTrue(status['ok'])
        self.assertEqual(status['snapshots'], {'rows': 2, 'venues': 2, 'venues_failed': []})
        self.assertEqual(status['leaderboard'], {'status': 'written', 'rows': 1})
        self.assertIsNone(status['error'])
        self.assertIsNone(hl_warning(self.path, NOW))
        self.assertFalse(self.path.with_suffix('.json.tmp').exists())
        self.assertEqual(self.run_collector()['leaderboard'], {'status': 'already_today', 'rows': 0})

    def test_partial_venue(self):
        # Earlier rows must not inflate the count of this run's successful venues.
        self.run_collector()
        status = self.run_collector(failed=('xyz',))
        self.assertTrue(status['ok'])
        self.assertEqual(status['snapshots'], {'rows': 1, 'venues': 1, 'venues_failed': ['xyz']})
        self.assertIn('failed venues: xyz', hl_warning(self.path, NOW))

    def test_total_failure_carries_success_and_exits(self):
        self.run_collector()
        with self.assertRaises(SystemExit):
            self.run_collector(failed=('main', 'xyz'), now=NOW + timedelta(hours=1))
        status = self.read()
        self.assertFalse(status['ok'])
        self.assertEqual(status['last_success_utc'], NOW.isoformat())
        self.assertEqual(status['last_attempt_utc'], (NOW + timedelta(hours=1)).isoformat())
        self.assertEqual(status['snapshots']['venues_failed'], ['main', 'xyz'])
        self.assertIn('failing', hl_warning(self.path, NOW))
        self.assertIn('2026-12-07 12:00 UTC', hl_warning(self.path, NOW))

    def test_discovery_failure_and_never_succeeded(self):
        with self.assertRaises(httpx.HTTPStatusError):
            self.run_collector(discovery_failed=True)
        self.assertIsNone(self.read()['last_success_utc'])
        self.assertIn('never succeeded', hl_warning(self.path, NOW))
        self.assertNotIn('private response body', self.path.read_text())

    def test_leaderboard_failure_is_partial(self):
        status = self.run_collector(leaderboard_failed=True, failed=('xyz',))
        self.assertTrue(status['ok'])
        self.assertEqual(status['leaderboard'], {'status': 'failed', 'rows': 0})
        message = hl_warning(self.path, NOW)
        self.assertIn('leaderboard failed', message)
        self.assertIn('xyz', message)
        self.assertNotIn('private response body', self.path.read_text())

    def test_leaderboard_failure_alone_keeps_success(self):
        status = self.run_collector(leaderboard_failed=True)
        self.assertTrue(status['ok'])
        self.assertEqual(status['last_success_utc'], NOW.isoformat())
        self.assertEqual(status['snapshots']['venues_failed'], [])
        self.assertIn('partial: leaderboard failed', hl_warning(self.path, NOW))

    def test_snapshot_write_failure_records_failure(self):
        with patch.object(hl, '_write_atomic', side_effect=OSError('private body')):
            with self.assertRaises(OSError):
                self.run_collector()
        self.assertFalse(self.read()['ok'])
        self.assertEqual(self.read()['snapshots']['rows'], 0)
        self.assertNotIn('private body', self.path.read_text())

    def test_three_hour_boundary(self):
        self.run_collector()
        self.assertIsNone(hl_warning(self.path, NOW + timedelta(hours=3)))
        self.assertIn('overdue', hl_warning(self.path, NOW + timedelta(hours=3, microseconds=1)))

    def test_missing_and_unreadable(self):
        self.assertIsNone(hl_warning(self.path, NOW))
        self.path.parent.mkdir()
        for text in ('{broken', '[]', '{"ok": "true"}', '{"ok": true}'):
            with self.subTest(text=text):
                self.path.write_text(text)
                self.assertIn('unreadable', hl_warning(self.path, NOW))

    def test_dashboard_partial(self):
        self.run_collector(failed=('xyz',), leaderboard_failed=True)
        at = AppTest.from_function(hl_app, args=(str(self.path), NOW)).run()
        self.assertEqual(len(at.exception), 0)
        self.assertEqual(len(at.warning), 1)
        self.assertEqual(len(at.error), 0)
        self.assertIn('xyz', at.warning[0].value)
        self.assertIn('leaderboard failed', at.warning[0].value)

    def test_dashboard_failing_and_overdue(self):
        self.run_collector()
        for ok in (True, False):
            status = self.read()
            status['ok'] = ok
            self.write(status)
            at = AppTest.from_function(hl_app, args=(str(self.path), NOW + timedelta(hours=4))).run()
            self.assertEqual(len(at.exception), 0)
            self.assertEqual(len(at.error), 1)
            self.assertEqual(len(at.warning), 0)
            self.assertIn('overdue' if ok else 'failing', at.error[0].value)


if __name__ == '__main__':
    unittest.main()
