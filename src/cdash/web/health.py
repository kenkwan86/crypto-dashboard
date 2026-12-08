"""Provider summaries; job and per-market details stay on Health."""
import pandas as pd

PROVIDERS = ('Hyperliquid', 'Binance', 'Bybit', 'Coinalyze', 'Deribit', 'HUD closes', 'Wallet stream', 'Leaderboard',
             'Daily jobs')


WALLET_REQUESTS = 'Wallet requests (per wallet)'


def provider(name):
    name = name.lower()
    if name in {'universe', 'rank'}:
        return 'Daily jobs'
    for prefix, label in [('hl:leaderboard', 'Leaderboard'), ('hl:', 'Hyperliquid'),
                          ('hud:', 'HUD closes'), ('binance', 'Binance'), ('bybit', 'Bybit'),
                          ('coinalyze', 'Coinalyze'), ('deribit', 'Deribit'), ('wallet', 'Wallet stream')]:
        if name.startswith(prefix):
            return label
    return 'Other'



def summaries(sources, now):
    groups = {label: [] for label in PROVIDERS}
    for item in sources:
        name = item['source'].lower()
        # Per-wallet request errors are listed on Data health, but they do not colour a chip:
        # the Wallet stream chip tracks the stream and the follow job.
        if name.startswith(('wallet-position:', 'wallet-fills:', 'wallet-follow:')):
            groups.setdefault(WALLET_REQUESTS, []).append(item)
            continue
        if name == 'budget':  # request-weight accounting, not a data source
            continue
        if not name.startswith('backfill-'):
            groups.setdefault(provider(item['source']), []).append(item)
    chips = []
    for label in groups:
        if label == WALLET_REQUESTS:
            continue
        current = groups[label]
        statuses, good = [], []
        for item in current:
            status = item.get('status', 'unknown')
            stamp = item.get('last_good_at')
            if stamp:
                ts = pd.Timestamp(stamp)
                good.append(ts)
                grace = 48 * 60 if label in {'Deribit', 'HUD closes', 'Leaderboard', 'Daily jobs'} else 15 if label in {'Hyperliquid', 'Wallet stream'} else 120
                if pd.Timestamp(now) - ts > pd.Timedelta(minutes=grace) and status == 'ok':
                    status = 'stale'
            elif status == 'ok':
                status = 'unknown'
            statuses.append(status)
        severity = {'ok': 0, 'unknown': 1, 'warning': 2, 'stale': 3, 'busy': 4, 'degraded': 4, 'failed': 5}
        worst = max(statuses, key=lambda s: severity.get(s, 2)) if statuses else 'unknown'
        chips.append(dict(source=label, status=worst, last_good_at=max(good) if good else None))
    return chips, groups
