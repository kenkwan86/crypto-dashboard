"""Ported v1 assertions; storage fixtures use temporary DuckDB tables."""
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from cdash.analytics import data_access as da
from cdash.analytics import vol
from tests_v2.analytics_support import AnalyticsStore


class LatestSpread(AnalyticsStore, unittest.TestCase):
    def test_latest_spread_takes_one_whole_row(self):
        times = pd.to_datetime(['2026-01-01T00:00Z', '2026-01-01T01:00Z'])
        history = pd.DataFrame({'currency': ['BTC', 'BTC'], 'ts': times, 'dvol': [50., 51.],
                                'rv30_close_to_close': [40., 41.], 'rv30_parkinson': [39., 40.],
                                'spread': [10., 10.], 'spread_pct': [75., np.nan]})
        with patch.object(vol, 'vol_spread', return_value=history):
            latest = vol.latest_spread()
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest.iloc[0]['ts'], times[1])
        self.assertTrue(pd.isna(latest.iloc[0]['spread_pct']))
        self.assertEqual(latest.iloc[0]['reading'], 'not enough history')


class FundingKindContracts(AnalyticsStore, unittest.TestCase):
    def append(self, **row):
        self.write('funding', 'synthetic', [dict(symbol='BTC', ts='2026-01-01T08:00Z',
                   exchange='binance', interval_h=8.0) | row])

    def test_settled_row_survives_a_later_live_sample(self):
        self.append(rate=.0001, kind='settled')
        self.append(rate=.0009, kind='live')
        stored = da.load_table('funding')
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored.iloc[0]['kind'], 'settled')
        self.assertAlmostEqual(stored.iloc[0]['rate'], .0001)

    def test_settled_row_replaces_an_earlier_live_sample(self):
        self.append(rate=.0009, kind='live')
        self.append(rate=.0001, kind='settled')
        self.assertAlmostEqual(da.load_table('funding').iloc[0]['rate'], .0001)

    def test_live_sample_is_kept_when_no_settled_row_exists(self):
        self.append(rate=.0009, kind='live')
        self.assertAlmostEqual(da.load_table('funding').iloc[0]['rate'], .0009)

    def test_newer_settled_row_replaces_older_settled_row(self):
        self.append(rate=.0001, kind='settled')
        self.append(rate=.0002, kind='settled')
        self.assertAlmostEqual(da.load_table('funding').iloc[0]['rate'], .0002)

    def test_loader_prefers_settled_across_writer_files(self):
        self.append(rate=.0001, kind='settled', ingested_at=pd.Timestamp('2026-01-01T09:00Z'))
        self.append(rate=.0009, kind='live', ingested_at=pd.Timestamp('2026-01-01T10:00Z'))
        selected = da.load_table('funding')
        self.assertEqual(len(selected), 1)
        self.assertAlmostEqual(selected.iloc[0]['rate'], .0001)

    def test_legacy_rows_without_kind_still_load(self):
        self.append(rate=.0003)
        self.assertAlmostEqual(da.load_daily_funding().iloc[0]['rate'], .0003)
