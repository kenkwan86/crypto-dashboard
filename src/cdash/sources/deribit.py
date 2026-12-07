"""Deribit v1 hourly DVOL and chain parsing, without parquet writes."""

from datetime import UTC, datetime

import httpx
import pandas as pd

from cdash.sources.hyperliquid import SourceFailure, timestamp
from cdash.sources.result import Result

URL = 'https://www.deribit.com/api/v2/public/'


def parse_dvol(payload, currency, now):
    # v1 excludes the last (forming) candle; additionally enforce the supplied cutoff.
    return [dict(currency=currency, ts=ts, open=o, high=h, low=low, close=c,
                 source='deribit')
            for millis, o, h, low, c in payload['result']['data'][:-1]
            if (ts := pd.Timestamp(millis, unit='ms', tz='UTC')) < now.floor('h')]


def parse_chain(payload, currency, captured_at):
    captured_at = timestamp(captured_at)
    rows = []
    for item in payload['result']:
        name = item['instrument_name']
        parts = name.split('-')
        if len(parts) != 4 or item.get('mark_iv') is None:
            continue
        rows.append(dict(instrument=name, ts=captured_at, snapshot_day=captured_at.floor('D'),
                         currency=currency, legacy_expiry=parts[1],
                         expiry=pd.to_datetime(parts[1], format='%d%b%y', utc=True),
                         strike=float(parts[2]), option_type=parts[3], source='deribit',
                         **{key: item.get(key) for key in
                            ('mark_iv', 'open_interest', 'underlying_price', 'volume')}))
    return rows


class Deribit:
    def __init__(self, *, transport=None, clock=lambda: datetime.now(UTC)):
        self.http = httpx.Client(timeout=30, transport=transport)
        self.clock = clock

    def close(self):
        self.http.close()

    def get(self, endpoint, *, parser, **params):
        response = self.http.get(URL + endpoint, params=params)
        response.raise_for_status()
        try:
            return parser(response.json())
        except (ValueError, TypeError, KeyError, IndexError, OverflowError):
            raise SourceFailure('Response parse failed', response) from None

    def fetch(self, now):
        result = Result()
        for currency in ('BTC', 'ETH'):
            dvol = result.attempt('deribit:dvol:' + currency, lambda currency=currency: self.get(
                'get_volatility_index_data', parser=lambda payload: parse_dvol(payload, currency, now),
                currency=currency, resolution=3600,
                start_timestamp=int((now - pd.Timedelta(days=3)).timestamp() * 1000),
                end_timestamp=int(now.timestamp() * 1000)))
            if dvol is not None:
                result.add('options_dvol', dvol)
                if not dvol:
                    result.fail('deribit:dvol:' + currency, ValueError())
            def chain(currency=currency):
                return self.get('get_book_summary_by_currency', currency=currency, kind='option',
                                parser=lambda payload: parse_chain(payload, currency, self.clock()))
            rows = result.attempt('deribit:chain:' + currency, chain)
            if rows is not None:
                result.add('options_chain', rows)
                if not rows:
                    result.fail('deribit:chain:' + currency, ValueError())
        return result
