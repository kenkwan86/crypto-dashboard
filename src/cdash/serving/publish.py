"""Publish under the caller's database write lock; never open a database here."""

import errno
import hashlib
import json
import os
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pandas as pd

from cdash.ops.locks import require_db_lock
from cdash.serving.reader import generation_dirs, open_current


@dataclass(frozen=True)
class Artifact:
    kind: str
    content: pd.DataFrame | dict | None = None


def _fsync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def publish(paths, artifacts: dict[str, Artifact], now, *, notes=None) -> str:
    require_db_lock(paths)
    if now.tzinfo is None:
        raise ValueError('now must have a timezone')
    now = now.astimezone(UTC)
    previous = open_current(paths, verify_sha256=True)
    supplied = dict(artifacts)
    for name, entry in previous.manifest.get('artifacts', {}).items():
        if entry['kind'] == 'history':
            supplied.setdefault(name, Artifact('history'))
    # Ids must sort in publish order: readers fall back and retention prunes by name.
    # A long job publishes several times with the same `now` (its start time), so the
    # id stamp is never earlier than the newest existing generation's stamp + 1 µs.
    stamp = now
    existing = generation_dirs(paths) if paths.generations.exists() else []
    if existing:
        newest = datetime.strptime(existing[0].name[:22], '%Y%m%dT%H%M%S.%f').replace(tzinfo=UTC)
        stamp = max(stamp, newest + timedelta(microseconds=1))
    generation_id = f'{stamp:%Y%m%dT%H%M%S.%f}-{uuid4().hex[:6]}'
    paths.generations.mkdir(parents=True, exist_ok=True)
    base = paths.generations / generation_id
    base.mkdir()  # Never reuse a generation, even after an interrupted publish.
    entries = {}
    retained_notes = {k: v for k, v in previous.manifest.get("notes", {}).items()
                      if k.split(".")[0] in supplied and supplied[k.split(".")[0]].content is None}
    retained_notes.update(notes or {})
    for name, artifact in supplied.items():
        if not re.fullmatch(r'[A-Za-z0-9_-]+', name):
            raise ValueError(f'Invalid artifact name: {name}')
        if artifact.kind not in ('history', 'intraday'):
            raise ValueError(f'Invalid artifact kind: {artifact.kind}')
        if artifact.content is None:
            old = previous.manifest.get('artifacts', {}).get(name)
            if artifact.kind != 'history' or old is None or old['kind'] != 'history':
                raise ValueError(f'No history content to carry forward: {name}')
            target = base / old['path']
            method = 'linked'
            try:
                os.link(previous.base / old['path'], target)
            except OSError as error:
                if error.errno != errno.EXDEV:
                    raise
                shutil.copyfile(previous.base / old['path'], target)
                method = 'copied'
            entries[name] = {**old, 'written_or_linked': method}
        else:
            if name == 'health' and isinstance(artifact.content, dict):
                artifact = Artifact(artifact.kind, {**artifact.content, 'generation_id': generation_id})
            frame = isinstance(artifact.content, pd.DataFrame)
            target = base / f'{name}.{"parquet" if frame else "json"}'
            if frame:
                artifact.content.to_parquet(target, index=False)
            else:
                target.write_text(json.dumps(artifact.content, allow_nan=False), encoding='utf-8')
            raw = target.read_bytes()
            entries[name] = dict(path=target.name, kind=artifact.kind,
                                 rows=len(artifact.content) if frame else None,
                                 bytes=len(raw), sha256=hashlib.sha256(raw).hexdigest(),
                                 written_or_linked='written')
        _fsync(target)
    manifest = dict(generation_id=generation_id, as_of=now.isoformat(),
                    published_at=datetime.now(UTC).isoformat(), artifacts=entries, notes=retained_notes)
    target = base / 'manifest.json'
    target.write_text(json.dumps(manifest), encoding='utf-8')
    _fsync(target)
    _fsync(base)
    _fsync(paths.generations)
    temporary = paths.serving / f'.current-{generation_id}'
    try:
        temporary.symlink_to(f'generations/{generation_id}')
        os.rename(temporary, paths.current)
        _fsync(paths.serving)
    finally:
        temporary.unlink(missing_ok=True)
    current = paths.current.resolve()
    generations = generation_dirs(paths)
    keep = {current, *[p for p in generations if p != current][:47]}
    for directory in generations:
        if directory not in keep:
            shutil.rmtree(directory)
    return generation_id
