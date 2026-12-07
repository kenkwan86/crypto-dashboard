"""Observe public books, never forward returns. Walks include the quoted spread."""

import json
import math
from datetime import UTC, datetime
from uuid import uuid4

import pandas as pd

from cdash.ops.budget import Budget
from cdash.ops.locks import run_lock
from cdash.setups.config import ASSET_CLASSES
from cdash.sources.hyperliquid import Hyperliquid, timestamp
from cdash.sources.result import Result
from cdash.store import market

SOURCE = 'hyperliquid:l2Book'


def parse_book(payload, coin, now):
    """Mean buy/sell VWAP displacement from mid for a quote-dollar walk each way.

    Spend/receive the specified USD notional, partially consuming the final level.
    If either side cannot fill it, the walk is unknown, never extrapolated.
    """
    now = timestamp(now)
    if payload['coin'] != coin:
        raise ValueError('Book coin mismatch')
    ts = pd.to_datetime(payload['time'], unit='ms', utc=True)
    if not now - pd.Timedelta(minutes=5) <= ts <= now:
        raise ValueError('Stale or future book')
    levels = payload['levels']
    if len(levels) != 2 or not all(levels):
        raise ValueError('Both book sides required')
    sides = []
    for side in levels:
        parsed = [(float(x['px']), float(x['sz'])) for x in side]
        if any(not math.isfinite(x) or x <= 0 for row in parsed for x in row):
            raise ValueError('Invalid price or size')
        sides.append(parsed)
    bids, asks = sides
    if any(a[0] <= b[0] for a, b in zip(bids, bids[1:], strict=False)) or any(
        a[0] >= b[0] for a, b in zip(asks, asks[1:], strict=False)
    ) or bids[0][0] >= asks[0][0]:
        raise ValueError('Crossed or unordered book')
    mid = (bids[0][0] + asks[0][0]) / 2

    def vwap(side, notional):
        remaining, units = notional, 0.0
        for price, size in side:
            used = min(remaining, price * size)
            units += used / price
            remaining -= used
            if remaining <= notional * 1e-12:
                return notional / units
        return None

    def walk(notional):
        buy, sell = vwap(asks, notional), vwap(bids, notional)
        if buy is None or sell is None:
            return None
        return (buy - sell) / (2 * mid) * 10000

    return dict(ts=ts, instrument_id='hl:' + coin,
                half_spread_bp=(asks[0][0] - bids[0][0]) / (2 * mid) * 10000,
                walk_10k_bp=walk(10000), walk_50k_bp=walk(50000), source=SOURCE)


def select_markets(conn, now, markets):
    """Fresh as-of OI, deterministic rank per cost class; no historical outcomes."""
    if markets < 1:
        raise ValueError('markets must be positive')
    now = timestamp(now)
    rows = conn.execute("""
        WITH latest AS (
            SELECT instrument_id, ts, oi_usd FROM market_snapshots WHERE ts <= ?
            QUALIFY row_number() OVER (PARTITION BY instrument_id ORDER BY ts DESC) = 1
        )
        SELECT i.instrument_id, i.asset_class, i.base, s.oi_usd
        FROM instruments i JOIN latest s USING (instrument_id)
        WHERE i.venue = 'hl' AND i.first_seen_at <= ?
          AND (i.delisted_at IS NULL OR i.delisted_at > ?)
          AND s.ts >= ? AND s.oi_usd > 0 AND isfinite(s.oi_usd)
        ORDER BY s.oi_usd DESC, i.instrument_id
    """, [now, now, now, now - pd.Timedelta(minutes=15)]).fetchall()
    counts, selected = {}, []
    for instrument, asset_class, base, _oi in rows:
        if asset_class == 'crypto':
            asset_class = 'crypto_major' if base in {'BTC', 'ETH'} else 'crypto_alt'
        if asset_class not in ASSET_CLASSES:
            asset_class = 'unclassified'
        if counts.get(asset_class, 0) < markets:
            selected.append((instrument, asset_class))
            counts[asset_class] = counts.get(asset_class, 0) + 1
    return selected


def sample(paths, now, *, markets=5, hl=None, emit=print, observed_now=lambda: datetime.now(UTC)):
    """Fetch outside the DB lock; persist missing-source diagnostics with successes."""
    now = timestamp(now)
    if markets < 1:
        raise ValueError('markets must be positive')
    paths.ensure()
    with run_lock(paths, 'costs-sample'):
        with market.write_session(paths, 'costs-sample') as conn:
            market.run_migrations(conn)
        with market.connect(paths) as conn:
            selected = select_markets(conn, now, markets)
        client = hl if hl is not None else Hyperliquid(Budget(paths))
        rows, result = [], Result()
        try:
            if not selected:
                result.fail(SOURCE, ValueError())
                result.errors[SOURCE]['message'] = 'No fresh positive-OI Hyperliquid markets available'
            for instrument, asset_class in selected:
                coin = instrument.removeprefix('hl:')
                try:
                    # Capture receipt time; selection remains fixed at the run as-of time.
                    row = client.request('l2Book', coin=coin,
                                         parser=lambda p, coin=coin: parse_book(p, coin, observed_now()))
                    row['asset_class'] = asset_class
                    rows.append(row)
                    if row['walk_10k_bp'] is None or row['walk_50k_bp'] is None:
                        result.fail(SOURCE + ':' + coin, ValueError(), severity='warning')
                        result.errors[SOURCE + ':' + coin]['message'] = (
                            'Insufficient displayed depth; requested walk is unavailable')
                        emit(f'{instrument}: insufficient depth; walk unavailable; source {SOURCE}; as of {row["ts"]}')
                except Exception as error:
                    result.fail(SOURCE + ':' + coin, error)
                    emit(f'{instrument}: book unavailable ({type(error).__name__}); source {SOURCE}; as of {now}')
        finally:
            if hl is None:
                client.close()
        run_id = uuid4().hex
        status = 'failed' if not rows else 'degraded' if result.errors else 'ok'
        with market.write_session(paths, 'costs-sample') as conn:
            conn.execute('BEGIN')
            try:
                if rows:
                    market.upsert(conn, 'cost_samples', pd.DataFrame(rows), ['ts', 'instrument_id'])
                errors = [dict(run_id=run_id, source=source, ts=now, stage='costs-sample', **error)
                          for source, error in result.errors.items()]
                if errors:
                    market.upsert(conn, 'quality_events', pd.DataFrame(errors), ['run_id', 'source', 'ts'])
                market.upsert(conn, 'runs', pd.DataFrame([dict(
                    run_id=run_id, job='costs-sample', started_at=now, finished_at=datetime.now(UTC),
                    status=status, stages=json.dumps({'books': {'status': status}}),
                    rows=json.dumps({'cost_samples': len(rows)}))]), ['run_id'])
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise
        emit(f'Source: {SOURCE}; as of {now.isoformat()}; status: {status}; bp; current run only')
        for asset_class in sorted(ASSET_CLASSES):
            group = pd.DataFrame([r for r in rows if r['asset_class'] == asset_class])
            if group.empty:
                emit(f'{asset_class}: unavailable (no fresh sampled markets)')
                continue
            emit(f'{asset_class}: book times {group.ts.min()} to {group.ts.max()}')
            for column in ('half_spread_bp', 'walk_10k_bp', 'walk_50k_bp'):
                values = pd.to_numeric(group[column]).dropna()
                summary = (f'n={len(values)} median={values.median():.4f} p75={values.quantile(.75):.4f}'
                           if len(values) else 'unavailable n=0')
                emit(f'  {column}: {summary}')
        return {'ok': 0, 'degraded': 3, 'failed': 1}[status]
