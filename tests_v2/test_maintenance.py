"""Offline maintenance checks against temporary real DuckDB and SQLite stores."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime, timedelta

import duckdb
import pytest
from typer.testing import CliRunner

from cdash.cli import app
from cdash.ops.backup import backup
from cdash.ops.compact import compact, table_counts
from cdash.ops.locks import LockBusy, run_lock
from cdash.paths import data_paths
from cdash.store import app_db, market

NOW = datetime(2026, 12, 7, 12, 32, tzinfo=UTC)


@pytest.fixture
def stores():
    paths = data_paths()
    paths.ensure()
    with market.write_session(paths, "test") as conn:
        market.run_migrations(conn)
        conn.execute("INSERT INTO instruments (instrument_id) VALUES ('hl:BTC')")
        conn.execute("INSERT INTO market_snapshots (instrument_id, ts) VALUES ('hl:BTC', ?)",
                     [NOW])
    with app_db.connect(paths, write=True) as conn:
        conn.execute("CREATE TABLE backup_probe (value TEXT)")
        conn.execute("INSERT INTO backup_probe VALUES ('committed WAL content')")
    return paths


def counts(paths):
    with market.connect(paths) as conn:
        return table_counts(conn)


def test_backup_verified_retention(stores):
    unrelated = stores.backups / 'market-unrelated.duckdb'
    unrelated.write_text('keep')
    with app_db.connect(stores, write=True) as live:
        live.execute("INSERT INTO backup_probe VALUES ('second WAL row')")
        live.commit()
        for day in range(9):
            assert backup(stores, now=NOW + timedelta(days=day)) == 0
    markets = sorted(stores.backups.glob('market-????????T??????.duckdb'))
    apps = sorted(stores.backups.glob('app-????????T??????.db'))
    assert len(markets) == len(apps) == 7
    assert markets[0].name == 'market-20261209T123200.duckdb'
    for path in markets:
        with duckdb.connect(str(path), read_only=True) as conn:
            assert table_counts(conn) == counts(stores)
    for path in apps:
        with sqlite3.connect(path) as conn:
            assert conn.execute('PRAGMA quick_check').fetchall() == [('ok',)]
            assert conn.execute('SELECT count(*) FROM backup_probe').fetchone() == (2,)
    assert unrelated.read_text() == 'keep'
    assert not list(stores.backups.glob('*.partial'))


def test_backup_closed_wal_database(stores):
    # The fixture creates app.db through app_db and closes every connection.
    assert not stores.app_db.with_name('app.db-shm').exists()
    assert not stores.app_db.with_name('app.db-wal').exists()
    assert backup(stores, now=NOW) == 0
    target, = stores.backups.glob('app-*.db')
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute('PRAGMA journal_mode').fetchone() == ('wal',)
        assert conn.execute('SELECT value FROM backup_probe').fetchall() == [
            ('committed WAL content',)]


def test_backup_initializes_missing_app_database(stores):
    stores.app_db.unlink()
    assert backup(stores, now=NOW) == 0
    target, = stores.backups.glob('app-*.db')
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute('SELECT count(*) FROM schema_migrations').fetchone()[0] > 0
        assert conn.execute('SELECT count(*) FROM notes').fetchone() == (0,)
    with app_db.connect(stores) as conn:
        assert conn.execute('SELECT count(*) FROM notes').fetchone()[0] == 0


@pytest.mark.parametrize('command', ['backup', 'compact'])
@pytest.mark.parametrize('error', [duckdb.Error, sqlite3.OperationalError, OSError,
                                   ValueError, RuntimeError])
def test_failure_diagnostics(stores, monkeypatch, command, error):
    import importlib

    module = importlib.import_module(f'cdash.ops.{command}')
    message = 'synthetic diagnostic ' + 'x' * 200 + 'truncated tail'

    def fail(*args, **kwargs):
        raise error(message)

    monkeypatch.setattr(module, 'db_lock', fail)
    result = CliRunner().invoke(app, [command])
    assert result.exit_code == 1
    detail = error.__name__
    if error is not RuntimeError:
        detail += ': ' + message[:200]
    assert result.output == f'{command.capitalize()} failed: {detail}\n'


@pytest.mark.parametrize('command', ['backup', 'compact'])
def test_run_lock_exit(stores, command):
    with run_lock(stores, command):
        result = CliRunner().invoke(app, [command])
    assert result.exit_code == 75


@pytest.mark.parametrize('command', ['backup', 'compact'])
def test_missing_database_exit(command):
    assert CliRunner().invoke(app, [command]).exit_code == 1


def seed_retention(paths):
    with market.write_session(paths, 'test') as conn:
        for index, delta in enumerate([-1, 0, 1]):
            ts = NOW - timedelta(days=45) + timedelta(microseconds=delta)
            conn.execute('INSERT INTO wallet_fills (address, tid, ts) VALUES (?, ?, ?)',
                         ['a', str(index), ts])
            conn.execute('INSERT INTO wallet_funding (address,ts,instrument,amount) VALUES (?, ?, ?, ?)',
                         ['a', ts, 'BTC', index])
            closed = NOW.replace(year=2025) + timedelta(microseconds=delta)
            conn.execute('INSERT INTO wallet_trips (address,instrument,open_ts,close_ts,realized_pnl,fees) VALUES (?, ?, ?, ?, ?, ?)',
                         ['a', 'BTC', closed - timedelta(days=2), closed, 10, 1])
            day = NOW.replace(year=2025).date() + timedelta(days=delta)
            conn.execute('INSERT INTO wallet_daily (address, date, segment) VALUES (?, ?, ?)',
                         ['a', day, 'crypto'])
        # An unclosed trip and a recently closed old trip must survive.
        conn.execute("INSERT INTO wallet_trips (address,instrument,open_ts,close_ts,realized_pnl,fees) VALUES ('b', 'BTC', ?, NULL, 0, 0)",
                     [NOW - timedelta(days=800)])
        conn.execute("INSERT INTO wallet_trips (address,instrument,open_ts,close_ts,realized_pnl,fees) VALUES ('c', 'BTC', ?, ?, 0, 0)",
                     [NOW - timedelta(days=800), NOW])
        cutoff = NOW - timedelta(days=30)
        times = [cutoff.replace(minute=0), cutoff.replace(minute=5),
                 cutoff - timedelta(microseconds=1), cutoff, cutoff + timedelta(minutes=1),
                 cutoff - timedelta(hours=1)]
        for address, instrument in [('a', 'BTC'), ('a', 'ETH'), ('b', 'BTC')]:
            for ts in times:
                conn.execute('INSERT INTO wallet_positions (ts, address, instrument, size) '
                             'VALUES (?, ?, ?, ?)', [ts, address, instrument, ts.minute])
        # A non-retained table with old rows must be preserved.
        conn.execute("INSERT INTO funding (instrument_id, ts) VALUES ('hl:BTC', ?)",
                     [NOW - timedelta(days=800)])


def test_compact_retention_and_recovery(stores):
    seed_retention(stores)
    before = counts(stores)
    assert compact(stores, now=NOW) == 0
    after = counts(stores)
    deleted = {'wallet_fills': 1, 'wallet_funding': 1, 'wallet_trips': 1,
               'wallet_daily': 1, 'wallet_positions': 6}
    for key, value in before.items():
        assert after[key] == value - deleted.get(key[1], 0)
    recovery, = stores.backups.glob('pre-compact-*.duckdb')
    with duckdb.connect(str(recovery), read_only=True) as conn:
        assert table_counts(conn) == before
    with market.connect(stores) as conn:
        positions = conn.execute("SELECT ts, size FROM wallet_positions "
                                 "WHERE address = 'a' AND instrument = 'BTC' ORDER BY ts").fetchall()
        cutoff = NOW - timedelta(days=30)
        assert [r[0] for r in positions] == [cutoff - timedelta(hours=1),
                                            cutoff.replace(minute=0), cutoff,
                                            cutoff + timedelta(minutes=1)]
        assert positions[1][1] == 0
    # New file still enforces keys and accepts subsequent writes.
    with market.write_session(stores, 'test') as conn:
        with pytest.raises(duckdb.ConstraintException):
            conn.execute("INSERT INTO instruments (instrument_id) VALUES ('hl:BTC')")
        conn.execute("INSERT INTO instruments (instrument_id) VALUES ('hl:ETH')")
    assert compact(stores, now=NOW + timedelta(seconds=1)) == 0
    assert not recovery.exists()
    assert len(list(stores.backups.glob('pre-compact-*.duckdb'))) == 1


def test_dry_run_unchanged(stores, capsys):
    seed_retention(stores)
    before = stores.db_path.read_bytes()
    original = counts(stores)
    assert compact(stores, now=NOW, dry_run=True) == 0
    assert 'would delete' in capsys.readouterr().out
    assert stores.db_path.read_bytes() == before
    assert counts(stores) == original
    assert not list(stores.backups.iterdir())
    assert CliRunner().invoke(app, ['compact', '--dry-run']).exit_code == 0


def test_rewrite_failure_preserves_live_and_previous_recovery(stores, monkeypatch):
    import cdash.ops.compact as module

    seed_retention(stores)
    before = counts(stores)
    previous = stores.backups / 'pre-compact-20260101T000000.duckdb'
    previous.write_bytes(b'previous recovery')

    def fail(*args):
        raise OSError('synthetic failure')

    monkeypatch.setattr(module, 'rewrite', fail)
    assert compact(stores, now=NOW) == 1
    assert counts(stores) == before
    assert previous.read_bytes() == b'previous recovery'
    assert not list(stores.root.glob('*.partial*'))


@pytest.mark.parametrize('command', ['backup', 'compact'])
def test_writer_timeout(stores, monkeypatch, command):
    import importlib

    module = importlib.import_module(f'cdash.ops.{command}')

    def busy(paths, wait_s, job):
        assert wait_s == 300
        raise LockBusy()

    monkeypatch.setattr(module, 'db_lock', busy)
    assert CliRunner().invoke(app, [command]).exit_code == 75


def test_failed_backup_not_published(stores, monkeypatch):
    import cdash.ops.backup as module

    def corrupt(source, target):
        target.write_bytes(b'not a database')

    monkeypatch.setattr(module.shutil, 'copyfile', corrupt)
    assert backup(stores, now=NOW) == 1
    assert not list(stores.backups.iterdir())


def test_verification_mismatch_preserves_live(stores, monkeypatch):
    import cdash.ops.compact as module

    seed_retention(stores)
    before = counts(stores)
    original = module.table_counts
    calls = 0

    def mismatch(conn):
        nonlocal calls
        calls += 1
        result = original(conn)
        if calls == 2:
            result[('main', 'instruments')] += 1
        return result

    monkeypatch.setattr(module, 'table_counts', mismatch)
    assert compact(stores, now=NOW) == 1
    assert counts(stores) == before
    assert not list(stores.backups.iterdir())


def test_calendar_year_leap_day(stores):
    from cdash.ops.compact import retention

    now = datetime(2024, 2, 29, 12, tzinfo=UTC)
    with market.write_session(stores, 'test') as conn:
        conn.execute("INSERT INTO wallet_daily (address, date, segment) VALUES "
                     "('a', '2023-02-27', 'crypto'), ('a', '2023-02-28', 'crypto')")
        assert retention(conn, now=now, dry_run=False)['wallet_daily'] == 1
        assert conn.execute('SELECT date::VARCHAR FROM wallet_daily').fetchone()[0] == '2023-02-28'
