"""Fetch outside the database lock, then commit one tick atomically."""

import json
import os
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
from cdash.store import market
from cdash.wallets.spool import delete_committed
from cdash.wallets.spool import ingest as ingest_spool


def publish(paths, conn, now, run_id, stages, *, history=False):
    artifacts, notes = build(conn, paths, now, run_id, stages, history=history)
    if not history:
        previous = open_current(paths)
        for name in HISTORY:
            if name not in previous.manifest.get('artifacts', {}):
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
        client = client if client is not None else Hyperliquid(Budget(paths))
        try:
            return _tick(paths, now, client, config)
        finally:
            if owned:
                client.close()


def _tick(paths, now, client, config):
    run_id = uuid4().hex
    events, stages, fetched = [], {}, []

    def failure(source, error):
        events.append(dict(run_id=run_id, source=source, ts=now, severity='error',
                           stage='fetch', message=str(error),
                           response_bytes=error.response_bytes,
                           response_sha256=error.response_sha256))
        stages[source] = {'status': 'failed', 'rows': 0}

    try:
        venues = client.fetch_perp_dexs()
        stages['hl:perpDexs'] = {'status': 'ok', 'rows': len(venues)}
    except SourceFailure as error:
        failure('hl:perpDexs', error)
        venues = []
    for dex in venues:
        source = f'hl:{dex or "main"}'
        frame, caps = None, None
        try:
            frame = client.fetch_meta_ctxs(dex, now)
            stages[source + ':metaAndAssetCtxs'] = {'status': 'ok', 'rows': len(frame)}
        except SourceFailure as error:
            failure(source + ':metaAndAssetCtxs', error)
        try:
            caps = client.fetch_oi_caps(dex)
            stages[source + ':perpsAtOpenInterestCap'] = {'status': 'ok', 'rows': len(caps)}
        except SourceFailure as error:
            failure(source + ':perpsAtOpenInterestCap', error)
        if frame is not None:
            fetched.append((frame, caps))

    status = 'failed' if not fetched else 'degraded' if events else 'ok'
    code = {'failed': 1, 'degraded': 3, 'ok': 0}[status]
    # TODO later phases: wallet follow and fast setup checks.
    try:
        with market.write_session(paths, 'tick', wait_s=60) as conn:
            market.run_migrations(conn)
            conn.execute('BEGIN')
            try:
                count = sum(ingest_markets(conn, frame, caps, config, now, run_id)
                            for frame, caps in fetched)
                funding_count = sum(ingest_funding(conn, frame, now, run_id)
                                    for frame, _ in fetched)
                completed, spool_count = ingest_spool(conn, paths, now, run_id)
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
    _status(paths, run_id, now, events, stages, status)
    return code
