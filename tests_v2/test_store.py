import logging
from datetime import UTC, datetime

import duckdb
import pandas as pd
import pytest
from typer.testing import CliRunner

from cdash.cli import app
from cdash.ops.locks import FileLock, LockBusy, db_lock, run_lock
from cdash.paths import data_paths
from cdash.store import app_db, market

EXPECTED_KEYS = {
    "wallet_follow_progress": ["address"],
    "wallet_screen": ["address"],
    "consensus_events": ["instrument_id", "cohort", "direction", "first_seen_at"],
    "wallet_score_progress": ["as_of", "address"],
    "wallet_control_cohort": ["month", "segment", "address"],
    "wallet_control_months": ["month"],
    "wallet_rank_persistence": ["date", "segment"],
    "wallet_accounts": ["ts", "address", "dex"],
    "cost_samples": ["ts", "instrument_id"],
    "instruments": ["instrument_id"],
    "universe_membership": ["as_of", "instrument_id"],
    "market_snapshots": ["instrument_id", "ts"], "funding": ["instrument_id", "ts"],
    "candles": ["instrument_id", "interval", "ts"],
    "liquidations": ["instrument_id", "ts", "interval"],
    "options_dvol": ["currency", "ts"], "options_chain": ["instrument", "ts"],
    "cash_reference": ["underlying", "date"], "quality_events": ["run_id", "source", "ts"],
    "runs": ["run_id"], "spool_ingested": ["batch_id"],
    "leaderboard_daily": ["date", "address"], "wallets": ["address"],
    "wallet_activity": ["date", "address", "instrument_id"], "wallet_seen": ["address"], "wallet_fills": ["address", "tid"],
    "wallet_funding": ["address", "ts", "instrument"],
    "wallet_trips": ["address", "instrument", "open_ts", "open_tid"],
    "wallet_daily": ["address", "date", "segment"],
    "wallet_scores": ["date", "address", "segment"],
    "wallet_positions": ["ts", "address", "instrument"], "prints": ["address", "print_id"],
    "v1_current_universe": ["base"], "tradytics_flow": ["date", "instrument"], "schema_migrations": ["version"],
}


def test_migrations_and_schema():
    paths = data_paths()
    with market.write_session(paths, "test") as conn:
        assert market.run_migrations(conn) == ["0001_core", "0002_v1_sources", "0003_v1_import", "0004_import_merges", "0005_v1_analytics", "0006_v1_current_universe", "0007_v1_hyperliquid_scope", "0008_v1_chain_order", "0009_cash_reference", "0010_wallet_stream", "0011_wallet_scores", "0012_cost_samples", "0013_wallet_follow", "0014_wallet_screen"]
        assert market.run_migrations(conn) == []
        keys = dict(conn.execute("SELECT table_name, constraint_column_names "
                                 "FROM duckdb_constraints() WHERE constraint_type='PRIMARY KEY'")
                    .fetchall())
        assert keys == EXPECTED_KEYS
        assert conn.execute("SELECT data_type FROM information_schema.columns "
                            "WHERE table_name='market_snapshots' AND column_name='ts'").fetchone() == (
                                "TIMESTAMP WITH TIME ZONE",)
    with market.write_session(paths, "test") as conn:
        assert market.run_migrations(conn) == []
    with market.connect(paths) as conn:
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone() == (14,)
        with pytest.raises(duckdb.InvalidInputException, match="read-only"):
            conn.execute("DELETE FROM instruments")


def test_migration_rollback(tmp_path, monkeypatch):
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    (migrations / "0001_bad.sql").write_text("CREATE TABLE partial (id INTEGER); INVALID SQL;")
    monkeypatch.setattr(market, "MIGRATIONS_DIR", migrations)
    with market.write_session(data_paths(), "test") as conn:
        with pytest.raises(duckdb.ParserException):
            market.run_migrations(conn)
        assert conn.execute("SHOW TABLES").fetchall() == [("schema_migrations",)]
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone() == (0,)


