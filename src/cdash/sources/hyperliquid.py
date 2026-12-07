"""Hyperliquid info requests and pure parsers. Response bodies are never archived."""

import hashlib
import json
import math
import time

import httpx
import pandas as pd

from cdash.ops.budget import Budget

LOW_WEIGHT = {'clearinghouseState', 'l2Book', 'allMids', 'orderStatus',
              'spotClearinghouseState', 'exchangeStatus'}
ITEM_WEIGHT = {'userFills', 'userFillsByTime', 'userFunding', 'fundingHistory',
               'recentTrades', 'historicalOrders', 'twapHistory', 'userTwapSliceFills',
               'userTwapSliceFillsByTime'}
NUMBERS = {'mark_px': 'markPx', 'oracle_px': 'oraclePx', 'mid_px': 'midPx',
           'prev_day_px': 'prevDayPx', 'open_interest': 'openInterest',
           'funding_rate': 'funding', 'premium': 'premium', 'day_ntl_vlm': 'dayNtlVlm'}
COLUMNS = ['instrument_id', 'venue', 'dex', 'coin', 'ts', 'delisted', 'max_leverage',
           *NUMBERS, 'oi_usd', 'funding_interval_h']


def request_weight(kind: str, count: int = 0) -> int:
    base = 2 if kind in LOW_WEIGHT else 60 if kind == 'userRole' else 20
    divisor = 20 if kind in ITEM_WEIGHT else 60 if kind == 'candleSnapshot' else None
    return base + (math.ceil(count / divisor) if divisor else 0)


def parse_perp_dexs(payload) -> list[str]:
    if not isinstance(payload, list) or not payload or payload[0] is not None:
        raise ValueError('Expected main venue sentinel')
    names = ['']
    for item in payload[1:]:
        name = item['name']
        if not isinstance(name, str) or not name or ':' in name or name in names:
            raise ValueError('Invalid venue name')
        names.append(name)
    return names


def timestamp(value):
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        raise ValueError('Timestamp must include a timezone')
    return ts.tz_convert('UTC')


def parse_meta_ctxs(payload, dex: str, ts) -> pd.DataFrame:
    ts = timestamp(ts)
    if not isinstance(payload, list) or len(payload) != 2:
        raise ValueError('Expected metadata and contexts')
    universe, contexts = payload[0]['universe'], payload[1]
    if len(universe) != len(contexts):
        raise ValueError('Metadata and context lengths differ')
    rows = []
    for meta, ctx in zip(universe, contexts, strict=True):
        coin = meta['name']
        if not isinstance(coin, str) or not coin or (
            dex and not coin.startswith(dex + ':')
        ) or (not dex and ':' in coin):
            raise ValueError('Coin does not match venue')
        delisted = meta.get('isDelisted', False)
        if not isinstance(delisted, bool):
            raise ValueError('Invalid delisted flag')
        row = dict(instrument_id='hl:' + coin, venue='hl', dex=dex or 'main',
                   coin=coin, ts=ts, delisted=delisted, max_leverage=float(meta['maxLeverage']))
        for column, key in NUMBERS.items():
            value = ctx[key] if key not in {'midPx', 'premium'} else ctx.get(key)
            row[column] = None if value is None else float(value)
        if any(value is not None and not math.isfinite(value)
               for value in [row['max_leverage'], *(row[k] for k in NUMBERS)]):
            raise ValueError('Nonfinite market number')
        if row['mark_px'] is None or row['open_interest'] is None:
            raise ValueError('Missing mark or open interest')
        row['oi_usd'] = row['open_interest'] * row['mark_px']
        row['funding_interval_h'] = 1
        rows.append(row)
    frame = pd.DataFrame(rows, columns=COLUMNS)
    if frame.instrument_id.duplicated().any():
        raise ValueError('Duplicate markets')
    return frame


class SourceFailure(Exception):
    """Safe diagnostics only, never exception text or server bodies."""

    def __init__(self, message, response=None):
        super().__init__(message)
        self.response_bytes = len(response.content) if response is not None else None
        self.response_sha256 = (hashlib.sha256(response.content).hexdigest()
                                if response is not None else None)


class Hyperliquid:
    def __init__(self, budget: Budget, *, transport=None, sleep=time.sleep, attempts=3):
        self.budget, self.sleep, self.attempts = budget, sleep, attempts
        if attempts < 1:
            raise ValueError('At least one attempt is required')
        self.http = httpx.Client(timeout=30, transport=transport)

    def close(self):
        self.http.close()

    def request(self, kind, *, parser=lambda value: value, **parameters):
        for attempt in range(self.attempts):
            if hasattr(self.budget, 'begin_request'):
                self.budget.begin_request(kind)
            self.budget.take(request_weight(kind))
            try:
                if kind == 'leaderboard':
                    response = self.http.get(
                        'https://stats-data.hyperliquid.xyz/Mainnet/leaderboard', timeout=120)
                else:
                    response = self.http.post('https://api.hyperliquid.xyz/info',
                                              json={'type': kind, **parameters})
            except httpx.TransportError:
                if attempt + 1 == self.attempts:
                    raise SourceFailure('Transport failed') from None
                self.sleep(2 ** attempt)
                continue
            if response.status_code == 429:
                try:
                    retry_after = float(response.headers.get('Retry-After', '0'))
                    if not math.isfinite(retry_after) or retry_after < 0:
                        retry_after = None
                except ValueError:
                    retry_after = None
                self.budget.backoff_429(attempt, retry_after)
            elif response.status_code >= 500:
                self.sleep(2 ** attempt)
            elif response.is_success:
                try:
                    payload = response.json()
                    extra = request_weight(kind, len(payload)) - request_weight(kind)
                    if extra:
                        self.budget.take(extra)
                    return parser(payload)
                except (ValueError, TypeError, KeyError, IndexError, OverflowError):
                    raise SourceFailure('Response parse failed', response) from None
            else:
                raise SourceFailure(f'HTTP {response.status_code}', response)
            if attempt + 1 == self.attempts:
                raise SourceFailure(f'HTTP {response.status_code}', response)
        raise AssertionError('Unreachable')

    def fetch_perp_dexs(self):
        return self.request('perpDexs', parser=parse_perp_dexs)

    def fetch_meta_ctxs(self, dex, ts):
        return self.request('metaAndAssetCtxs', dex=dex,
                            parser=lambda payload: parse_meta_ctxs(payload, dex, ts))

    def fetch_oi_caps(self, dex):
        def parse(payload):
            if not isinstance(payload, list) or not all(isinstance(x, str) for x in payload):
                raise ValueError('Expected capped coin names')
            if any((dex and not x.startswith(dex + ':')) or (not dex and ':' in x)
                   for x in payload):
                raise ValueError('Capped coin does not match venue')
            return set(payload)
        return self.request('perpsAtOpenInterestCap', dex=dex, parser=parse)

    def fetch_leaderboard(self, now):
        return self.request('leaderboard', parser=lambda payload: parse_leaderboard(payload, now))


def parse_leaderboard(payload, now):
    now = timestamp(now)
    rows = []
    for item in payload['leaderboardRows']:
        windows = {window: {field: None if perf.get(field) is None else float(perf[field])
                            for field in ('pnl', 'roi', 'vlm')}
                   for window, perf in item.get('windowPerformances', [])}
        rows.append(dict(date=now.date(), address=item['ethAddress'].lower(), observed_at=now,
                         display_name=item.get('displayName'),
                         account_value=None if item.get('accountValue') is None
                         else float(item['accountValue']), windows=json.dumps(windows),
                         source='hyperliquid:leaderboard'))
    return rows
