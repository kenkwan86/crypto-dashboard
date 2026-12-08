"""Shared short write and publication for hourly and daily batches."""

import json
from datetime import UTC, datetime
from uuid import uuid4

import pandas as pd

from cdash.ops.locks import LockBusy, run_lock
from cdash.pipeline.diagnostics import log_exception
from cdash.pipeline.tick import publish
from cdash.sources.hyperliquid import timestamp
from cdash.sources.result import Result
from cdash.store import market
from cdash.wallets import follow

KEYS = {
    'cash_reference': ['underlying', 'date'],
    'instruments': ['instrument_id'], 'universe_membership': ['as_of', 'instrument_id'],
    'funding': ['instrument_id', 'ts'], 'market_snapshots': ['instrument_id', 'ts'],
    'candles': ['instrument_id', 'interval', 'ts'],
    'liquidations': ['instrument_id', 'ts', 'interval'],
    'options_dvol': ['currency', 'ts'], 'options_chain': ['instrument', 'ts'],
    'leaderboard_daily': ['date', 'address'],
}
PROVENANCE = {'funding', 'market_snapshots', 'candles', 'liquidations',
              'options_dvol', 'options_chain'}


def write_result(conn, result, run_id):
    counts = {}
    wallet_tables = {k: v for k, v in result.tables.items() if k in follow.KEYS}
    follow.write(conn, Result(tables=wallet_tables))
    counts.update({k: len(v) for k, v in wallet_tables.items()})
    for table, rows in result.tables.items():
        if table in follow.KEYS or not rows:
            continue
        frame = pd.DataFrame(rows)
        if table in PROVENANCE:
            frame = frame.assign(writer='cdash', ingested_at=datetime.now(UTC),
                                 import_source=None, run_id=run_id)
        if table in {'universe_membership', 'leaderboard_daily'}:
            frame = frame.assign(writer='cdash', ingested_at=datetime.now(UTC), import_source=None)
        if table == 'funding':
            frame = frame.assign(_rank=frame['kind'].map({'live': 0, 'settled': 2}).fillna(1))
            frame = frame.sort_values('_rank', kind='stable').drop(columns='_rank')
        frame = frame.drop_duplicates(KEYS[table], keep='last')
        counts[table] = market.upsert(conn, table, frame, KEYS[table])
    return counts


def execute(paths, job, now, fetch, *, publish_generation=True):
    """publish_generation=False: write only. Backfills use it, because their `now` is the
    backfill start time and a generation built at that cutoff would replace fresher ones."""
    now = timestamp(now)
    paths.ensure()
    with run_lock(paths, job):
        run_id = uuid4().hex
        stages, counts, errors = {}, {}, []
        try:
            with market.write_session(paths, job, wait_s=300) as conn:
                market.run_migrations(conn)
            try:
                batches = fetch()
            except Exception as error:
                result = Result()
                result.fail(job, error)
                batches = [(job, result)]
            # All source calls have completed before taking any write lock.
            successful = 0
            for source, result in batches:
                rows = sum(len(rows) for rows in result.tables.values())
                successful += rows > 0
                stages[source] = dict(status='degraded' if result.degraded else 'ok', rows=rows)
                errors.extend(dict(run_id=run_id, source=key, ts=now,
                                   stage='fetch', **value) for key, value in result.errors.items())
            status = 'failed' if not successful else 'degraded' if any(result.degraded for _, result in batches) else 'ok'
            with market.write_session(paths, job, wait_s=300) as conn:
                conn.execute('BEGIN')
                try:
                    for _, result in batches:
                        for table, count in write_result(conn, result, run_id).items():
                            counts[table] = counts.get(table, 0) + count
                    if errors:
                        market.upsert(conn, 'quality_events', pd.DataFrame(errors).drop_duplicates(
                            ['run_id', 'source', 'ts'], keep='last'), ['run_id', 'source', 'ts'])
                    market.upsert(conn, 'runs', pd.DataFrame([dict(
                        run_id=run_id, job=job, started_at=now, finished_at=datetime.now(UTC),
                        status=status, stages=json.dumps(stages), rows=json.dumps(counts))]), ['run_id'])
                    if publish_generation:
                        generation = publish(paths, conn, now, run_id, stages, history=True)
                        stages['publish'] = dict(status='ok', generation_id=generation)
                        conn.execute('UPDATE runs SET stages=? WHERE run_id=?', [json.dumps(stages), run_id])
                    conn.execute('COMMIT')
                except BaseException:
                    conn.execute('ROLLBACK')
                    raise
            code = {'ok': 0, 'degraded': 3, 'failed': 1}[status]
        except LockBusy:
            status, code = 'busy', 75
            errors.append(dict(source='db', message='Database lock busy after 300 seconds'))
        except Exception as error:
            log_exception(paths, job)
            status, code = 'failed', 1
            errors.append(dict(source='write', message=f'Job failed ({type(error).__name__})'))
        target = paths.status / f'{job}.json'
        temporary = target.with_suffix('.tmp')
        temporary.write_text(json.dumps(dict(run_id=run_id, as_of=now.isoformat(), status=status,
                                            stages=stages, errors=errors), default=str))
        temporary.replace(target)
        return code
