"""Ported v1 assertions; storage fixtures use temporary DuckDB tables."""
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from cdash.analytics import data_access as da
from cdash.analytics import flush, regime_returns, vol, zscores
from cdash.analytics.health import coverage_details
from cdash.analytics.snapshot import briefing_facts
from tests_v2.analytics_support import AnalyticsStore


class ParquetContracts(AnalyticsStore, unittest.TestCase):
    def test_liquidation_granularities_do_not_double_count(self):
        from cdash.analytics.liquidations import daily_liquidations
        hourly = [dict(symbol='BTC',ts=stamp,interval='1h',long_usd=1.,short_usd=2.) for stamp in pd.date_range('2026-01-01',periods=20,freq='h',tz='UTC')]
        self.write('liquidations','a.parquet',hourly + [dict(symbol='BTC',ts='2026-01-01',interval='1d',long_usd=99.,short_usd=99.)])
        result = daily_liquidations()
        self.assertEqual(len(result),1)
        self.assertEqual(result.iloc[0]['long_usd'],20)

    def test_one_fresh_coin_does_not_hide_stale_or_missing_coins(self):
        self.write_universe(pd.DataFrame({'base':['BTC','ETH','SOL'], 'binance_symbol':['BTC','ETH','SOL'], 'bybit_symbol':[None]*3,'hyperliquid_symbol':[None]*3}))
        self.write('funding','a.parquet',[
            dict(symbol='BTC',ts='2026-01-02T12:00Z',exchange='binance',rate=.01,interval_h=8),
            dict(symbol='ETH',ts='2026-01-01T12:00Z',exchange='binance',rate=.01,interval_h=8),
            dict(symbol='OLD',ts='2026-01-01T12:00Z',exchange='binance',rate=.01,interval_h=8)])
        details = coverage_details(pd.Timestamp('2026-01-02T13:00Z'))
        statuses = details[details['table']=='funding'].set_index('symbol')['status'].to_dict()
        self.assertEqual(statuses, {'BTC':'healthy','ETH':'stale','SOL':'missing','OLD':'inactive'})

    def test_missing_tables_return_typed_empty_frames(self):
        for table in da.SCHEMAS:
            self.assertTrue(da.load_table(table).empty)

    def test_empty_project_has_a_usable_snapshot(self):
        from cdash.analytics.snapshot import build_snapshot
        result = build_snapshot()
        self.assertTrue(result['cross_section'].empty)
        self.assertEqual(result['health']['options_chain']['missing'], 2)

    def test_legacy_chain_age_is_explicitly_unknown(self):
        self.write('options_chain','a.parquet',[dict(instrument='BTC-27SEP26-80000-C',ts='2026-01-02',currency='BTC')])
        details=coverage_details(pd.Timestamp('2026-01-02T12:00Z'))
        row=details[(details['table']=='options_chain') & (details['symbol']=='BTC')].iloc[0]
        self.assertEqual(row['status'],'unknown time')


