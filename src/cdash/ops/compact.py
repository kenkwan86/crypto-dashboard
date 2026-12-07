"""Point-in-time retention and verified, atomic DuckDB replacement."""

import os
import re
import shutil
from datetime import datetime, timedelta

import duckdb

from cdash.ops.backup import failure_detail, stamp, sync_directory, sync_file, utc_now
from cdash.ops.locks import LockBusy, db_lock, run_lock
from cdash.paths import DataPaths
from cdash.store import market


def retention(conn, *, now: datetime, dry_run: bool) -> dict[str, int]:
    now = utc_now(now)
    # A calendar year, including February 29 -> February 28 in the prior year.
    try:
        year_ago = now.replace(year=now.year - 1)
    except ValueError:
        year_ago = now.replace(year=now.year - 1, day=28)
    rules = {
        "wallet_fills": ("ts < ?", now - timedelta(days=45)),
        "wallet_funding": ("ts < ?", now - timedelta(days=45)),
        "wallet_trips": ("close_ts < ?", year_ago),
        "wallet_daily": ("date < ?", year_ago.date()),
        "wallet_positions": ("(ts, address, instrument) IN ("
            "SELECT ts, address, instrument FROM wallet_positions WHERE ts < ? "
            "QUALIFY row_number() OVER (PARTITION BY address, instrument, "
            "date_trunc('hour', ts) ORDER BY ts) > 1)", now - timedelta(days=30)),
    }
    conn.execute("SET TimeZone = 'UTC'")
    counts = {}
    for table, (predicate, cutoff) in rules.items():
        counts[table] = conn.execute(
            f"SELECT count(*) FROM {table} WHERE {predicate}", [cutoff]).fetchone()[0]
        if not dry_run:
            conn.execute(f"DELETE FROM {table} WHERE {predicate}", [cutoff])
    return counts


def table_counts(conn) -> dict[tuple[str, str], int]:
    tables = conn.execute("SELECT table_schema, table_name FROM information_schema.tables "
                          "WHERE table_catalog = current_database() "
                          "AND table_type = 'BASE TABLE'").fetchall()
    return {(schema, table): conn.execute(
        f"SELECT count(*) FROM {market.identifier(schema)}.{market.identifier(table)}"
    ).fetchone()[0] for schema, table in tables}


def rewrite(source, target) -> None:
    """COPY FROM DATABASE preserves schema, constraints and indexes as well as rows."""
    with duckdb.connect(str(source)) as conn:
        expected = table_counts(conn)
        name = conn.execute("SELECT current_database()").fetchone()[0]
        literal = str(target).replace("'", "''")
        conn.execute(f"ATTACH '{literal}' AS compacted")
        conn.execute(f"COPY FROM DATABASE {market.identifier(name)} TO compacted")
        conn.execute("DETACH compacted")
    with duckdb.connect(str(target), read_only=True) as copy:
        if table_counts(copy) != expected:
            raise ValueError("Compacted row counts differ")


def compact(paths: DataPaths, *, now: datetime, dry_run: bool = False) -> int:
    try:
        with run_lock(paths, "compact"):
            dated = stamp(now)
            with db_lock(paths, wait_s=300, job="compact"):
                if dry_run:
                    # Already holding the exclusive lock: do not acquire a reader lock.
                    with duckdb.connect(str(paths.db_path), read_only=True) as conn:
                        deleted = retention(conn, now=now, dry_run=True)
                    print(f"Compact dry-run as of {utc_now(now).isoformat()} "
                          f"from {paths.db_path}: would delete {deleted}")
                    return 0
                if not paths.db_path.is_file():
                    raise FileNotFoundError("Market database is missing")
                paths.backups.mkdir(parents=True, exist_ok=True)
                recovery = paths.backups / f"pre-compact-{dated}.duckdb"
                working = paths.root / "compact-working.duckdb.partial"
                target = paths.root / "compact-new.duckdb.partial"
                if any(p.exists() for p in (recovery, working, target)):
                    raise FileExistsError("Compaction files already exist")
                try:
                    with market.connect(paths, write=True) as conn:
                        conn.execute("CHECKPOINT")
                    before = paths.db_path.stat().st_size
                    # Retain on a private working copy so failure cannot change live rows.
                    shutil.copyfile(paths.db_path, working)
                    with duckdb.connect(str(working)) as conn:
                        conn.execute("BEGIN")
                        deleted = retention(conn, now=now, dry_run=False)
                        conn.execute("COMMIT")
                    rewrite(working, target)
                    sync_file(target)
                    after = target.stat().st_size
                    # A hard link keeps the original inode without a gap at the live path.
                    os.link(paths.db_path, recovery)
                    sync_directory(paths.backups)
                    try:
                        os.replace(target, paths.db_path)
                    except BaseException:
                        recovery.unlink()
                        raise
                    sync_directory(paths.root)
                    prune_previous(paths, recovery)
                finally:
                    for path in (working, target):
                        path.unlink(missing_ok=True)
                        path.with_name(path.name + ".wal").unlink(missing_ok=True)
                print(f"Compact as of {utc_now(now).isoformat()} from {paths.db_path}: "
                      f"deleted {deleted}; bytes before={before} after={after}")
    except LockBusy:
        print("Compact skipped: database lock busy")
        return 75
    except Exception as exc:
        print(f"Compact failed: {failure_detail(exc)}")
        return 1
    return 0


def prune_previous(paths, recovery):
    """Remove previous recovery files only after successful replacement."""
    for old in paths.backups.iterdir():
        if (old != recovery and re.fullmatch(r"pre-compact-\d{8}T\d{6}\.duckdb", old.name)
                and old.is_file() and not old.is_symlink()):
            old.unlink()