def test_upsert():
    with market.write_session(data_paths(), "test") as conn:
        market.run_migrations(conn)
        frame = pd.DataFrame([{"instrument_id": "hl:BTC", "base": "BTC", "venue": "hl"}])
        assert market.upsert(conn, "instruments", frame, ["instrument_id"]) == 1
        frame = pd.DataFrame([{"instrument_id": "hl:BTC", "base": "Bitcoin"}])
        assert market.upsert(conn, "instruments", frame, ["instrument_id"]) == 1
        assert conn.execute("SELECT base, venue FROM instruments").fetchall() == [("Bitcoin", "hl")]
        assert market.upsert(conn, "instruments", frame.iloc[:0], ["instrument_id"]) == 0
        assert market.upsert(conn, "instruments", frame[["instrument_id"]], ["instrument_id"]) == 1
        with pytest.raises(ValueError, match="unique"):
            market.upsert(conn, "instruments", pd.concat([frame, frame]), ["instrument_id"])
        with pytest.raises(ValueError, match="non-null"):
            market.upsert(conn, "instruments", pd.DataFrame({"instrument_id": [None]}),
                          ["instrument_id"])
        first = datetime(2026, 12, 7, tzinfo=UTC)
        later = datetime(2026, 12, 8, tzinfo=UTC)
        for ts, size in [(first, 1.0), (later, 2.0)]:
            market.upsert(conn, "prints", pd.DataFrame([{
                "address": "wallet", "print_id": "oid:1", "first_seen_at": ts, "size": size,
            }]), ["address", "print_id"])
        assert conn.execute("SELECT first_seen_at, size FROM prints").fetchone() == (first, 2.0)


def test_locks_and_connection_admission(caplog, monkeypatch):
    monkeypatch.setattr(logging.getLogger("cdash"), "propagate", True)
    paths = data_paths()
    with pytest.raises(RuntimeError, match="requires"):
        with market.connect(paths, write=True):
            pass
    with db_lock(paths, 0):
        with pytest.raises(LockBusy):
            db_lock(paths, 0.01)
        with pytest.raises(LockBusy):
            FileLock(paths.db_lock, shared=True).acquire(0)
    with FileLock(paths.db_lock, shared=True), FileLock(paths.db_lock, shared=True):
        with pytest.raises(LockBusy):
            db_lock(paths, 0)
        with pytest.raises(RuntimeError):
            with market.connect(paths, write=True):
                pass
    with run_lock(paths, "test"):
        with pytest.raises(SystemExit) as caught:
            with run_lock(paths, "test"):
                pass
        assert caught.value.code == 75
        with run_lock(paths, "other"):
            pass
    assert "already running" in caplog.text
    with run_lock(paths, "test"):
        pass


def test_read_session_holds_shared_lock_and_exceptions_release():
    paths = data_paths()
    with market.write_session(paths, "test") as conn:
        market.run_migrations(conn)
    with market.connect(paths), market.connect(paths):
        with pytest.raises(LockBusy):
            db_lock(paths, 0)
    with pytest.raises(ValueError), market.write_session(paths, "test"):
        raise ValueError("synthetic failure")
    with db_lock(paths, 0):
        pass


def test_app_db_and_transaction_rollback():
    paths = data_paths()
    with app_db.connect(paths, write=True) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert app_db.run_migrations(conn) == []
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert tables == {"schema_migrations", "alerts", "alert_grades", "briefs", "notes",
                          "wallet_labels", "pinned_wallets", "setup_results", "setup_live_state"}
    with pytest.raises(ValueError), app_db.connect(paths, write=True) as conn:
        conn.execute("INSERT INTO wallet_labels VALUES ('wallet', 'label', NULL)")
        raise ValueError("synthetic failure")
    with app_db.connect(paths) as conn:
        assert conn.execute("SELECT count(*) FROM wallet_labels").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 3


def test_validate():
    for _ in range(2):
        result = CliRunner().invoke(app, ["validate"])
        assert result.exit_code == 0, result.output
        assert "Source:" in result.output and "as of" in result.output
        assert "schema_migrations: 14" in result.output
        for table in EXPECTED_KEYS.keys() - {"schema_migrations"}:
            assert f"{table}: 0" in result.output
