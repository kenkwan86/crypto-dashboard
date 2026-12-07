"""Synthetic position paths and hourly prices: no opening wallet snapshot needed."""
import pandas as pd
import pytest

from cdash.store import market
from cdash.wallets.pnl import hourly_marks, marked_series
from cdash.wallets.score import load_config, rank
from tests_v2.test_wallet_math import fill, funding
from tests_v2.test_wallet_score import row, setup

START = pd.Timestamp('2026-12-01T00:00Z')
NOW = START + pd.Timedelta(hours=3)


def trade(tid, hour, **kw):
    return fill(tid, time=(START + pd.Timedelta(hours=hour)).value // 1000000, **kw)


def curve(fills=(), size=0, prices=(100, 110, 105, 120), funds=()):
    marks = {'BTC': {'market_snapshots': {
        START + pd.Timedelta(hours=i): (p, 'synthetic')
        for i, p in enumerate(prices) if p is not None}}}
    return marked_series('a', fills, funds, [dict(instrument='hl:BTC', size=size)], marks,
                         start=START, now=NOW, segment='crypto', account_value=10000)


def test_constant_position_without_fills():
    frame, coverage = curve(size=2)
    assert frame.pnl.sum() == 40
    assert frame.daily_marks_complete.all()
    assert not coverage['coverage_gaps']


@pytest.mark.parametrize(('fills', 'size', 'expected'), [
    ([trade(1, .5, price=102), trade(2, 2.5, start=1, side='A', price=115, pnl=13)], 0, 13),
    ([trade(1, .5, start=1, side='A', size=2, price=102, pnl=12)], -1, -16),
    ([trade(1, .5, start=3, side='A', price=102, pnl=12),
      trade(2, 1.5, start=2, price=108)], 3, 54),
])
def test_round_trip_flip_and_partial_position(fills, size, expected):
    frame, coverage = curve(fills, size)
    assert frame.pnl.sum() == pytest.approx(expected)
    assert not coverage['coverage_gaps']


def test_realized_plus_delta_unrealized_with_fees_and_funding():
    # Three contracts entered before window at 90; close one at 102, add at 108.
    fills = [trade(1, .5, start=3, side='A', price=102, pnl=12, fee=1),
             trade(2, 1.5, start=2, price=108, fee=2)]
    frame, _ = curve(fills, 3, funds=[funding(START.value // 1000000, -4)])
    initial_unrealized = 3 * (100 - 90)
    final_unrealized = 2 * (120 - 90) + (120 - 108)
    assert frame.pnl.sum() == 12 - 3 - 4 + final_unrealized - initial_unrealized


def test_missing_marks_are_named_and_withhold_quality():
    frame, coverage = curve(size=1, prices=(100, None, 105, 120))
    assert frame.pnl.isna().all()
    assert 'BTC: missing hourly marks 2026-12-01T01:00:00+00:00' in coverage['coverage_note']
    ranked = row(**coverage)
    rank([ranked], load_config())
    assert ranked['quality_rank'] is None


@pytest.mark.parametrize('fills,size', [
    ([trade(1, .5)], 2),
    ([trade(1, .5), trade(2, 1.5, start=2)], 2),
])
def test_position_gaps_withhold_quality(fills, size):
    frame, coverage = curve(fills, size)
    assert not frame.daily_marks_complete.any()
    assert 'BTC: coverage_gap' in coverage['coverage_note']


def test_tid_order_dedupe_future_and_no_marks_needed_when_flat():
    fills = [trade(2, .5, start=1, side='A', price=105, pnl=5),
             trade(1, .5), trade(1, .5), trade(3, 4, start=100)]
    frame, coverage = curve(fills, prices=(100, None, None, None))
    assert frame.pnl.sum() == 5
    assert not coverage['coverage_gaps']


def test_sources_candle_close_time_no_splicing_and_asof():
    paths = setup()
    with market.write_session(paths, 'test') as conn:
        for i in range(5):
            at = START + pd.Timedelta(hours=i)
            conn.execute("INSERT INTO candles(instrument_id, interval, ts, close, source) VALUES ('hl:BTC','1h',?,?,'hyperliquid')", [at - pd.Timedelta(hours=1), 100 + i])
        conn.execute("INSERT INTO market_snapshots(instrument_id,ts,mark_px,source) VALUES ('hl:BTC',?,500,'v1:hl_snapshots')", [START])
        marks = hourly_marks(conn, {'BTC'}, start=START, now=NOW)
    assert max(marks['BTC']['HL 1h candle closes']) == NOW
    frame, coverage = marked_series('a', [], [], [dict(instrument='hl:BTC', size=2)], marks,
                                   start=START, now=NOW, segment='crypto', account_value=10000)
    assert frame.pnl.sum() == 6
    assert coverage['mark_sources']['BTC']['series'] == 'HL 1h candle closes'
    del marks['BTC']['HL 1h candle closes'][START]
    frame, coverage = marked_series('a', [], [], [dict(instrument='hl:BTC', size=2)], marks,
                                   start=START, now=NOW, segment='crypto', account_value=10000)
    assert coverage['coverage_gaps']  # No snapshot/candle splicing.


def test_daily_padding_and_partial_hour_mark_label():
    now = START + pd.Timedelta(days=2, minutes=30)
    fills = [trade(1, .5), trade(2, 1.5, start=1, side='A', price=105, pnl=5)]
    marks = {'BTC': {'market_snapshots': {START: (100, 'tick'),
                                        START + pd.Timedelta(hours=1): (103, 'tick')}}}
    frame, coverage = marked_series('a', fills, [], [], marks, start=START, now=now,
                                   segment='crypto', account_value=10000)
    assert list(frame.pnl) == [5, 0, 0]
    assert coverage['mark_as_of'] == now.floor('h').isoformat()
