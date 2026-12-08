"""Fetch outside the database lock, then commit one tick atomically."""

import json
import os
import time
from datetime import UTC, datetime
from uuid import uuid4

import pandas as pd

from cdash.config import load_instruments
from cdash.ingest.markets import ingest_funding, ingest_markets
from cdash.ops.budget import Budget
from cdash.ops.locks import LockBusy, run_lock
from cdash.pipeline.diagnostics import log_exception
from cdash.serving.artifacts import HISTORY, build
from cdash.serving.publish import Artifact
from cdash.serving.publish import publish as publish_generation
from cdash.serving.reader import open_current
from cdash.sources.hyperliquid import Hyperliquid, SourceFailure, timestamp
from cdash.sources.result import Result
from cdash.store import market
from cdash.wallets import follow
from cdash.wallets.spool import delete_committed
from cdash.wallets.spool import ingest as ingest_spool


def publish(paths, conn, now, run_id, stages, *, history=False):
    artifacts, notes = build(conn, paths, now, run_id, stages, history=history)
    if not history:
        previous = open_current(paths)
        for name in HISTORY:
            if name not in artifacts and name not in previous.manifest.get('artifacts', {}):
                artifacts[name] = Artifact('history', pd.DataFrame(columns=['as_of', 'source']))
                notes[name] = 'History has not been built by collect or daily yet.'
    return publish_generation(paths, artifacts, now, notes=notes)


def _status(paths, run_id, now, events, stages, status):
    target = paths.status / 'tick.json'
    temporary = target.with_name(f'tick-{run_id}.tmp')
    with temporary.open('w', encoding='utf-8') as stream:
        json.dump(dict(run_id=run_id, source='hyperliquid', ts=now.isoformat(),
                       status=status, stages=stages, quality_events=events), stream, default=str)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, target)


def tick(paths, now, *, client=None, config=None) -> int:
    now = timestamp(now)
    config = config if config is not None else load_instruments()
    paths.ensure()
    with run_lock(paths, 'tick'):
        owned = client is None
        client = client if client is not None else Hyperliquid(Budget(paths, priority="realtime", part="tick-market"))
        try:
            return _tick(paths, now, client, config)
        finally:
            if owned:
                client.close()


