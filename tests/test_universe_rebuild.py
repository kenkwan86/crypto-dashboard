"""Offline monthly universe publication tests; no environment files or APIs."""
import contextlib
import io
import json
import os
import shutil
import subprocess
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

from collectors import universe


def frame(bases):
    return pd.DataFrame({
        'rank': range(1, len(bases) + 1), 'base': bases,
        'binance_symbol': [f'{base}/USDT:USDT' for base in bases],
        'bybit_symbol': [None] * len(bases),
        'hyperliquid_symbol': [None] * len(bases),
        'quote_volume': [100.0] * len(bases),
    })


class UniverseRebuildTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.path = self.root / 'universe.parquet'
        self.status = self.root / 'logs/universe-status.json'
        self.now = pd.Timestamp('2026-12-07T10:00:00Z')
        self.old = frame([f'COIN{i}' for i in range(50)])
        self.old.to_parquet(self.path, index=False)
        self.original = self.path.read_bytes()
        self.data_patch = patch.object(universe, 'DATA_DIR', self.root)
        self.data_patch.start()
        self.addCleanup(self.data_patch.stop)

    def run_rebuild(self, new):
        output = io.StringIO()
        with patch.object(universe, 'build_universe', return_value=new), contextlib.redirect_stdout(output):
            code = universe.rebuild(self.now, self.status)
        return code, output.getvalue()

    def test_atomic_replace_history_membership_and_status(self):
        new = frame([f'COIN{i}' for i in range(1, 51)])
        replace = Path.replace
        observed = []

        def inspect(source, target):
            if target == self.path:
                self.assertEqual(self.path.read_bytes(), self.original)
                pd.testing.assert_frame_equal(pd.read_parquet(source), new)
                observed.append(source)
            return replace(source, target)

        with patch.object(Path, 'replace', inspect):
            code, output = self.run_rebuild(new)
        self.assertEqual(code, 0)
        self.assertEqual(len(observed), 1)
        self.assertEqual((self.root / 'universe-history/2026-12-07.parquet').read_bytes(), self.original)
        self.assertEqual(len(list((self.root / 'universe_history').glob('*.parquet'))), 1)
        pd.testing.assert_frame_equal(pd.read_parquet(self.path), new)
        status = json.loads(self.status.read_text())
        self.assertEqual(status, {'last_attempt_utc': '2026-12-07T10:00:00Z',
                                 'last_success_utc': '2026-12-07T10:00:00Z',
                                 'ok': True, 'rows': 50, 'added': ['COIN50'], 'removed': ['COIN0']})
        self.assertIn('added: COIN50', output)
        self.assertIn('removed: COIN0', output)
        self.assertFalse(list(self.root.rglob('*.tmp')))
        self.run_rebuild(self.old)
        self.assertEqual((self.root / 'universe-history/2026-12-07.parquet').read_bytes(), self.original)

    def test_small_universe_and_each_missing_column_keep_old(self):
        for new in [self.old.head(39)] + [self.old.drop(columns=[column]) for column in universe.REQUIRED_COLUMNS]:
            with self.subTest(columns=list(new.columns), rows=len(new)):
                code, _ = self.run_rebuild(new)
                self.assertEqual(code, 1)
                self.assertEqual(self.path.read_bytes(), self.original)
                self.assertFalse(json.loads(self.status.read_text())['ok'])
                self.assertFalse((self.root / 'universe-history').exists())

    def test_failure_retains_success_and_does_not_log_api_message(self):
        self.run_rebuild(self.old)
        self.now += pd.Timedelta(days=1)
        output = io.StringIO()
        with patch.object(universe, 'build_universe', side_effect=RuntimeError('private response')), contextlib.redirect_stdout(output):
            self.assertEqual(universe.rebuild(self.now, self.status), 1)
        status = json.loads(self.status.read_text())
        self.assertFalse(status['ok'])
        self.assertIsNone(status['rows'])
        self.assertEqual(status['last_success_utc'], '2026-12-07T10:00:00Z')
        self.assertEqual(status['last_attempt_utc'], '2026-12-08T10:00:00Z')
        self.assertNotIn('private response', output.getvalue())
        self.assertEqual(self.path.read_bytes(), self.original)

    def test_partial_write_failure_keeps_old_and_cleans_temporary(self):
        def fail(frame, path, **kwargs):
            path.write_bytes(b'incomplete')
            raise OSError('disk failure')

        with patch.object(pd.DataFrame, 'to_parquet', fail):
            code, _ = self.run_rebuild(self.old)
        self.assertEqual(code, 1)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(list(self.root.rglob('*.tmp')))
        self.assertFalse(json.loads(self.status.read_text())['ok'])

    def test_replace_failure_keeps_old(self):
        replace = Path.replace

        def fail(source, target):
            if target == self.path:
                raise OSError('replace failure')
            return replace(source, target)

        with patch.object(Path, 'replace', fail):
            code, _ = self.run_rebuild(self.old)
        self.assertEqual(code, 1)
        self.assertEqual(self.path.read_bytes(), self.original)
        self.assertFalse(json.loads(self.status.read_text())['ok'])

    def test_first_run_with_40_rows(self):
        self.path.unlink()
        code, _ = self.run_rebuild(self.old.head(40))
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(self.status.read_text())['added']), 40)
        self.assertFalse((self.root / 'universe-history').exists())


class UniverseWrapperTests(unittest.TestCase):
    def test_wrapper_command_logging_and_busy_exit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'tools').mkdir()
            (root / '.venv/bin').mkdir(parents=True)
            (root / 'bin').mkdir()
            script = root / 'tools/run_universe.sh'
            shutil.copyfile(Path(__file__).resolve().parents[1] / 'tools/run_universe.sh', script)
            python = root / '.venv/bin/python'
            python.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > invoked\nexit "${TEST_RESULT:-0}"\n')
            python.chmod(0o755)
            flock = root / 'bin/flock'
            flock.write_text('#!/bin/sh\nprintf "%s\\n" "$*" > lock-args\nexit "${TEST_BUSY:-0}"\n')
            flock.chmod(0o755)
            env = {**os.environ, 'PATH': f'{root / "bin"}:/usr/bin:/bin',
                   'CRYPTO_DASHBOARD_SECRETS': str(root / 'absent-secrets')}
            for result in (0, 1):
                run = subprocess.run(['bash', str(script)], env={**env, 'TEST_RESULT': str(result)},
                                     capture_output=True, text=True)
                self.assertEqual(run.returncode, result, run.stderr)
                self.assertEqual((root / 'invoked').read_text().strip(), '-m collectors.universe')
                self.assertEqual((root / 'lock-args').read_text().strip(), '-w 1800 9')
            (root / 'invoked').unlink()
            run = subprocess.run(['bash', str(script)], env={**env, 'TEST_BUSY': '1'},
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 75, run.stderr)
            self.assertFalse((root / 'invoked').exists())
            self.assertIn('busy: lock held', (root / 'logs/universe.log').read_text())
            self.assertTrue((root / 'logs/.collect.lock').exists())
