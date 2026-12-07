"""Offline publication protocol and phase-1 serving integration."""

import errno
import importlib
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

from cdash.ops.locks import db_lock
from cdash.paths import data_paths
from cdash.serving.publish import Artifact, publish
from cdash.serving.reader import open_current

NOW = datetime(2026, 12, 7, tzinfo=UTC)


def write(paths, n=0, **artifacts):
    with db_lock(paths, job='test'):
        return publish(paths, artifacts or {'value': Artifact('intraday', {'n': n})},
                       NOW + timedelta(seconds=n))


def test_publish_history_and_manifest():
    paths = data_paths()
    first = write(paths, history=Artifact('history', pd.DataFrame({'x': [1, 2]})),
                  live=Artifact('intraday', {'n': 0}))
    second = write(paths, 1, live=Artifact('intraday', {'n': 1}))
    assert first != second
    assert paths.current.resolve().name == second
    snap = open_current(paths, verify_sha256=True)
    assert snap.json('live') == {'n': 1}
    assert snap.table('history')['x'].tolist() == [1, 2]
    assert snap.table('absent') is None and snap.json('absent') is None
    a, b = (paths.generations / g / 'history.parquet' for g in [first, second])
    assert a.stat().st_ino == b.stat().st_ino
    entry = snap.manifest['artifacts']['history']
    assert entry['rows'] == 2 and entry['bytes'] == b.stat().st_size
    assert entry['written_or_linked'] == 'linked'
    third = write(paths, 2, history=Artifact('history', pd.DataFrame({'x': [3]})))
    assert (paths.generations / third / 'history.parquet').stat().st_ino != a.stat().st_ino


def test_cross_device_copy(monkeypatch):
    paths = data_paths()
    write(paths, history=Artifact('history', {'x': 1}))

    def cross_device(*args):
        raise OSError(errno.EXDEV, 'different filesystems')

    monkeypatch.setattr(os, 'link', cross_device)
    write(paths, 1)
    snap = open_current(paths)
    assert snap.json('history') == {'x': 1}
    assert snap.manifest['artifacts']['history']['written_or_linked'] == 'copied'


def test_interrupted_swap_keeps_current(monkeypatch):
    paths = data_paths()
    first = write(paths)

    def crash(*args):
        raise RuntimeError('simulated termination before pointer swap')

    monkeypatch.setattr(os, 'rename', crash)
    with pytest.raises(RuntimeError):
        write(paths, 1)
    assert open_current(paths).generation_id == first
    assert paths.current.resolve().name == first


@pytest.mark.parametrize('damage', ['file', 'manifest', 'size', 'hash', 'malformed'])
def test_fallback(damage):
    paths = data_paths()
    first = write(paths)
    second = write(paths, 1)
    base = paths.generations / second
    if damage == 'file':
        (base / 'value.json').unlink()
    elif damage == 'manifest':
        (base / 'manifest.json').unlink()
    elif damage == 'size':
        (base / 'value.json').write_text('{}')
    elif damage == 'hash':
        (base / 'value.json').write_text('{"n": 9}')
    else:
        (base / 'manifest.json').write_text('[]')
    snap = open_current(paths, verify_sha256=True)
    assert snap.generation_id == first
    assert second in snap.stale_note
    assert snap.json('value') == {'n': 0}


def test_empty():
    snap = open_current(data_paths())
    assert snap.kind == 'empty'
    assert snap.table('anything') is None
    assert snap.json('anything') is None


def test_retention_and_open_snapshot_survives():
    paths = data_paths()
    first = write(paths)
    saved = open_current(paths)
    for n in range(1, 51):
        write(paths, n)
    assert len(list(paths.generations.iterdir())) == 48
    assert not (paths.generations / first).exists()
    assert saved.json('value') == {'n': 0}
    assert paths.current.resolve().is_dir()


def test_concurrent_readers(monkeypatch):
    paths = data_paths()
    publisher = importlib.import_module('cdash.serving.publish')
    real_uuid = publisher.uuid4
    # Supply each generated ID in both artifact payloads to detect mixed generations.
    def publish_pair(n):
        token = real_uuid()
        monkeypatch.setattr(publisher, 'uuid4', lambda: token)
        now = NOW + timedelta(seconds=n)
        gid = f'{now:%Y%m%dT%H%M%S.%f}-{token.hex[:6]}'
        write(paths, n, a=Artifact('intraday', {'generation_id': gid}),
              b=Artifact('intraday', pd.DataFrame({'generation_id': [gid]})))

    publish_pair(0)

    def writer():
        for n in range(1, 65):
            publish_pair(n)

    def reader():
        for _ in range(150):
            snap = open_current(paths)
            assert snap.kind == 'generation'
            assert snap.json('a')['generation_id'] == snap.generation_id
            assert snap.table('b').iloc[0]['generation_id'] == snap.generation_id

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(writer), pool.submit(reader)]
        for future in futures:
            future.result()


