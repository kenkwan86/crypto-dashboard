"""Calendar-padded wallet PnL, with explicit position-mark coverage.

The scorer uses marked_series to reconstruct inventory from fills and hourly
market marks. daily_series retains the endpoint-based research helper contract.

In the legacy daily_series helper, endpoints alone give the correct window
total, not historical daily marks: their change is booked on the last day and
marked incomplete. Supply daily_marks for an observed daily curve.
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


def hourly_marks(conn, coins, *, start, now):
    """Keep snapshot and candle paths separate; closed candles mark their end hour."""
    result = {}
    for coin in sorted(coins):
        paths = {}
        for name, query in (
            ('market_snapshots', '''SELECT ts, mark_px, source FROM market_snapshots
                WHERE instrument_id=? AND ts>=? AND ts<=? AND ts=date_trunc('hour',ts)
                ORDER BY ts'''),
            ('HL 1h candle closes', '''SELECT ts + INTERVAL 1 HOUR, close, source FROM candles
                WHERE instrument_id=? AND interval='1h' AND ts + INTERVAL 1 HOUR>=?
                AND ts + INTERVAL 1 HOUR<=? ORDER BY ts'''),
        ):
            rows = conn.execute(query, ['hl:' + coin, start.floor('h'), now]).fetchall()
            paths[name] = {timestamp(t): (float(p), source or name) for t, p, source in rows
                           if p is not None and pd.notna(p) and 0 < p < float('inf')}
        result[coin] = paths
    return result


def marked_series(address, fills, funding, positions, marks, *, start, now,
                  segment, account_value):
    """Reconstruct signed inventory and mark it on an hourly UTC grid.

    A fill is valued against its hour's mark; the post-fill inventory earns the
    next hourly price change. This telescopes to realized + delta unrealized.
    The partial last hour uses its opening mark, explicitly reported as mark_as_of.
    Missing observations stay NaN, never zero or a carried-forward price.
    """
    start, now = timestamp(start), timestamp(now)
    frame = daily_series(address, fills, funding, start=start, now=now, segment=segment,
                         end_unrealized=0, start_unrealized=0, account_value=account_value)
    frame.index = pd.to_datetime(frame.date, utc=True)
    trading = pd.Series(0., index=frame.index)
    trades = [r for r in perp_fills(fills, now=now)
              if r['time'] >= milliseconds(start) and segment_of(r['coin']) == segment]
    current = {p['instrument'].removeprefix('hl:'): float(p['size']) for p in positions
               if segment_of(p['instrument'].removeprefix('hl:')) == segment}
    gaps, sources = [], {}
    hours = pd.date_range(start.floor('h'), now.floor('h'), freq='h')
    exposure = pd.Series(0., index=hours)
    for coin in sorted(set(current) | {r['coin'] for r in trades}):
        rows = [r for r in trades if r['coin'] == coin]
        position = rows[0]['startPosition'] if rows else current[coin]
        by_hour, inventory, required = {}, {}, set()
        coin_gaps = []
        for row in rows:
            by_hour.setdefault(ts(row['time']).floor('h'), []).append(row)
        for hour in hours:
            for row in by_hour.get(hour, []):
                if abs(position - row['startPosition']) > 1e-8 * max(1, abs(position)):
                    coin_gaps.append(f'{coin}: coverage_gap at fill {row["tid"]}')
                position += row['sz'] * (1 if row['side'] == 'B' else -1)
                required.add(hour)
            inventory[hour] = position
            if abs(position) > 1e-10 and hour < hours[-1]:
                required.update((hour, hour + pd.Timedelta(hours=1)))
        if abs(position - current.get(coin, 0.)) > 1e-8 * max(1, abs(position)):
            coin_gaps.append(f'{coin}: coverage_gap at clearinghouseState end '
                             f'(path {position:g}, current {current.get(coin, 0.):g})')
        # Select one complete family, preferring hourly snapshots. Never splice
        # candle closes into a snapshot series. On failure retain the best coverage.
        choices = marks.get(coin, {})
        name = min(choices, key=lambda name: len(required - choices[name].keys()),
                   default=None)
        prices = choices[name] if name else {}
        sources[coin] = dict(series=name, sources=sorted({prices[h][1] for h in required if h in prices}))
        missing = sorted(required - prices.keys())
        if missing:
            coin_gaps.append(f'{coin}: missing hourly marks {missing[0].isoformat()} through '
                             f'{missing[-1].isoformat()} ({len(missing)} hours)')
        gaps.extend(coin_gaps)
        for hour in hours:
            if abs(inventory[hour]) > 1e-10:
                exposure.loc[hour] += (abs(inventory[hour]) * prices[hour][0]
                                       if hour in prices else float('nan'))
            day = hour.normalize()
            for row in by_hour.get(hour, []):
                delta = row['sz'] * (1 if row['side'] == 'B' else -1)
                trading.loc[day] += (delta * (prices[hour][0] - row['px']) - row['fee']
                                     if hour in prices else float('nan'))
            if abs(inventory[hour]) > 1e-10 and hour < hours[-1]:
                end = hour + pd.Timedelta(hours=1)
                trading.loc[day] += (inventory[hour] * (prices[end][0] - prices[hour][0])
                                     if hour in prices and end in prices else float('nan'))
        if any('coverage_gap' in gap for gap in coin_gaps):
            trading[:] = float('nan')
    frame['unrealized_pnl'] = trading - frame.realized_pnl
    frame['pnl'] = trading + frame.funding_pnl
    frame['start_unrealized_missing'] = False
    frame['daily_marks_complete'] = not gaps
    provenance = '; '.join(f"{coin}: {value['series']} ({', '.join(value['sources'])})"
                           for coin, value in sources.items())
    return frame.reset_index(drop=True), dict(
        coverage_gaps=gaps, mark_sources=sources, mark_as_of=now.floor('h').isoformat(),
        average_exposure=float(exposure.mean()) if not gaps and exposure.notna().all() else None,
        coverage_note=('; '.join(gaps) if gaps else
                       'Position path with hourly marks; partial final hour valued at its opening mark')
                       + ('; ' + provenance if provenance else ''))
