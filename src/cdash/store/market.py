"""Short locked DuckDB sessions, transactional migrations and keyed upserts."""

from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import duckdb
import pandas as pd

from cdash.ops.locks import FileLock, db_lock, require_db_lock
from cdash.paths import DataPaths

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def identifier(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


@contextmanager
def connect(paths: DataPaths, write: bool = False, *, wait_s: float = 300):
    if write:
        require_db_lock(paths)
    lock = nullcontext() if write else FileLock(paths.db_lock, shared=True).acquire(wait_s)
    with lock:
        conn = duckdb.connect(str(paths.db_path), read_only=not write)
        try:
            yield conn
        finally:
            conn.close()


@contextmanager
def write_session(paths: DataPaths, job: str, wait_s: float = 300):
    """Fetch and parse before entering; commit each batch before releasing the lock.

    Migrations manage their own transactions and should run in a fresh session.
    For an atomic multi-statement batch use BEGIN/COMMIT inside this session.
    """
    with db_lock(paths, wait_s, job=job), connect(paths, write=True) as conn:
        yield conn


def run_migrations(conn, until: int | None = None) -> list[str]:
    """Apply pending migrations through the inclusive numeric version, if supplied."""
    conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                 "(version VARCHAR PRIMARY KEY, applied_at TIMESTAMPTZ)")
    done = {row[0] for row in conn.execute("SELECT version FROM schema_migrations").fetchall()}
    applied = []
    for path in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql")):
        if until is not None and int(path.name[:4]) > until:
            break
        if path.stem in done:
            continue
        conn.execute("BEGIN")
        try:
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                         [path.stem, datetime.now(UTC)])
            conn.execute("COMMIT")
        except BaseException:
            try:
                conn.execute("ROLLBACK")
            except duckdb.Error:
                # A failed COMMIT may already have ended the transaction.
                # Keep the original migration error, not the cleanup error.
                pass
            raise
        applied.append(path.stem)
    return applied


def upsert(conn, table: str, frame: pd.DataFrame, keys: list[str]) -> int:
    """Update supplied non-key columns; absent columns retain their stored values.

    Reject ambiguous duplicate keys rather than choosing an arbitrary observation.
    Prints retain their original observation time as required by the data contract.
    """
    if not keys or len(set(keys)) != len(keys) or not set(keys) <= set(frame.columns):
        raise ValueError("Provide distinct keys present in the frame")
    if not frame.columns.is_unique or not all(isinstance(c, str) for c in frame.columns):
        raise ValueError("Frame columns must be distinct strings")
    if frame[keys].isna().any().any() or frame.duplicated(keys).any():
        raise ValueError("Upsert keys must be non-null and unique within a batch")
    if frame.empty:
        return 0
    columns = ", ".join(identifier(c) for c in frame.columns)
    updates = [c for c in frame.columns if c not in keys
               and not (table == "prints" and c == "first_seen_at")
               and not (table == "instruments" and c in {"first_seen_at", "listed_at"})]
    action = "DO UPDATE SET " + ", ".join(
        (f"{identifier(c)} = coalesce(instruments.delisted_at, excluded.delisted_at)"
         if table == "instruments" and c == "delisted_at" else
         f"{identifier(c)} = excluded.{identifier(c)}") for c in updates
    ) if updates else "DO NOTHING"
    if table == "funding" and updates:
        # v1: settled > unknown legacy kind > live, choosing a complete row.
        rank = "CASE {alias}.kind WHEN 'settled' THEN 2 WHEN 'live' THEN 0 ELSE 1 END"
        action += " WHERE " + rank.format(alias='excluded') + " >= " + rank.format(alias='funding')
    relation = "batch_" + uuid4().hex
    conn.register(relation, frame)
    try:
        conn.execute(f"INSERT INTO {identifier(table)} ({columns}) "
                     f"SELECT {columns} FROM {identifier(relation)} "
                     f"ON CONFLICT ({', '.join(identifier(k) for k in keys)}) {action}")
    finally:
        conn.unregister(relation)
    return len(frame)
