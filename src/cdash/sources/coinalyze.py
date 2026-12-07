"""Minimal Coinalyze API client (free tier, 40 req/min).

Docs: https://api.coinalyze.net/v1/doc/  Auth: api_key header.
Set COINALYZE_API_KEY in the environment. All timestamps are unix seconds.
"""

from __future__ import annotations

import hashlib
import os
import time

import httpx
import pandas as pd

from cdash.sources.hyperliquid import SourceFailure
from cdash.sources.result import Result

BASE_URL = "https://api.coinalyze.net/v1"
BATCH_SIZE = 20  # max symbols per request
REQUEST_INTERVAL_S = 1.6  # stay under 40 req/min


class CoinalyzeClient:
    def __init__(self, api_key: str | None = None, *, transport=None, sleep=time.sleep):
        self.api_key = api_key or os.environ.get("COINALYZE_API_KEY")
        if not self.api_key:
            raise RuntimeError("COINALYZE_API_KEY is not set")
        self._client = httpx.Client(timeout=30, headers={"api_key": self.api_key}, transport=transport)
        self.sleep = sleep
        self._last_request = 0.0
        self.response_metadata = {}

    def _get(self, path: str, params: dict | None = None):
        for attempt in range(6):
            wait = REQUEST_INTERVAL_S - (time.monotonic() - self._last_request)
            if wait > 0:
                self.sleep(wait)
            response = self._client.get(f"{BASE_URL}{path}", params=params or {})
            self._last_request = time.monotonic()
            if response.status_code == 429:
                retry_after = float(response.headers.get("Retry-After") or 10 * (attempt + 1))
                self.sleep(min(retry_after, 70))
                continue
            response.raise_for_status()
            self.response_metadata = dict(response_bytes=len(response.content),
                                          response_sha256=hashlib.sha256(response.content).hexdigest())
            try:
                return response.json()
            except ValueError:
                raise SourceFailure('Response parse failed', response) from None
        raise RuntimeError(f"coinalyze still rate-limited after retries: {path}")

    def future_markets(self) -> list[dict]:
        return self._get("/future-markets")

    def perp_symbols_for_bases(self, bases: set[str], prefer_aggregated: bool = True) -> dict[str, str]:
        """Map coinalyze market symbol -> base asset, for perps of the given bases.

        With prefer_aggregated, bases that have '.A' (cross-exchange aggregated)
        symbols use only those - far fewer symbols, so far fewer API calls."""
        markets = self.future_markets()
        all_symbols: dict[str, str] = {}
        for market in markets:
            if not market.get("is_perpetual"):
                continue
            base = market.get("base_asset")
            if base in bases and market.get("quote_asset") in {"USDT", "USD", "USDC"}:
                all_symbols[market["symbol"]] = base
        if not prefer_aggregated:
            return all_symbols
        aggregated_bases = {b for s, b in all_symbols.items() if s.endswith(".A")}
        return {s: b for s, b in all_symbols.items()
                if (s.endswith(".A")) or (b not in aggregated_bases)}

    def liquidation_history(self, symbols: list[str], interval: str, start_s: int, end_s: int) -> list[dict]:
        """Returns [{symbol, history: [{t, l, s}]}] with USD-converted long/short totals."""
        results = []
        metadata = []
        for i in range(0, len(symbols), BATCH_SIZE):
            batch = symbols[i : i + BATCH_SIZE]
            results.extend(
                self._get(
                    "/liquidation-history",
                    {
                        "symbols": ",".join(batch),
                        "interval": interval,
                        "from": start_s,
                        "to": end_s,
                        "convert_to_usd": "true",
                    },
                )
            )
            metadata.append(self.response_metadata.copy())
        if metadata:
            # Fingerprint a logical multi-response batch without retaining bodies.
            self.response_metadata = dict(
                response_bytes=sum(m['response_bytes'] for m in metadata),
                response_sha256=metadata[0]['response_sha256'] if len(metadata) == 1
                else hashlib.sha256(''.join(
                    m['response_sha256'] for m in metadata).encode()).hexdigest())
        return results

    def open_interest_history(self, symbols: list[str], interval: str, start_s: int, end_s: int) -> list[dict]:
        """Returns [{symbol, history: [{t, o, h, l, c}]}] in USD."""
        results = []
        metadata = []
        for i in range(0, len(symbols), BATCH_SIZE):
            batch = symbols[i : i + BATCH_SIZE]
            results.extend(
                self._get(
                    "/open-interest-history",
                    {
                        "symbols": ",".join(batch),
                        "interval": interval,
                        "from": start_s,
                        "to": end_s,
                        "convert_to_usd": "true",
                    },
                )
            )
            metadata.append(self.response_metadata.copy())
        if metadata:
            # Fingerprint a logical multi-response batch without retaining bodies.
            self.response_metadata = dict(
                response_bytes=sum(m['response_bytes'] for m in metadata),
                response_sha256=metadata[0]['response_sha256'] if len(metadata) == 1
                else hashlib.sha256(''.join(
                    m['response_sha256'] for m in metadata).encode()).hexdigest())
        return results

    def close(self):
        self._client.close()


