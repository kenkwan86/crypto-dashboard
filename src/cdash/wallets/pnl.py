"""Calendar-padded wallet PnL, with explicit position-mark coverage.

The scorer supplies segment totals across venues. Endpoints alone give the
correct window total, not historical daily marks: their change is booked on the
last day and marked incomplete. Supply daily_marks for an observed daily curve.
Account values are observations, never inferred from trading PnL (deposits exist).
"""

import pandas as pd

from cdash.sources.hyperliquid import timestamp
from cdash.wallets.common import funding_rows, milliseconds, perp_fills, segment_of, ts


def daily_series(address, fills, funding, *, start, now, segment,
                 end_unrealized, account_value, start_unrealized=None,
                 daily_marks=None, account_values=None):
    start, now = timestamp(start), timestamp(now)
    if start > now or segment not in {'crypto', 'equity_macro'}:
        raise ValueError('Invalid wallet window or segment')
    days = pd.date_range(start.normalize(), now.normalize(), freq='D')
    frame = pd.DataFrame(dict(address=address.lower(), date=days.date, segment=segment,
                              realized_pnl=0., funding_pnl=0., unrealized_pnl=0.,
                              account_value=float('nan'), active=False), index=days)
    for row in perp_fills(fills, now=now):
        if row['time'] >= milliseconds(start) and segment_of(row['coin']) == segment:
            day = ts(row['time']).normalize()
            frame.loc[day, 'realized_pnl'] += row['closedPnl'] - row['fee']
            frame.loc[day, 'active'] = True
    for row in funding_rows(funding, now=now):
        if row['time'] >= milliseconds(start) and segment_of(row['coin']) == segment:
            frame.loc[ts(row['time']).normalize(), 'funding_pnl'] += row['usdc']
    marks = {pd.Timestamp(day).date(): float(value) for day, value in (daily_marks or {}).items()}
    marks[now.date()] = float(end_unrealized)
    previous = 0. if start_unrealized is None else float(start_unrealized)
    for day in days:
        if day.date() in marks:
            value = marks[day.date()]
            frame.loc[day, 'unrealized_pnl'] = value - previous
            previous = value
    for day, value in (account_values or {}).items():
        day = pd.Timestamp(day).date()
        if day in set(days.date):
            frame.loc[pd.Timestamp(day, tz='UTC'), 'account_value'] = value
    frame.loc[days[-1], 'account_value'] = account_value
    frame['start_unrealized_missing'] = start_unrealized is None
    frame['daily_marks_complete'] = all(day.date() in marks for day in days)
    frame['pnl'] = frame.realized_pnl + frame.funding_pnl + frame.unrealized_pnl
    return frame.reset_index(drop=True)
