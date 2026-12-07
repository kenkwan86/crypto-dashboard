"""Hourly funding estimate using observed positions, rates and contemporaneous prices.

A positive rate charges longs. Positions are after fills at the funding boundary.
Missing rates, prices or discontinuous fills trigger a named userFunding fallback.
"""

import math

import pandas as pd

from cdash.wallets.common import milliseconds, perp_fills


def estimate_funding(conn, fills, *, start, now):
    rows = perp_fills(fills, now=now)
    result, missing = [], set()
    for coin in sorted({r['coin'] for r in rows}):
        trades = [r for r in rows if r['coin'] == coin]
        instrument = 'hl:' + coin
        rates = dict(conn.execute('''SELECT ts, rate FROM funding WHERE instrument_id=?
            AND interval_h=1 AND ts>=? AND ts<=?''', [instrument, start, now]).fetchall())
        prices = conn.execute('''SELECT ts, coalesce(oracle_px,mark_px) FROM market_snapshots
            WHERE instrument_id=? AND ts>=? AND ts<=?
            UNION ALL SELECT ts + INTERVAL 1 HOUR, close FROM candles
            WHERE instrument_id=? AND interval='1h' AND ts>=? AND ts + INTERVAL 1 HOUR<=?
            ORDER BY 1''', [instrument, start-pd.Timedelta(hours=1), now,
                           instrument, start-pd.Timedelta(hours=1), now]).fetchall()
        prices = [(t, p) for t, p in prices if p is not None and math.isfinite(p) and p > 0]
        position, index, price_index = trades[0]['startPosition'], 0, 0
        expected = position
        for trade in trades:
            if abs(trade['startPosition'] - expected) > 1e-8 * max(1, abs(expected)):
                missing.add(coin + ': position_gap')
            expected = trade['startPosition'] + trade['sz'] * (1 if trade['side'] == 'B' else -1)
        for hour in pd.date_range(start.ceil('h'), now.floor('h'), freq='h'):
            while index < len(trades) and trades[index]['time'] <= milliseconds(hour):
                trade = trades[index]
                position = trade['startPosition'] + trade['sz'] * (1 if trade['side'] == 'B' else -1)
                index += 1
            if abs(position) < 1e-10:
                continue
            rate = rates.get(hour)
            while price_index < len(prices) and prices[price_index][0] <= hour:
                price_index += 1
            price = prices[price_index-1] if price_index else None
            if rate is None or not math.isfinite(rate):
                missing.add(coin + ': funding_rate')
                continue
            if price is None or price[0] < hour-pd.Timedelta(hours=1):
                missing.add(coin + ': hourly_price')
                continue
            result.append(dict(time=milliseconds(hour), source='estimated_from_positions',
                               delta=dict(type='funding', coin=coin,
                                          usdc=-position*price[1]*rate)))
    return result, sorted(missing)
