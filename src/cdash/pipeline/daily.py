"""Daily options capture, leaderboard and reference-universe check."""

from cdash.ops.budget import Budget
from cdash.pipeline.jobs import execute
from cdash.sources.deribit import Deribit
from cdash.sources.hud_closes import fetch_closes
from cdash.sources.hyperliquid import Hyperliquid, timestamp
from cdash.sources.result import Result
from cdash.universe import fetch_universe, instrument


def daily(paths, now, *, deribit=None, hl=None, exchanges=None, hud=None):
    now = timestamp(now)

    def fetch():
        batches = []
        result = Result()
        client = deribit if deribit is not None else Deribit()
        try:
            fetched = result.attempt('deribit', lambda: client.fetch(now))
            if fetched is not None:
                result = fetched
            if any(result.tables.values()):
                result.add('instruments', [instrument('deribit', c, now) for c in ('BTC', 'ETH')])
        finally:
            if deribit is None:
                client.close()
        batches.append(('deribit', result))
        result = Result()
        client = hl if hl is not None else Hyperliquid(Budget(paths, priority="hourly", part="daily"))
        try:
            rows = result.attempt('hl:leaderboard', lambda: client.fetch_leaderboard(now))
            if rows is not None:
                result.add('leaderboard_daily', rows)
                if not rows:
                    result.fail('hl:leaderboard', ValueError())
        finally:
            if hl is None:
                client.close()
        batches.append(('hl:leaderboard', result))
        result = Result()
        fetched = result.attempt('universe', lambda: fetch_universe(paths, now, exchanges))
        batches.append(('universe', fetched if fetched is not None else result))
        batches.append(('hud:closes', (hud or fetch_closes)(now)))
        # Phase 4b hook: Tradytics flow.
        return batches

    return execute(paths, 'daily', now, fetch)
