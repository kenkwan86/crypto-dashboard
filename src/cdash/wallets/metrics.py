"""Wallet metrics for one address and segment, with caller-supplied benchmarks.

Daily dollar PnL is divided by average gross USD exposure before estimating
beta against daily benchmark returns, so the market adjustment has USD units.
Sharpe uses sample deviation and sqrt(365) over ALL calendar days. Profitable
share also uses all calendar days, gated on ten days containing fills.
"""

import math
from statistics import median

import numpy as np
import pandas as pd

from cdash.sources.hyperliquid import timestamp
from cdash.wallets.common import order_id, perp_fills, segment_of, ts


def metrics(trips, daily, fills, *, now, segment, benchmark=None,
            average_exposure=None, end_unrealized=0., account_value=None):
    now = timestamp(now)
    if daily.empty:
        raise ValueError('A padded daily window is required')
    if daily.address.nunique() != 1 or set(daily.segment) != {segment}:
        raise ValueError('Metrics require one wallet and segment')
    dates = pd.to_datetime(daily.date)
    if not dates.is_monotonic_increasing or dates.duplicated().any() or (
        len(dates) != (dates.iloc[-1] - dates.iloc[0]).days + 1
    ):
        raise ValueError('Daily series must include every calendar day')
    if dates.iloc[-1].date() > now.date():
        raise ValueError('Daily series contains future data')
    address = daily.address.iloc[0]
    rows = [r for r in perp_fills(fills, now=now)
            if segment_of(r['coin']) == segment and ts(r['time']).date() in set(daily.date)]
    closed = [t for t in trips if t['address'] == address
              and segment_of(t['instrument'].removeprefix('hl:')) == segment
              and not t['partial'] and not t.get('coverage_gap', False)
              and t['close_ts'] is not None
              and timestamp(t['open_ts']).date() >= dates.iloc[0].date()
              and t['close_ts'] <= pd.Timestamp(now)]
    net = [t['realized_pnl'] - t['fees'] + t['funding'] for t in closed]
    wins = sum(p for p in net if p > 0)
    losses = -sum(p for p in net if p < 0)
    notional = sum(r['px'] * r['sz'] for r in rows)
    orders = {}
    for r in rows:
        # One TWAP counts once over the window, assigned to its first observed day.
        orders.setdefault(order_id(r), ts(r['time']).date())
    active_days = len({ts(r['time']).date() for r in rows})
    pnl = daily.pnl.to_numpy(dtype=float)
    equity = np.r_[0., np.cumsum(pnl)]
    std = float(np.std(pnl, ddof=1)) if len(pnl) > 1 else 0.
    beta = adjusted = None
    benchmark_name = 'BTC' if segment == 'crypto' else 'xyz:SP500'
    if benchmark is not None and average_exposure is not None and average_exposure > 0:
        returns = pd.Series(benchmark, dtype=float)
        returns.index = pd.to_datetime(returns.index).date
        if returns.index.duplicated().any():
            raise ValueError('Duplicate benchmark dates')
        aligned = returns.reindex(daily.date).to_numpy(dtype=float)
        # Missing benchmark observations are a hole, never filled with zero.
        if np.isfinite(aligned).all() and len(aligned) > 1 and np.var(aligned) > 0:
            beta = float(np.cov(pnl / average_exposure, aligned, ddof=1)[0, 1]
                         / np.var(aligned, ddof=1))
            market_return = float(np.prod(1 + aligned) - 1)
            adjusted = float(pnl.sum() - beta * market_return * average_exposure)
    realized = float(daily.realized_pnl.sum())
    loss = max(0., -end_unrealized)
    underwater = (loss > .25 * realized if realized > 0 else False) or (
        account_value is not None and loss > 0 and loss > .1 * max(0., account_value))
    return dict(pnl=float(pnl.sum()), realized_pnl=realized,
                trips_closed=len(closed), win_rate=sum(p > 0 for p in net) / len(net) if net else None,
                profit_factor=min(10., wins / losses) if losses else (10. if wins else None),
                max_drawdown=float(np.max(np.maximum.accumulate(equity) - equity)),
                daily_marks_complete=bool(daily.daily_marks_complete.all()),
                start_unrealized_missing=bool(daily.start_unrealized_missing.any()),
                best_trip_share=max(net) / wins if wins else None,
                maker_share=sum(r['px'] * r['sz'] for r in rows if r['crossed'] is False) / notional
                if notional else None,
                twap_share=sum(r['px'] * r['sz'] for r in rows if r.get('twapId') is not None) / notional
                if notional else None,
                median_holding_hours=median(t['holding_hours'] for t in closed) if closed else None,
                distinct_orders_per_active_day=len(orders) / active_days if active_days else 0.,
                active_days=active_days,
                sharpe=float(np.mean(pnl) / std * math.sqrt(365))
                if active_days >= 10 and std > 0 else None,
                profitable_day_share=float(np.mean(pnl > 0)) if active_days >= 10 else None,
                beta=beta, benchmark=benchmark_name, market_adjusted_pnl=adjusted,
                underwater=bool(underwater))