class SignalContracts(AnalyticsStore, unittest.TestCase):
    def test_rr25_requires_observed_delta_brackets(self):
        from cdash.analytics import options_metrics
        frame=pd.DataFrame([{'ts':pd.Timestamp('2026-01-01',tz='UTC'),'currency':'BTC',
            'expiry_ts':pd.Timestamp('2026-02-01',tz='UTC'),'strike':strike,'underlying_price':100.,
            'option_type':side,'mark_iv':50.,'tau_years':.1,'open_interest':1.,'_legacy':False}
            for strike in (10.,11.,12.) for side in ('C','P')])
        with patch.object(options_metrics,'load_chain',return_value=frame):
            self.assertTrue(options_metrics.chain_metrics().empty)

    def test_daily_close_does_not_require_unrelated_intraday_candles(self):
        frame = pd.DataFrame({'symbol':['BTC','BTC'],
            'ts':pd.to_datetime(['2020-01-01','2020-01-02'],utc=True),
            'close':[100.,101.], 'hours':[22,22],
            'observed_at':pd.to_datetime(['2020-01-01T23:00Z','2020-01-02T22:00Z'])})
        result = zscores.daily_panel(frame,'close',fill_days=0)
        self.assertEqual(result.iloc[0]['BTC'],100.)
        self.assertTrue(pd.isna(result.iloc[1]['BTC']))

    def test_briefing_excludes_stale_coins_and_legacy_options(self):
        now=pd.Timestamp('2026-01-02T12:00Z')
        snapshot={'generated_at':now, 'gaps':{},
            'health':{name:{'status':'healthy'} for name in ['funding','open_interest','ohlcv','options_dvol','liquidations']},
            'cross_section':pd.DataFrame({'eligible':[False],'data_status':['stale'],'funding_rate':[999.]},index=pd.Index(['OLD'],name='symbol')),
            'regime':pd.DataFrame(), 'liquidations':pd.DataFrame(),
            'dvol':pd.DataFrame({'currency':['BTC','ETH'],'ts':[now,now-pd.Timedelta(days=2)],'close':[50.,999.]}),
            'term':pd.DataFrame({'currency':['BTC'],'ts':[now],'timestamp_quality':['legacy_day_only'],'atm_iv':[999.]})}
        result=briefing_facts(snapshot)
        self.assertEqual(result['cross_section'],[])
        self.assertEqual(result['term'],[])
        self.assertEqual([row['currency'] for row in result['dvol']],['BTC'])
        self.assertIn('regime',result['gaps'])

    def test_future_observations_do_not_rewrite_flush_signals(self):
        times = pd.date_range('2026-01-01',periods=100,freq='h',tz='UTC')
        original = pd.DataFrame({'symbol':'BTC','ts':times,'long_usd':[1.,2.]*49+[20.,1.], 'short_usd':[2.,3.]*50})
        def oi(frame):
            return frame[['symbol','ts']].assign(oi_usd=100.,oi_src='fixture')
        with patch.object(flush,'load_hourly_liquidations',return_value=original), patch.object(flush,'continuous_hourly_oi',side_effect=oi):
            before=flush.flush_panel()
        future=pd.concat([original,pd.DataFrame({'symbol':['BTC'],'ts':[times[-1]+pd.Timedelta(hours=1)],'long_usd':[10000.],'short_usd':[10000.]})],ignore_index=True)
        with patch.object(flush,'load_hourly_liquidations',return_value=future), patch.object(flush,'continuous_hourly_oi',side_effect=oi):
            after=flush.flush_panel().iloc[:-1].reset_index(drop=True)
        pd.testing.assert_frame_equal(before,after)
        self.assertTrue(before.iloc[98]['long_flush'])

    def test_stale_flush_is_not_current(self):
        panel=pd.DataFrame({'symbol':['BTC'],'ts':[pd.Timestamp('2026-01-01',tz='UTC')]})
        # Empty fresh frames still need the expected metric schema.
        for name in ['long_usd','short_usd','long_ratio','short_ratio','long_z','short_z','oi_usd']:
            panel[name]=1.
        panel['oi_src']='fixture'
        result=flush.top_flush_now(panel,now=pd.Timestamp('2026-02-01',tz='UTC'))
        self.assertTrue(result['long'].empty)

    def test_exact_24h_return_does_not_jump_missing_hours(self):
        start=pd.Timestamp('2026-01-01',tz='UTC')
        panel=pd.DataFrame({'symbol':['BTC'],'ts':[start],'long_z':[4.],'short_z':[4.]})
        closes=pd.DataFrame({'symbol':'BTC','ts':[start,start+pd.Timedelta(hours=25)],'close':[100.,200.]})
        with patch.object(flush,'load_hourly_closes',return_value=closes):
            self.assertEqual(flush.falsifier(panel)['base']['n'],0)

    def test_calendar_volatility_does_not_compress_a_month_gap(self):
        timestamps=pd.date_range('2026-01-01',periods=500,freq='h',tz='UTC').append(pd.date_range('2026-03-01',periods=5,freq='h',tz='UTC'))
        frame=pd.DataFrame({'ts':timestamps,'close':100.+np.arange(505)%7,'high':110.,'low':90.})
        result=vol.realised_vol(frame)
        self.assertTrue(pd.isna(result.iloc[-1]['rv30_close_to_close']))

    def test_regime_bucket_boundaries_use_prior_history(self):
        original=pd.Series(np.sin(np.arange(500)/20),index=pd.date_range('2020-01-01',periods=500,tz='UTC'))
        future=pd.concat([original,pd.Series([1000.],index=[original.index[-1]+pd.Timedelta(days=1)])])
        pd.testing.assert_series_equal(regime_returns.past_only_buckets(original),regime_returns.past_only_buckets(future).iloc[:-1], check_freq=False)
        self.assertTrue(regime_returns.past_only_buckets(original).iloc[:365].isna().all())

    def test_oi_source_does_not_change_when_future_binance_depth_arrives(self):
        times=pd.date_range('2020-01-01',periods=120,tz='UTC')
        agg=pd.DataFrame({'symbol':'BTC','ts':times,'oi_usd':np.arange(120)+100.})
        binance=agg.iloc[50:].copy()
        with patch.object(zscores,'load_open_interest_binance',return_value=binance),patch.object(zscores,'load_open_interest_coinalyze',return_value=agg):
            before=zscores.oi_zscores()
        extension=pd.DataFrame({'symbol':'BTC','ts':pd.date_range(times[-1]+pd.Timedelta(days=1),periods=120,tz='UTC'),'oi_usd':1000.})
        with patch.object(zscores,'load_open_interest_binance',return_value=pd.concat([binance,extension])),patch.object(zscores,'load_open_interest_coinalyze',return_value=pd.concat([agg,extension])):
            after=zscores.oi_zscores()
        self.assertEqual(before['source'],after['source'])
        pd.testing.assert_frame_equal(before['value'],after['value'].reindex(before['value'].index))
