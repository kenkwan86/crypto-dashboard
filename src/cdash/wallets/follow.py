"""Bounded wallet following. Read inputs and fetch without holding the writer lock."""

import hashlib
import json
import time

import pandas as pd

from cdash.sources.result import Result
from cdash.store import market
from cdash.wallets.common import milliseconds, perp_fills, ts
from cdash.wallets.fetch import WalletFetcher
from cdash.wallets.prints import build_prints

# Bounded history windows. Hyperliquid TWAPs run at most 24h, so a print's fills all fall
# within PRINT_DAYS; reading whole fill histories every tick held the write lock for minutes.
INPUT_DAYS = 7      # venue scoping and the incremental fill cursor
PRINT_DAYS = 3      # prints are rebuilt from these fills
FIRST_FETCH_DAYS = 1  # history pulled for a newly followed wallet

KEYS = {
    'wallet_positions': ['ts', 'address', 'instrument'],
    'wallet_fills': ['address', 'tid'], 'prints': ['address', 'print_id'],
    'wallet_follow_progress': ['address'],
}


def selected(conn, now):
    return conn.execute('''SELECT * FROM wallet_scores WHERE as_of <= ?
        QUALIFY dense_rank() OVER (PARTITION BY segment ORDER BY as_of DESC)=1''',
                        [now]).df()


def venue(instrument):
    parts = instrument.split(':')
    return parts[1] if len(parts) == 3 else ''


def inputs(paths, now, *, wait_s=300):
    with market.connect(paths, wait_s=wait_s) as conn:
        scores = selected(conn, now)
        addresses = sorted(set(scores.loc[scores.followed.fillna(False) |
                                          scores.control.fillna(False), 'address']))
        progress = {r['address']: r for r in conn.execute(
            'SELECT * FROM wallet_follow_progress WHERE address IN (SELECT unnest(?))',
            [addresses]).df().to_dict('records')}
        positions = conn.execute('''SELECT * FROM wallet_positions WHERE ts <= ?
            AND address IN (SELECT unnest(?))
            QUALIFY row_number() OVER (PARTITION BY address,instrument ORDER BY ts DESC)=1''',
                                 [now, addresses]).df()
        fills = conn.execute('SELECT address, ts, instrument FROM wallet_fills WHERE ts <= ? AND ts > ? '
                             'AND address IN (SELECT unnest(?))',
                             [now, now - pd.Timedelta(days=INPUT_DAYS), addresses]).df()
        seen = dict(conn.execute('SELECT address, last_trade_ts FROM wallet_seen '
                                 'WHERE last_trade_ts <= ?', [now]).fetchall())
        # Activity survives wallet_seen's per-tick reset, so deferrals are not lost.
        for address, last in conn.execute('SELECT address,max(last_ts) FROM wallet_activity '
                                         'WHERE last_ts <= ? GROUP BY address', [now]).fetchall():
            if last is not None:
                seen[address] = max(seen.get(address, last), last)
        ingested = {r[0] for r in conn.execute('SELECT batch_id FROM spool_ingested').fetchall()}
    # Preview immutable spool batches before network work. The final transaction
    # performs validated, idempotent ingestion and deletes only committed files.
    for path in sorted(paths.wallet_trades.glob('*.parquet')):
        if path.stem in ingested or path.name.startswith('_'):
            continue
        batch = pd.read_parquet(path)
        batch['ts'] = pd.to_datetime(batch.ts, utc=True)
        for address, last in batch[batch.ts <= now].groupby('address').ts.max().items():
            last = pd.Timestamp(last)
            if last <= now:
                seen[address] = max(seen.get(address, last), last)
    return addresses, progress, positions, fills, seen