def parse_history(payload, mapping, now, *, liquidations):
    """Port v1's valid-history quiet-hour fill; absent or malformed markets stay holes."""
    rows, missing = [], set(mapping)
    current = now.floor('h')
    start = (now - pd.Timedelta(hours=24)).ceil('h')
    for market in payload:
        symbol, history = market['symbol'], market.get('history')
        if symbol not in mapping or not isinstance(history, list):
            continue
        missing.discard(symbol)
        seen = set()
        for point in history:
            ts = pd.Timestamp(point['t'], unit='s', tz='UTC')
            if ts > now or (liquidations and ts >= current):
                continue
            seen.add(ts)
            row = dict(instrument_id='coinalyze:' + mapping[symbol], ts=ts)
            if liquidations:
                row.update(interval='1h', long_usd=point.get('l', 0.0), short_usd=point.get('s', 0.0))
            else:
                row['oi_usd'] = point['c']
            rows.append(row)
        if liquidations:
            for hour in pd.date_range(start, current - pd.Timedelta(hours=1), freq='h'):
                if hour not in seen:
                    rows.append(dict(instrument_id='coinalyze:' + mapping[symbol], ts=hour,
                                     interval='1h', long_usd=0.0, short_usd=0.0))
    if not rows:
        return [], missing
    keys = ['instrument_id', 'ts'] + (['interval'] if liquidations else [])
    values = ['long_usd', 'short_usd'] if liquidations else ['oi_usd']
    frame = pd.DataFrame(rows).groupby(keys, as_index=False)[values].sum()
    frame['source'] = 'coinalyze:valid_history_zero_fill' if liquidations else 'coinalyze_agg'
    return frame.to_dict('records'), missing


def fetch(client, bases, now):
    result = Result()
    mapping = result.attempt('coinalyze:markets', lambda: client.perp_symbols_for_bases(bases))
    if mapping is None:
        return result
    for base in bases - set(mapping.values()):
        result.fail('coinalyze:unlisted:' + base, ValueError())
    start, end = int((now - pd.Timedelta(hours=24)).timestamp()), int(now.timestamp())
    for table, method, liquidations in [
        ('liquidations', client.liquidation_history, True),
        ('market_snapshots', client.open_interest_history, False),
    ]:
        source = 'coinalyze:' + table
        payload = result.attempt(source, lambda method=method: method(list(mapping), '1hour', start, end))
        if payload is None:
            continue
        parsed = result.attempt(source, lambda payload=payload, liquidations=liquidations: parse_history(
            payload, mapping, now, liquidations=liquidations))
        if parsed is None and source in result.errors:
            result.errors[source].update(getattr(client, 'response_metadata', {}))
        if parsed is not None:
            rows, missing = parsed
            result.add(table, rows)
            valid_bases = {mapping[symbol] for symbol in set(mapping) - missing}
            for base in set(mapping.values()) - valid_bases:
                result.fail(source + ':base:' + base, ValueError())
            for symbol in missing:
                result.fail(source + ':' + symbol, ValueError(), severity='warning')
                result.errors[source + ':' + symbol]['message'] = (
                    'Market has no valid liquidation history list' if liquidations
                    else 'Market has no valid open interest history list')
                result.errors[source + ':' + symbol].update(getattr(client, 'response_metadata', {}))
    return result