def test_reader_import_without_duckdb():
    subprocess.run([sys.executable, '-c',
                    'import cdash.serving.reader; import sys; assert "duckdb" not in sys.modules'],
                   check=True)


def test_generation_id_never_reused(monkeypatch):
    paths = data_paths()
    publisher = importlib.import_module('cdash.serving.publish')
    token = publisher.uuid4()
    monkeypatch.setattr(publisher, 'uuid4', lambda: token)
    first = write(paths)
    # Same `now` and same random suffix: the id still advances, so it is never reused.
    second = write(paths)
    assert second > first
    assert open_current(paths).generation_id == second


def test_tick_artifacts():
    from cdash.pipeline.tick import tick
    from tests_v2.test_hyperliquid import handler, make_client

    paths = data_paths()
    client, _ = make_client(handler)
    try:
        assert tick(paths, NOW, client=client) == 0
    finally:
        client.close()
    snap = open_current(paths, verify_sha256=True)
    latest, series = snap.table('latest_snapshots'), snap.table('snapshots_48h')
    health = snap.json('health')
    assert not latest.empty and len(series) == int(latest.oi_usd.gt(1_000_000).sum())
    assert {'asset_class', 'venue', 'underlying', 'source', 'ts'} <= set(latest)
    assert latest['instrument_id'].is_unique
    assert latest['ts'].max() <= NOW
    assert health['run_id'] == latest.iloc[0]['run_id']
    assert health['as_of'] == NOW.isoformat()
    assert health['per_source_status'] and health['quality_events'] == []
    status = json.loads((paths.status / 'tick.json').read_text())
    assert status['stages']['publish']['generation_id'] == snap.generation_id


def test_tick_window_and_failed_source_health():
    from cdash.pipeline.tick import publish as publish_tick
    from cdash.store import market

    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        market.upsert(conn, 'instruments', pd.DataFrame([dict(instrument_id='hl:BTC')]), ['instrument_id'])
        market.upsert(conn, 'market_snapshots', pd.DataFrame([
            dict(instrument_id='hl:BTC', oi_usd=2_000_000, ts=NOW + offset, source='hyperliquid', run_id='run')
            for offset in [timedelta(hours=-49), timedelta(hours=-48),
                           timedelta(minutes=-5), timedelta(minutes=5)]
        ]), ['instrument_id', 'ts'])
        market.upsert(conn, 'quality_events', pd.DataFrame([
            dict(run_id='run', source='hl:main', ts=NOW, message='Source unavailable'),
            dict(run_id='other', source='hl:main', ts=NOW, message='Earlier run'),
        ]), ['run_id', 'source', 'ts'])
        publish_tick(paths, conn, NOW, 'run', {'hl:main': {'status': 'failed', 'rows': 0}})
    snap = open_current(paths)
    assert snap.table('latest_snapshots').iloc[0]['ts'] == NOW - timedelta(minutes=5)
    assert snap.table('snapshots_48h')['ts'].tolist() == [
        NOW - timedelta(hours=48), NOW - timedelta(minutes=5)]
    health = snap.json('health')
    assert health['per_source_status']['hl:main']['status'] == 'failed'
    assert [e['message'] for e in health['quality_events']] == ['Source unavailable']


def test_fallback_with_identical_as_of(monkeypatch):
    from types import SimpleNamespace

    paths = data_paths()
    publisher = importlib.import_module('cdash.serving.publish')
    tokens = iter(['ffffff', '000000'])
    monkeypatch.setattr(publisher, 'uuid4', lambda: SimpleNamespace(hex=next(tokens)))
    first = write(paths)
    second = write(paths)
    (paths.generations / second / 'manifest.json').unlink()
    assert open_current(paths).generation_id == first


def test_ids_follow_publish_order_when_a_long_job_reuses_its_start_time():
    """A backfill publishing per batch with its start `now` must not sort before ticks."""
    paths = data_paths()
    paths.ensure()
    start = datetime(2026, 12, 7, 14, 16, 19, tzinfo=UTC)
    with db_lock(paths, 5, job="test"):
        tick = publish(paths, {"t": Artifact("intraday", pd.DataFrame({"x": [1]}))},
                       start + timedelta(hours=3))
        late = publish(paths, {"t": Artifact("intraday", pd.DataFrame({"x": [2]}))}, start)
        again = publish(paths, {"t": Artifact("intraday", pd.DataFrame({"x": [3]}))}, start)
    assert tick < late < again
    snapshot = open_current(paths)
    assert snapshot.generation_id == again
    assert snapshot.as_of == start.isoformat()
