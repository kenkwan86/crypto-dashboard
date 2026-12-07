"""Order groups, independent of display thresholds. Recompute from retained fills."""

from collections import defaultdict

from cdash.sources.hyperliquid import timestamp
from cdash.wallets.common import order_id, perp_fills, ts


def label(start, signed_size):
    if start == 0:
        return 'open'
    if start * signed_size > 0:
        return 'add'
    after = start + signed_size
    if abs(after) < 1e-10:
        return 'close'
    return 'flip' if start * after < 0 else 'trim'


def build_prints(address, fills, *, now):
    groups = defaultdict(list)
    for row in perp_fills(fills, now=now):
        groups[order_id(row)].append(row)
    result = []
    for print_id, rows in groups.items():
        first = rows[0]
        if len({(r['coin'], r['side']) for r in rows}) != 1:
            raise ValueError('Order group spans instruments or sides')
        size = sum(r['sz'] for r in rows)
        notional = sum(r['sz'] * r['px'] for r in rows)
        result.append(dict(address=address.lower(), print_id=print_id,
                           instrument='hl:' + first['coin'], side=first['side'], size=size,
                           notional_usd=notional, avg_px=notional / size,
                           first_fill_ts=ts(first['time']), last_fill_ts=ts(rows[-1]['time']),
                           first_seen_at=timestamp(now),
                           label=label(first['startPosition'], size if first['side'] == 'B' else -size)))
    return result
