"""Flat-to-flat trips. Flip fees split by size; closed PnL belongs to the close.

Funding uses [open, close) intervals: at a flip timestamp it belongs to the new
trip, never both. Partial entry VWAP and holding hours are unknown (None).
Coverage gaps end the current trip at its last observed fill, with unknown
holding time; the next observed trip is partial. Neither enters trip statistics.
"""

from collections import defaultdict

from cdash.wallets.common import funding_rows, milliseconds, perp_fills, ts


class TripResult(list):
    """Trips plus counts of observed position discontinuities by instrument."""

    def __init__(self):
        super().__init__()
        self.gaps = {}


def round_trips(address, fills, funding=(), *, now):
    groups = defaultdict(list)
    for row in perp_fills(fills, now=now):
        groups[row['coin']].append(row)
    funds = funding_rows(funding, now=now)
    result = TripResult()
    for coin, rows in groups.items():
        current = None
        expected = None
        previous_time = None

        def new(row, position, coin=coin):
            partial = position != 0
            return dict(address=address.lower(), instrument='hl:' + coin,
                        open_ts=ts(row['time']), open_tid=str(row['tid']) + (':carry' if partial else ':entry'), close_ts=None, partial=partial,
                        coverage_gap=False,
                        side='long' if (position or (1 if row['side'] == 'B' else -1)) > 0 else 'short',
                        max_size=abs(position), realized_pnl=0., fees=0.,
                        entry_size=0., entry_value=0., exit_size=0., exit_value=0.)

        for row in rows:
            start = row['startPosition']
            signed = row['sz'] * (1 if row['side'] == 'B' else -1)
            after = start + signed
            if abs(after) < 1e-10:
                after = 0.
            if expected is not None and abs(start - expected) > 1e-8 * max(1, abs(start)):
                instrument = 'hl:' + coin
                result.gaps[instrument] = result.gaps.get(instrument, 0) + 1
                if current is not None:
                    current['close_ts'] = ts(previous_time)
                    current['coverage_gap'] = True
                    result.append(current)
                current = new(row, start)
                current['partial'] = True
            expected = after
            previous_time = row['time']
            if current is None:
                current = new(row, start)
            closing = min(abs(start), row['sz']) if start * signed < 0 else 0.
            opening = row['sz'] - closing
            current['realized_pnl'] += row['closedPnl']
            if closing:
                current['exit_size'] += closing
                current['exit_value'] += closing * row['px']
                current['fees'] += row['fee'] * closing / row['sz']
            if closing and (after == 0 or start * after < 0):
                current['close_ts'] = ts(row['time'])
                result.append(current)
                current = None
            if opening:
                if current is None:
                    current = new(row, 0)
                current['entry_size'] += opening
                current['entry_value'] += opening * row['px']
                current['fees'] += row['fee'] * opening / row['sz']
                current['max_size'] = max(current['max_size'], abs(after))
        if current is not None:
            result.append(current)
    for trip in result:
        end = trip['close_ts']
        trip['entry_vwap'] = (trip['entry_value'] / trip['entry_size']
                              if trip['entry_size'] and not trip['partial'] else None)
        trip['exit_vwap'] = trip['exit_value'] / trip['exit_size'] if trip['exit_size'] else None
        trip['holding_hours'] = ((end - trip['open_ts']).total_seconds() / 3600
                                 if end is not None and not trip['partial']
                                 and not trip['coverage_gap'] else None)
        trip['funding'] = sum(r['usdc'] for r in funds
                              if 'hl:' + r['coin'] == trip['instrument']
                              and milliseconds(trip['open_ts']) <= r['time']
                              and (r['time'] < milliseconds(end) if end is not None
                                   else r['time'] <= milliseconds(now)))
        for key in ('entry_size', 'entry_value', 'exit_size', 'exit_value'):
            del trip[key]
    return result
