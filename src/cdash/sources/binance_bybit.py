"""v1 ccxt collection, with storage removed and explicit observation time."""

import re
import time

import ccxt
import pandas as pd

from cdash.sources.hyperliquid import timestamp
from cdash.sources.result import Result


def exchanges():
    # Never construct ccxt.hyperliquid; v2 owns its budgeted client.
    return {venue: constructor({
        'enableRateLimit': True,
        'options': {'defaultType': 'swap', 'fetchMarkets': {'types': ['linear']}},
    }) for venue, constructor in [('binance', ccxt.binanceusdm), ('bybit', ccxt.bybit)]}


def interval_hours(value):
    match = re.match(r'(\d+(?:\.\d+)?)', value or '')
    return float(match[1]) if match else None


def parse_funding(entry, instrument_id, now, interval_h, *, settled=False):
    ts = (pd.Timestamp(entry['timestamp'], unit='ms', tz='UTC').floor('h')
          if settled else timestamp(now).floor('h'))
    return dict(instrument_id=instrument_id, ts=ts, rate=entry['fundingRate'],
                interval_h=interval_hours(entry.get('interval')) or interval_h,
                kind='settled' if settled else 'live')


def parse_oi(entry, ticker, instrument_id, now):
    value, amount = entry.get('openInterestValue'), entry.get('openInterestAmount')
    if value is None and amount is not None:
        price = ticker.get('last')
        if price is not None and float(price) > 0:
            value = float(amount) * float(price)
    if value is None:
        raise ValueError('No USD open interest or last price')
    return dict(instrument_id=instrument_id, ts=timestamp(now).floor('h'),
                open_interest=amount, oi_usd=float(value))


def parse_candles(payload, instrument_id, now):
    return [dict(instrument_id=instrument_id, interval='1h', ts=ts,
                 open=o, high=h, low=low, close=c, volume=v)
            for millis, o, h, low, c, v in payload
            if (ts := pd.Timestamp(millis, unit='ms', tz='UTC')) < timestamp(now).floor('h')]


def fetch(exchange, venue, members, now, stale, deadline, *, monotonic=time.monotonic):
    """One venue batch; per-symbol failures do not discard successful symbols."""
    result = Result()
    wanted = {r.exchange_symbol: r.instrument_id for r in members.itertuples()}
    if not wanted:
        return result
    rates = result.attempt(f'{venue}:funding', lambda: exchange.fetch_funding_rates(list(wanted)))
    intervals = {}
    if exchange.has.get('fetchFundingIntervals'):
        lookup = result.attempt(f'{venue}:intervals', exchange.fetch_funding_intervals)
        intervals = {s: interval_hours(e.get('interval')) for s, e in (lookup or {}).items()}
    for symbol, entry in (rates or {}).items():
        if symbol in wanted:
            intervals[symbol] = interval_hours(entry.get('interval')) or intervals.get(symbol)
    tickers = result.attempt(f'{venue}:tickers', lambda: exchange.fetch_tickers(list(wanted))) or {}
    since = int((now - pd.Timedelta(hours=48)).timestamp() * 1000)
    for symbol, instrument_id in wanted.items():
        prefix = f'{venue}:{symbol}'
        entry = (rates or {}).get(symbol)
        if entry is None or entry.get('fundingRate') is None:
            result.fail(prefix + ':funding', ValueError())
        else:
            row = result.attempt(prefix + ':funding', lambda entry=entry, instrument_id=instrument_id, symbol=symbol: parse_funding(
                entry, instrument_id, now, intervals.get(symbol)))
            if row:
                result.add('funding', [row])
        if intervals.get(symbol) is None:
            result.fail(prefix + ':interval', ValueError())
        row = result.attempt(prefix + ':oi', lambda symbol=symbol, instrument_id=instrument_id: parse_oi(
            exchange.fetch_open_interest(symbol), tickers.get(symbol, {}), instrument_id, now))
        if row:
            result.add('market_snapshots', [row])
        if venue == 'binance':
            rows = result.attempt(prefix + ':candles', lambda symbol=symbol, instrument_id=instrument_id: parse_candles(
                exchange.fetch_ohlcv(symbol, timeframe='1h', limit=49), instrument_id, now))
            if rows:
                result.add('candles', rows)
        if instrument_id in stale['funding'] and exchange.has.get('fetchFundingRateHistory'):
            def sweep(symbol=symbol, instrument_id=instrument_id):
                cursor = since
                while True:
                    if monotonic() > deadline:
                        raise TimeoutError('Shared sweep deadline')
                    history = exchange.fetch_funding_rate_history(symbol, since=cursor, limit=1000)
                    for item in history:
                        row = parse_funding(item, instrument_id, now, intervals.get(symbol), settled=True)
                        if now - pd.Timedelta(hours=48) <= row['ts'] <= now:
                            result.add('funding', [row])
                    if len(history) < 1000:
                        break
                    next_cursor = history[-1]['timestamp'] + 1
                    if next_cursor <= cursor:
                        raise ValueError('History did not advance')
                    cursor = next_cursor
            result.attempt(prefix + ':funding_sweep', sweep)
        if venue == 'binance' and instrument_id in stale['market_snapshots']:
            def sweep_oi(symbol=symbol, instrument_id=instrument_id):
                if monotonic() > deadline:
                    raise TimeoutError('Shared sweep deadline')
                history = exchange.fetch_open_interest_history(symbol, '1h', since=since, limit=500)
                for item in history:
                    if item.get('openInterestValue') is not None and item.get('timestamp') is not None:
                        ts = pd.Timestamp(item['timestamp'], unit='ms', tz='UTC').floor('h')
                        if now - pd.Timedelta(hours=48) <= ts <= now:
                            result.add('market_snapshots', [parse_oi(item, {}, instrument_id, ts)])
            result.attempt(prefix + ':oi_sweep', sweep_oi)
    for rows in result.tables.values():
        for row in rows:
            row['source'] = venue
    return result