def _tick(paths, now, client, config):
    deadline = time.monotonic() + 240
    budget = getattr(client, 'budget', None)
    if isinstance(budget, Budget):
        budget.deadline = deadline - 35
        budget.part = 'tick-market'
    start_weight = budget.total_weight if isinstance(budget, Budget) else 0
    # Schema initialization is short and happens before source calls.
    run_id = uuid4().hex
    try:
        with market.write_session(paths, 'tick', wait_s=60) as conn:
            market.run_migrations(conn)
    except LockBusy:
        _status(paths, run_id, now, [dict(source='db', stage='write',
                message='Database lock busy after 60 seconds')], {}, 'busy')
        return 75
    events, stages, fetched = [], {}, []

    def failure(source, error):
        events.append(dict(run_id=run_id, source=source, ts=now, severity='error',
                           stage='fetch', message=str(error),
                           response_bytes=getattr(error, "response_bytes", None),
                           response_sha256=getattr(error, "response_sha256", None)))
        stages[source] = {'status': 'failed', 'rows': 0}

    try:
        venues = client.fetch_perp_dexs()
        stages['hl:perpDexs'] = {'status': 'ok', 'rows': len(venues)}
    except (SourceFailure, TimeoutError) as error:
        failure('hl:perpDexs', error)
        venues = []
    for dex in venues:
        source = f'hl:{dex or "main"}'
        frame, caps = None, None
        try:
            frame = client.fetch_meta_ctxs(dex, now)
            stages[source + ':metaAndAssetCtxs'] = {'status': 'ok', 'rows': len(frame)}
        except (SourceFailure, TimeoutError) as error:
            failure(source + ':metaAndAssetCtxs', error)
        try:
            caps = client.fetch_oi_caps(dex)
            stages[source + ':perpsAtOpenInterestCap'] = {'status': 'ok', 'rows': len(caps)}
        except (SourceFailure, TimeoutError) as error:
            failure(source + ':perpsAtOpenInterestCap', error)
        if frame is not None:
            fetched.append((frame, caps))

    market_weight = budget.total_weight-start_weight if isinstance(budget, Budget) else None
    if isinstance(budget, Budget):
        budget.part = 'tick-wallet-follow'
    wallet_result = Result()
    fetched_wallets = wallet_result.attempt('wallet-follow',
        lambda: follow.fetch(paths, now, client, venues, deadline=deadline))
    if fetched_wallets is not None:
        wallet_result = fetched_wallets
    events.extend(dict(run_id=run_id, source=source, ts=now, stage='fetch', **error)
                  for source, error in wallet_result.errors.items())
    stages['wallet_follow'] = dict(status='degraded' if wallet_result.degraded else 'ok',
        rows=sum(len(rows) for rows in wallet_result.tables.values()))
    stages['budget'] = dict(market_weight=market_weight, wallet_weight=
        budget.total_weight-start_weight-market_weight if isinstance(budget, Budget) else None)
    if isinstance(budget, Budget):
        budget.peak_per_minute(now)
    status = 'failed' if not fetched else 'degraded' if events else 'ok'
    code = {'failed': 1, 'degraded': 3, 'ok': 0}[status]
    try:
        with market.write_session(paths, 'tick', wait_s=max(0, min(60, deadline-time.monotonic()-10))) as conn:
            market.run_migrations(conn)
            conn.execute('BEGIN')
            try:
                count = sum(ingest_markets(conn, frame, caps, config, now, run_id)
                            for frame, caps in fetched)
                funding_count = sum(ingest_funding(conn, frame, now, run_id)
                                    for frame, _ in fetched)
                completed, spool_count = ingest_spool(conn, paths, now, run_id)
                follow.write(conn, wallet_result)
                stages['wallet_spool'] = {'status': 'ok', 'rows': spool_count}
                stages['ingest'] = {'status': 'ok', 'rows': count}
                stages['publish'] = {'status': 'pending', 'rows': 0}
                if events:
                    market.upsert(conn, 'quality_events', pd.DataFrame(events),
                                  ['run_id', 'source', 'ts'])
                market.upsert(conn, 'runs', pd.DataFrame([dict(
                    run_id=run_id, job='tick', started_at=now, finished_at=datetime.now(UTC),
                    status=status, stages=json.dumps(stages),
                    rows=json.dumps({'instruments': count, 'market_snapshots': count,
                                     'funding': funding_count, 'quality_events': len(events)}),
                )]), ['run_id'])
                generation_id = publish(paths, conn, now, run_id, stages)
                stages['publish'] = {'status': 'ok', 'rows': 7, 'generation_id': generation_id}
                conn.execute('UPDATE runs SET stages = ? WHERE run_id = ?',
                             [json.dumps(stages), run_id])
                conn.execute('COMMIT')
            except BaseException:
                conn.execute('ROLLBACK')
                raise
            delete_committed(completed)
    except LockBusy:
        events.append(dict(run_id=run_id, source='db', ts=now, severity='error',
                           stage='write', message='Database lock busy after 60 seconds'))
        stages['ingest'] = {'status': 'busy', 'rows': 0}
        status, code = 'busy', 75
    except Exception as error:
        log_exception(paths, 'tick')
        events.append(dict(run_id=run_id, source='write', ts=now, severity='error',
                           stage='write', message=f'Job failed ({type(error).__name__})'))
        status, code = 'failed', 1
    if code in (0, 3):
        stages['setups_fast'] = _fast_setup_checks(paths, run_id, events)
    _status(paths, run_id, now, events, stages, status)
    return code


def _fast_setup_checks(paths, run_id, events):
    """Step 4: cheap S2/S7/S8 checks after the write. Never raises; problems become quality events."""
    from cdash.setups.live import fast_checks
    started = time.monotonic()
    try:
        found = fast_checks(paths, datetime.now(UTC), run_id)
    except Exception as error:
        found = [dict(run_id=run_id, source='setups', ts=datetime.now(UTC), severity='warning',
                      stage='setups', message=f'Fast checks failed ({type(error).__name__})')]
    events.extend(found)
    failures = [e for e in found if e.get('severity') != 'info']
    if failures:
        try:
            with market.write_session(paths, 'tick', wait_s=2) as conn:
                market.upsert(conn, 'quality_events', pd.DataFrame(failures), ['run_id', 'source', 'ts'])
        except Exception:
            pass  # the status file still carries the events
    return {'status': 'degraded' if failures else 'timeboxed' if found else 'ok',
            'seconds': round(time.monotonic() - started, 2)}
