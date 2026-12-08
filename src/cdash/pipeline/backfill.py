"""Budgeted historical requests with short, resumable per-coin write batches."""

import math

import pandas as pd

from cdash.config import load_instruments
from cdash.ops.budget import Budget
from cdash.ops.locks import run_lock
from cdash.pipeline.jobs import execute
from cdash.sources.hyperliquid import Hyperliquid, timestamp
from cdash.sources.result import Result
from cdash.store import market


def milliseconds(ts):
    return int(timestamp(ts).timestamp() * 1000)


def number(value):
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('Nonfinite historical value')
    return value


def funding_pages(client, coin, start, end):
    """Inclusive last-time paging; repeated boundary rows are keyed before writing."""
    while start <= end:
        payload = client.request('fundingHistory', coin=coin, startTime=start, endTime=end)
        rows = {}
        for item in payload:
            time = int(item['time'])
            if item['coin'] != coin or not start <= time <= end:
                raise ValueError('Funding outside requested coin or time window')
            rows[time] = dict(instrument_id='hl:' + coin, ts=pd.to_datetime(time, unit='ms', utc=True),
                              rate=number(item['fundingRate']), premium=number(item['premium']),
                              interval_h=1, kind='settled', source='hyperliquid:fundingHistory')
        if not rows:
            return
        yield list(rows.values())
        last = max(rows)
        if last <= start or last >= end:
            return
        start = last


def candle_pages(client, coin, interval, start, end):
    """Walk backwards in windows of at most 5,000 candle opens, down to listing."""
    step = 3_600_000 if interval == '1h' else 86_400_000
    end = end // step * step - 1  # only completed candles
    while end >= start:
        lower = max(start, (end // step - 4999) * step)
        payload = client.request('candleSnapshot', req=dict(
            coin=coin, interval=interval, startTime=lower, endTime=end))
        rows = {}
        if len(payload) > 5000:
            raise ValueError('Candle cap exceeded')
        for item in payload:
            time = int(item['t'])
            if item['s'] != coin or item['i'] != interval or not lower <= time <= end:
                raise ValueError('Candle outside requested coin, interval or time window')
            if int(item['T']) > end:
                raise ValueError('Incomplete candle')
            rows[time] = dict(instrument_id='hl:' + coin, interval=interval,
                              ts=pd.to_datetime(time, unit='ms', utc=True),
                              **{name: number(item[key]) for name, key in
                                 [('open', 'o'), ('high', 'h'), ('low', 'l'),
                                  ('close', 'c'), ('volume', 'v')]},
                              source='hyperliquid:candleSnapshot')
        if not rows:
            return
        yield list(rows.values())
        end = lower - 1


def backfill(paths, now, *, kind, days=None, coins=None, interval='1h', hl=None, emit=print):
    now = timestamp(now)
    if kind not in {'funding', 'candles'} or interval not in {'1h', '1d'}:
        raise ValueError('Unsupported history request')
    if days is not None and days <= 0:
        raise ValueError('Days must be positive')
    paths.ensure()
    job = f'backfill-hl-{kind}'
    with run_lock(paths, job):
        with market.write_session(paths, job) as conn:
            market.run_migrations(conn)
        with market.connect(paths) as conn:
            instruments = dict(conn.execute(
                "SELECT instrument_id, listed_at FROM instruments WHERE venue='hl'"
            ).fetchall())
            newest = dict(conn.execute(
                "SELECT instrument_id, max(ts) FROM funding WHERE kind='settled' AND ts <= ? "
                "GROUP BY instrument_id", [now]).fetchall())
        for key in load_instruments().instruments:
            if key.startswith('hl:'):
                instruments.setdefault(key, None)
        if coins:
            selected = {coin if coin.startswith('hl:') else 'hl:' + coin for coin in coins}
            unknown = selected - instruments.keys()
            if unknown:
                raise ValueError('Unknown instruments: ' + ', '.join(sorted(unknown)))
            instruments = {key: value for key, value in instruments.items() if key in selected}
        client = hl if hl is not None else Hyperliquid(Budget(paths, priority="bulk", part="backfill"))
        codes = []
        try:
            for instrument_id in sorted(instruments):
                start = 0 if days is None else milliseconds(now - pd.Timedelta(days=days))
                if kind == 'funding' and instrument_id in newest:
                    start = max(start, milliseconds(newest[instrument_id]))
                if kind == 'candles':
                    # Current listed_at records discovery, not the exchange listing date.
                    if interval == '1h':
                        start = max(start, milliseconds(now.floor('h') - pd.Timedelta(hours=5000)))
                coin = instrument_id.removeprefix('hl:')

                def fetch(coin=coin, start=start):
                    result = Result()
                    try:
                        pages = (funding_pages(client, coin, start, milliseconds(now))
                                 if kind == 'funding' else
                                 candle_pages(client, coin, interval, start, milliseconds(now)))
                        for rows in pages:
                            result.add(kind, rows)
                        if not result.tables:
                            result.fail('hl:' + coin, ValueError())
                    except Exception as error:
                        result.fail('hl:' + coin, error)
                    return [('hl:' + coin, result)]

                # Rows land now; the next tick or hourly collect publishes them at a current cutoff.
                code = execute(paths, job + '-batch', now, fetch, publish_generation=False)
                codes.append(code)
                emit(f'Hyperliquid {coin} {kind}; as of {now.isoformat()}; exit {code}')
        finally:
            if hl is None:
                client.close()
        return 3 if any(codes) else 0
