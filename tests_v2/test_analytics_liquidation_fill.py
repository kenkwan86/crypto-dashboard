"""Ported quiet-market analytics assertions; source parsing was ported in step 2a."""
import unittest

import pandas as pd

from cdash.analytics.health import coverage_details
from cdash.analytics.liquidations import daily_liquidations
from tests_v2.analytics_support import AnalyticsStore


class LiquidationFill(AnalyticsStore, unittest.TestCase):
    def test_quiet_coin_is_healthy_after_fill(self):
        now = pd.Timestamp('2026-10-15T12:00Z')
        self.write_universe(pd.DataFrame({'base': ['BTC'], 'binance_symbol': ['BTC'],
                                          'bybit_symbol': [None], 'hyperliquid_symbol': [None]}))
        self.write('liquidations', 'synthetic', [dict(symbol='BTC', ts=ts, interval='1h',
                   long_usd=0., short_usd=0.) for ts in pd.date_range(end=now-pd.Timedelta(hours=1), periods=24, freq='h')])
        details = coverage_details(now + pd.Timedelta(hours=1))
        row = details[(details['table'] == 'liquidations') & (details['symbol'] == 'BTC')].iloc[0]
        self.assertEqual(row['status'], 'healthy')

    def test_quiet_day_survives_daily_totals(self):
        self.write('liquidations', 'synthetic', [dict(symbol='BTC', ts=ts, interval='1h',
                   long_usd=100. if ts.hour == 3 else 20. if ts.hour == 9 else 0.,
                   short_usd=50. if ts.hour == 3 else 5. if ts.hour == 9 else 0.)
                   for ts in pd.date_range('2026-10-15', periods=24, freq='h', tz='UTC')])
        result = daily_liquidations()
        self.assertEqual(len(result), 1)
        row = result.iloc[0]
        self.assertEqual(pd.Timestamp(row['day']), pd.Timestamp('2026-10-15T00:00:00Z'))
        self.assertEqual((row['long_usd'], row['short_usd']), (120.0, 55.0))