def fetch(paths, now, client, venues, *, hourly=False, deadline=None, clock=time.monotonic):
    result = Result()
    addresses, progress, positions, fills, seen = inputs(paths, now, wait_s=
        max(0, min(60, deadline-clock()-35)) if deadline is not None else 300)
    epoch = pd.Timestamp(0, tz='UTC')
    def previous(address, key):
        value = progress.get(address, {}).get(key)
        return epoch if value is None or pd.isna(value) or value > now else value
    addresses.sort(key=lambda a: (previous(a, 'fills_at' if hourly else 'positions_at'), a))
    fetcher = WalletFetcher(client, now=now)
    for index, address in enumerate(addresses):
        if deadline is not None and clock() >= deadline - 35:
            result.errors['wallet-follow:deferred'] = dict(
                severity='error', message=f'Tick time box: deferred {len(addresses)-index} wallets')
            break
        own = positions[positions.address == address]
        stored = fills[fills.address == address]
        checkpoint = {'address': address}
        if not hourly:
            # Stable per-wallet phase spreads the all-venue checks over twelve ticks.
            phase = int(hashlib.sha256(address.encode()).hexdigest()[:8], 16) % 12
            slot = now.floor('5min') - pd.Timedelta(minutes=5 * ((now.minute // 5 - phase) % 12))
            last_full = previous(address, 'all_venues_at')
            full = (last_full < slot if last_full != epoch else now.minute // 5 == phase)
            full = full or previous(address, 'all_venues_due_at') != epoch
            if full:
                # Keep a first sweep due after a failed or time-boxed phase tick.
                checkpoint['all_venues_due_at'] = slot
            scoped = set(venues) if full else (
                {venue(i) for i in own.loc[own['size'] != 0, 'instrument']} |
                {venue(i) for i in stored.loc[stored.ts >= now-pd.Timedelta(days=7), 'instrument']})
            complete = not full or bool(venues)
            if not complete:
                result.errors[f'wallet-position:{address}:venues'] = dict(
                    severity='error', message='All-venue check unavailable: venue discovery failed')
            for dex in sorted(scoped):
                if deadline is not None and clock() >= deadline - 35:
                    complete = False
                    result.errors['wallet-follow:deferred'] = dict(
                        severity='error', message='Tick time box: remaining venue checks deferred')
                    break
                account = result.attempt(f'wallet-position:{address}:{dex}',
                                         lambda address=address, dex=dex: fetcher.positions(address, dex))
                if account is None:
                    complete = False
                    continue
                rows = account['positions']
                present = {r['instrument'] for r in rows}
                # Explicit zero observations prevent a closed position living forever.
                rows += [dict(address=address, instrument=r['instrument'], size=0,
                              notional_usd=0) for r in own.to_dict('records')
                         if venue(r['instrument']) == dex and r['instrument'] not in present]
                result.add('wallet_positions', [{**r, 'ts': now.floor('5min')} for r in rows])
            if complete:
                checkpoint['positions_at'] = now
                if full:
                    checkpoint['all_venues_at'] = now
                    checkpoint['all_venues_due_at'] = None
        if hourly or seen.get(address, epoch) > previous(address, 'fills_at'):
            if deadline is not None and clock() >= deadline - 35:
                result.errors['wallet-follow:deferred'] = dict(
                    severity='error', message='Tick time box: fills deferred')
            else:
                start = stored.ts.max() if not stored.empty else now-pd.Timedelta(days=FIRST_FETCH_DAYS)
                page = result.attempt(f'wallet-fills:{address}',
                                      lambda address=address, start=start: fetcher.fills_since(address, milliseconds(start)))
                if page is not None:
                    raw = perp_fills(page.rows, now=now)
                    result.add('wallet_fills', [dict(address=address, tid=str(r['tid']),
                        ts=ts(r['time']), instrument='hl:'+r['coin'], oid=str(r['oid']),
                        side=r['side'], price=r['px'], size=r['sz'], fee=r['fee'],
                        closed_pnl=r['closedPnl'], raw=json.dumps(r)) for r in raw])
                    # write() rebuilds this wallet's prints from stored fills; these rows only mark it.
                    result.add('prints', build_prints(address, raw, now=now))
                    if page.complete:
                        checkpoint['fills_at'] = now
                    else:
                        result.errors[f'wallet-fills:{address}'] = dict(
                            severity='error', message='Fill coverage incomplete: page ceiling or stall')
        # Separate rows retain omitted progress columns when other operations fail.
        result.add('wallet_follow_progress', [checkpoint])
    return result


def write(conn, result):
    for table, rows in result.tables.items():
        if table == 'prints' and rows:
            observations = {r['address']: r['first_seen_at'] for r in rows}
            rows = []
            for address, now in observations.items():
                raw = conn.execute('SELECT raw FROM wallet_fills WHERE address=? AND ts<=? AND ts>? '
                                   'AND raw IS NOT NULL ORDER BY ts, tid',
                                   [address, now, now - pd.Timedelta(days=PRINT_DAYS)]).fetchall()
                rows.extend(build_prints(address, [json.loads(r[0]) for r in raw], now=now))
        # Group identical column sets: absent progress columns must remain unchanged.
        groups = {}
        for row in rows:
            groups.setdefault(tuple(sorted(row)), []).append(row)
        for batch in groups.values():
            market.upsert(conn, table, pd.DataFrame(batch).drop_duplicates(KEYS[table], keep='last'),
                          KEYS[table])
