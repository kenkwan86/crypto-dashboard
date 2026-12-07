"""Verified local backups, serialized with market writers."""

import os
import re
import shutil
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import duckdb

from cdash.ops.locks import LockBusy, db_lock, run_lock
from cdash.paths import DataPaths
from cdash.store import app_db, market


def failure_detail(exc: Exception) -> str:
    """Include bounded diagnostics only for local database and filesystem errors."""
    name = type(exc).__name__
    if isinstance(exc, duckdb.Error | sqlite3.Error | OSError | ValueError):
        return f"{name}: {str(exc)[:200]}"
    return name


def utc_now(now: datetime) -> datetime:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must have a timezone")
    return now.astimezone(UTC)


def stamp(now: datetime) -> str:
    return utc_now(now).strftime("%Y%m%dT%H%M%S")


def sync_file(path: Path) -> None:
    with path.open("rb") as handle:
        os.fsync(handle.fileno())


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def prune(backups: Path, prefix: str, suffix: str, keep: int) -> None:
    """Only our dated, completed regular files in this directory are eligible."""
    pattern = re.compile(re.escape(prefix) + r"\d{8}T\d{6}" + re.escape(suffix))
    files = sorted(p for p in backups.iterdir()
                   if pattern.fullmatch(p.name) and p.is_file() and not p.is_symlink())
    for path in files[:-keep]:
        path.unlink()


def backup(paths: DataPaths, *, now: datetime) -> int:
    """Return 0 on verified success, 1 on failure, or 75 for a busy writer."""
    try:
        with run_lock(paths, "backup"):
            dated = stamp(now)
            paths.backups.mkdir(parents=True, exist_ok=True)
            target = paths.backups / f"market-{dated}.duckdb"
            app_target = paths.backups / f"app-{dated}.db"
            partial = target.with_suffix(".duckdb.partial")
            app_partial = app_target.with_suffix(".db.partial")
            if any(p.exists() for p in (target, app_target, partial, app_partial)):
                raise FileExistsError("Backup timestamp already exists")
            try:
                with db_lock(paths, wait_s=300, job="backup"):
                    if not paths.db_path.is_file():
                        raise FileNotFoundError("Market database is missing")
                    with market.connect(paths, write=True) as conn:
                        conn.execute("CHECKPOINT")
                        expected = {t: conn.execute(f'SELECT count(*) FROM {t}').fetchone()[0]
                                    for t in ("instruments", "market_snapshots")}
                    shutil.copyfile(paths.db_path, partial)
                    with duckdb.connect(str(partial), read_only=True) as copy:
                        actual = {t: copy.execute(f'SELECT count(*) FROM {t}').fetchone()[0]
                                  for t in expected}
                    if expected != actual:
                        raise ValueError("Backup row counts differ")
                    if not paths.app_db.exists():
                        with app_db.connect(paths, write=True):
                            pass
                    # A normal connection can recreate missing WAL sidecars safely.
                    with closing(sqlite3.connect(paths.app_db, timeout=30)) as source:
                        with closing(sqlite3.connect(app_partial)) as dest:
                            source.backup(dest)
                            if dest.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                                raise ValueError("SQLite backup failed quick_check")
                    sync_file(partial)
                    sync_file(app_partial)
                    partial.replace(target)
                    app_partial.replace(app_target)
                    sync_directory(paths.backups)
                prune(paths.backups, "market-", ".duckdb", 7)
                prune(paths.backups, "app-", ".db", 7)
                print(f"Backup {dated} UTC from {paths.root}: verified {expected}; "
                      "app quick_check ok; kept newest 7 of each")
            finally:
                partial.unlink(missing_ok=True)
                app_partial.unlink(missing_ok=True)
    except LockBusy:
        print("Backup skipped: database lock busy")
        return 75
    except Exception as exc:
        print(f"Backup failed: {failure_detail(exc)}")
        return 1
    return 0
