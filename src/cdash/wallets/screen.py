"""Daily trading-style screen for ranking candidates: one fills request per wallet.

The stream counts fills, and one order can fill dozens of times, so it cannot tell a
large discretionary trader from a bot. For each candidate this fetches up to one page
(2,000 fills, partial fills at the same time merged) of the last WINDOW_DAYS days and
measures orders per day (distinct order ids), taker share, markets traded and, on
closing orders net of fees, win rate, profit factor and average win and loss.

Hyperliquid keeps only a wallet's most recent 10,000 fills, so a full 7-day page
does not cover the week evenly. When the 7-day page is full, the rate comes from a
second page of the last 24 hours; when that is full too, from the time span that page
covers (`capped`; such a wallet is far above the bot line). Win rate and profit factor
always use the 7-day page. Rates are per active day (days with a fill), and a TWAP
counts as one order. Style: `bot` above BOT_ORDERS_PER_DAY orders a day,
`active` above SWING_ORDERS_PER_DAY, otherwise `swing`. Results are
kept for MAX_AGE and re-used, so a day's run only fetches new or stale candidates.
"""

import logging
import time
from datetime import timedelta

import pandas as pd

from cdash.store import market
from cdash.wallets.common import milliseconds, order_id

LOG = logging.getLogger('cdash.wallets.screen')
WINDOW_DAYS = 7
PAGE = 2000
MAX_AGE = timedelta(days=3)
BOT_ORDERS_PER_DAY = 300
SWING_ORDERS_PER_DAY = 30
MIN_SPAN_DAYS = 1 / 24


def style(orders_per_day):
    if orders_per_day > BOT_ORDERS_PER_DAY:
        return 'bot'
    return 'active' if orders_per_day > SWING_ORDERS_PER_DAY else 'swing'


def frame_of(fills):
    rows = [f for f in fills if not str(f.get('coin', '')).startswith('@')]
    return pd.DataFrame(dict(
        # TWAP slices share a twapId: one decision, not hundreds of orders.
        time=[int(f['time']) for f in rows], oid=[order_id(f) for f in rows],
        coin=[f['coin'] for f in rows], crossed=[bool(f.get('crossed')) for f in rows],
        pnl=[float(f.get('closedPnl') or 0) for f in rows], fee=[float(f.get('fee') or 0) for f in rows]),
        columns=['time', 'oid', 'coin', 'crossed', 'pnl', 'fee'])


