"""Shared pure wallet input contracts: raw Hyperliquid rows, UTC and USD."""

import math

import pandas as pd

from cdash.sources.hyperliquid import timestamp


def milliseconds(now):
    return timestamp(now).value // 1_000_000


def segment_of(coin):
    return 'equity_macro' if ':' in coin else 'crypto'


def perp_fills(fills, *, now):
    """Deduplicate before every calculation and exclude future and spot fills."""
    unique = {}
    for row in fills:
        if int(row['time']) > milliseconds(now) or row['coin'].startswith('@'):
            continue
        item = dict(row)
        for key in ('px', 'sz', 'startPosition', 'closedPnl', 'fee'):
            item[key] = float(row[key])
            if not math.isfinite(item[key]):
                raise ValueError('Nonfinite fill number')
        if item['side'] not in {'B', 'A'} or item['sz'] <= 0 or item['px'] <= 0:
            raise ValueError('Invalid fill side, size or price')
        unique[str(row['tid'])] = item
    return sorted(unique.values(), key=lambda r: (int(r['time']), int(r['tid'])))


def funding_rows(rows, *, now):
    unique = {}
    for row in rows:
        delta = row['delta']
        if delta['type'] != 'funding' or delta['coin'].startswith('@'):
            continue
        if int(row['time']) <= milliseconds(now):
            value = float(delta['usdc'])
            if not math.isfinite(value):
                raise ValueError('Nonfinite funding amount')
            unique[(int(row['time']), delta['coin'])] = dict(
                time=int(row['time']), coin=delta['coin'], usdc=value)
    return sorted(unique.values(), key=lambda r: (r['time'], r['coin']))


def ts(ms):
    return pd.Timestamp(ms, unit='ms', tz='UTC')


def order_id(row):
    twap = row.get('twapId')
    return f'twap:{twap}' if twap is not None else f"oid:{row['oid']}"
