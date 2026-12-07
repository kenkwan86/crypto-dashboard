"""Resolve once and capture a consistent generation, including across retention."""

import copy
import hashlib
import io
import json
import os
import re
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from threading import RLock

import pandas as pd

_CACHE = OrderedDict()
_CACHE_LOCK = RLock()

GENERATION = re.compile(r'\d{8}T\d{6}\.\d{6}-[0-9a-f]{6}')


@dataclass(frozen=True)
class Snapshot:
    kind: str = 'empty'
    generation_id: str | None = None
    as_of: str | None = None
    stale_note: str | None = None
    base: Path | None = None
    manifest: dict = field(default_factory=dict)
    _captured: dict = field(default_factory=dict, repr=False)

    _decoded: dict = field(default_factory=dict, repr=False)

    def table(self, name) -> pd.DataFrame | None:
        raw = self._captured.get(name)
        if raw is None:
            return None
        with _CACHE_LOCK:
            if name not in self._decoded:
                self._decoded[name] = pd.read_parquet(io.BytesIO(raw))
            return self._decoded[name].copy(deep=True)

    def json(self, name):
        raw = self._captured.get(name)
        return None if raw is None else json.loads(raw)


def generation_dirs(paths):
    return sorted((p for p in paths.generations.glob('*')
                   if GENERATION.fullmatch(p.name) and p.is_dir() and not p.is_symlink()),
                  reverse=True)


def _read(base, verify_sha256):
    manifest = json.loads((base / 'manifest.json').read_bytes())
    if manifest['generation_id'] != base.name or not isinstance(manifest['as_of'], str):
        raise ValueError('manifest identity or as_of is invalid')
    captured = {}
    for name, entry in manifest['artifacts'].items():
        path = entry['path']
        if Path(path).name != path or path == 'manifest.json':
            raise ValueError(f'unsafe artifact path: {name}')
        if entry['kind'] not in ('history', 'intraday'):
            raise ValueError(f'invalid artifact kind: {name}')
        raw = (base / path).read_bytes()
        if len(raw) != entry['bytes']:
            raise ValueError(f'byte size mismatch: {name}')
        if verify_sha256 and hashlib.sha256(raw).hexdigest() != entry['sha256']:
            raise ValueError(f'SHA256 mismatch: {name}')
        captured[name] = raw
    return Snapshot('generation', base.name, manifest['as_of'], None,
                    base, manifest, captured)


def _signature(base, manifest):
    # Stat detects deletion/corruption without rereading immutable artifact bytes.
    return tuple((path.name, path.stat().st_size, path.stat().st_mtime_ns,
                  path.stat().st_ctime_ns) for path in
                 [base / 'manifest.json', *[base / e['path'] for e in manifest['artifacts'].values()]])


def _open(base, verify_sha256, stale_note=None):
    key = (str(base.parent), base.name)
    with _CACHE_LOCK:
        cached = _CACHE.get(key)
        if cached is not None:
            snap, signature, verified = cached
            if signature != _signature(base, snap.manifest) or (verify_sha256 and not verified):
                cached = None
        if cached is None:
            snap = _read(base, verify_sha256)
            _CACHE[key] = (snap, _signature(base, snap.manifest), verify_sha256)
        _CACHE.move_to_end(key)
        while len(_CACHE) > 3:
            _CACHE.popitem(last=False)
        return Snapshot(snap.kind, snap.generation_id, snap.as_of, stale_note, snap.base,
                        copy.deepcopy(snap.manifest), snap._captured, snap._decoded)


def open_current(paths, *, verify_sha256=False) -> Snapshot:
    base = Path(os.path.realpath(paths.current))
    problem = None
    try:
        if base.parent != paths.generations or not GENERATION.fullmatch(base.name):
            raise ValueError('current pointer is missing or invalid')
        return _open(base, verify_sha256)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        problem = f'Stale data: {base.name}: {error}'
    for candidate in generation_dirs(paths):
        # Random suffixes do not order publishes with the same supplied now.
        if candidate == base or (GENERATION.fullmatch(base.name)
                                 and candidate.name[:22] > base.name[:22]):
            continue
        try:
            return _open(candidate, verify_sha256, problem)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return Snapshot(stale_note=problem if paths.generations.exists() and
                    any(paths.generations.iterdir()) else None)