def rate(fills, window_days, page, now):
    """Orders per active day from one page. Active days are 24-hour blocks counted back from
    `now` (never more than the window), so a bot that trades on one day cannot average itself
    under the line over seven, and a rolling window is not split by UTC midnight. A full page
    is measured over the span it covers."""
    frame = frame_of(fills)
    if frame.empty:
        return 0., float(window_days)
    if len(fills) < page:
        blocks = ((milliseconds(now) - frame.time) // 86_400_000).clip(lower=0, upper=window_days - 1)
        return frame.oid.nunique() / max(blocks.nunique(), 1), float(window_days)
    span = max((frame.time.max() - frame.time.min()) / 86_400_000, MIN_SPAN_DAYS)
    return frame.oid.nunique() / span, float(span)


def measure(address, fills, now, *, recent=None, window_days=WINDOW_DAYS, page=PAGE):
    """One screen row from the 7-day page and, when that page is full, the last day's page.
    A full page takes the higher of the two rates, so a quiet last day (a weekend for an
    equity bot) never makes a busy wallet look human."""
    frame = frame_of(fills)
    capped = len(fills) >= page
    per_day, span = rate(fills, window_days, page, now)
    if capped and recent is not None:
        day_rate, day_span = rate(recent, 1, page, now)
        if day_rate > per_day:
            per_day, span = day_rate, day_span
    base = dict(address=address.lower(), screened_at=now, window_days=float(window_days),
                fills=len(frame), capped=capped, span_days=span,
                orders_per_day=round(per_day, 1), style=style(per_day), error=None)
    if frame.empty:
        return {**base, 'orders': 0, 'taker_share': None, 'markets': 0, 'closes': 0, 'win_rate': None,
                'profit_factor': None, 'avg_win': None, 'avg_loss': None, 'closed_pnl': 0.}
    frame['net'] = frame.pnl - frame.fee
    closes = frame.loc[frame.pnl != 0].groupby('oid').net.sum().astype(float)
    wins, losses = closes[closes > 0], -closes[closes < 0]
    return {**base, 'orders': int(frame.oid.nunique()), 'taker_share': float(frame.crossed.mean()),
            'markets': int(frame.coin.nunique()), 'closes': int(len(closes)),
            'win_rate': float((closes > 0).mean()) if len(closes) else None,
            'profit_factor': round(float(wins.sum() / losses.sum()), 2) if losses.sum() > 0 else None,
            'avg_win': float(wins.mean()) if len(wins) else None,
            'avg_loss': float(losses.mean()) if len(losses) else None,
            'closed_pnl': float(closes.sum())}


def stale(conn, addresses, now):
    """Candidates without a screen newer than MAX_AGE, oldest first (never screened first)."""
    if not addresses:
        return []
    done = conn.execute('SELECT address, screened_at FROM wallet_screen WHERE address IN (SELECT unnest(?))',
                        [sorted(addresses)]).df()
    when = dict(zip(done.address, done.screened_at, strict=True))
    cutoff = now - MAX_AGE
    good = {a: t for a, t in when.items() if t is not None and not pd.isna(t)}
    todo = [a for a in addresses if a not in good or good[a] <= cutoff]
    # Never screened (or failed) first, then the oldest screens.
    return sorted(todo, key=lambda a: (a in good, good.get(a, now), a))


def fetch(client, addresses, now, *, deadline=None, clock=time.monotonic):
    """Screen rows for the given wallets; stops cleanly at the deadline."""
    start = milliseconds(now - timedelta(days=WINDOW_DAYS))

    def parse(payload):
        if not isinstance(payload, list) or len(payload) > PAGE:
            raise ValueError('Invalid fills page')
        for row in payload:
            int(row['time'])
            row['coin']
        return payload

    results = []
    for address in addresses:
        if deadline is not None and clock() >= deadline:
            LOG.info('Screen deadline reached after %s of %s wallets', len(results), len(addresses))
            break
        try:
            page = client.request('userFillsByTime', parser=parse, user=address.lower(), startTime=start,
                                  endTime=milliseconds(now), aggregateByTime=True)
            recent = None
            if len(page) >= PAGE:
                recent = client.request('userFillsByTime', parser=parse, user=address.lower(),
                                        startTime=milliseconds(now - timedelta(days=1)),
                                        endTime=milliseconds(now), aggregateByTime=True)
            row = measure(address, page, now, recent=recent)
        except Exception as error:  # one wallet's failure must not stop the screen
            LOG.warning('Screen failed for %s: %s', address, error)
            results.append(dict(address=address.lower(), screened_at=None, window_days=float(WINDOW_DAYS),
                                error=f'{type(error).__name__}: {str(error)[:200]}'))
            continue
        results.append(row)
    return results


def write(conn, rows):
    """Keep the newest good screen; a failed fetch never replaces a good result."""
    good = [r for r in rows if not r.get('error')]
    if good:
        market.upsert(conn, 'wallet_screen', pd.DataFrame(good), ['address'])
    failed = [r for r in rows if r.get('error')]
    known = set(conn.execute('SELECT address FROM wallet_screen').df().address) if failed else set()
    fresh = [r for r in failed if r['address'] not in known]
    if fresh:
        market.upsert(conn, 'wallet_screen', pd.DataFrame(fresh), ['address'])
    return len(good), len(failed)


def results(conn):
    """address -> screen row (good screens only)."""
    frame = conn.execute('SELECT * FROM wallet_screen WHERE error IS NULL').df()
    return {row['address']: row for row in frame.to_dict('records')}
