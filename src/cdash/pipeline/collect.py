"""Hourly reference funding, OI, candles and Coinalyze aggregates."""

import time

import pandas as pd

from cdash.ops.budget import Budget
from cdash.pipeline.jobs import execute
from cdash.sources import binance_bybit, coinalyze
from cdash.sources.hyperliquid import Hyperliquid, timestamp
from cdash.sources.result import Result
from cdash.store import market
from cdash.universe import latest_members
from cdash.wallets import follow


def sweep_candidates(conn, table, members, now):
    """v1 per-symbol 90-minute freshness and Binance's 47-hour OI coverage check."""
    recent = conn.execute(f"""
        SELECT instrument_id, max(ts), count(DISTINCT ts) FROM {market.identifier(table)}
        WHERE ts >= ? AND ts <= ? GROUP BY instrument_id
    """, [now - pd.Timedelta(hours=48), now]).fetchall()
    good = {key for key, latest, hours in recent
            if latest >= now - pd.Timedelta(minutes=90)
            and (table != 'market_snapshots' or hours >= 47)}
    return set(members.instrument_id) - good


def collect(paths, now, *, exchanges=None, coinalyze_client=None, hl=None):
    now = timestamp(now)

    def wallet_sweep(deadline=None):
        wallet_client = hl or Hyperliquid(Budget(paths, priority='hourly', part='collect-wallet-sweep'))
        try:
            # Time-boxed like the tick: deferred wallets keep their cursor for the next sweep.
            return follow.fetch(paths, now, wallet_client, [], hourly=True, deadline=deadline)
        finally:
            if hl is None:
                wallet_client.close()

    def fetch():
        deadline = time.monotonic() + 600
        with market.connect(paths) as conn:
            members = latest_members(conn, now)
            stale = {table: sweep_candidates(conn, table, members, now)
                     for table in ('funding', 'market_snapshots')}
        if members.empty:
            result = Result()
            result.fail('universe', ValueError('Universe missing; run universe first'))
            return [('universe', result), ('wallet_follow', wallet_sweep())]
        clients = exchanges if exchanges is not None else binance_bybit.exchanges()
        batches = []
        for venue, exchange in clients.items():
            if venue not in {'binance', 'bybit'}:
                continue
            result = Result()
            fetched = result.attempt(venue, lambda exchange=exchange, venue=venue: binance_bybit.fetch(
                exchange, venue, members[members.venue == venue], now, stale, deadline))
            batches.append((venue, fetched if fetched is not None else result))
        result = Result()
        owned = coinalyze_client is None
        client = coinalyze_client or result.attempt('coinalyze:key', coinalyze.CoinalyzeClient)
        if client is None and 'coinalyze:key' in result.errors:
            result.errors['coinalyze:key']['message'] = 'COINALYZE_API_KEY is not set'
        if client is not None:
            try:
                bases = set(members.loc[members.venue == 'coinalyze', 'legacy_symbol'])
                fetched = result.attempt('coinalyze', lambda: coinalyze.fetch(client, bases, now.floor('h')))
                if fetched is not None:
                    result = fetched
            finally:
                if owned:
                    client.close()
        batches.append(('coinalyze', result))
        batches.append(('wallet_follow', wallet_sweep(deadline)))
        return batches

    return execute(paths, 'collect', now, fetch)
