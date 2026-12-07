"""SQLite app state, with WAL readers and short transactional writes."""

import sqlite3
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from cdash.paths import DataPaths

MIGRATIONS_DIR = Path(__file__).parent / "app_migrations"


def run_migrations(conn: sqlite3.Connection) -> list[str]:
    applied = []
    # BEGIN IMMEDIATE serializes competing first-time initializers as well as writes.
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations "
                     "(version TEXT PRIMARY KEY NOT NULL, applied_at TEXT)")
        done = {r[0] for r in conn.execute("SELECT version FROM schema_migrations")}
        for path in sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9][0-9]_*.sql")):
            if path.stem in done:
                continue
            # executescript commits implicitly; use complete_statement instead so
            # DDL and the migration record share the same transaction.
            statement = ""
            for line in path.read_text(encoding="utf-8").splitlines(keepends=True):
                statement += line
                if sqlite3.complete_statement(statement):
                    conn.execute(statement)
                    statement = ""
            if statement.strip():
                raise ValueError(f"Incomplete SQL in {path.name}")
            conn.execute("INSERT INTO schema_migrations VALUES (?, ?)",
                         (path.stem, datetime.now(UTC).isoformat()))
            applied.append(path.stem)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return applied


@contextmanager
def connect(paths: DataPaths, write: bool = False):
    if write:
        paths.root.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(paths.app_db, timeout=30)
    else:
        conn = sqlite3.connect(paths.app_db.as_uri() + "?mode=ro", uri=True, timeout=30)
    try:
        conn.row_factory = sqlite3.Row
        if write:
            conn.execute("PRAGMA journal_mode=WAL")
            run_migrations(conn)
        with conn:
            yield conn
    finally:
        conn.close()
