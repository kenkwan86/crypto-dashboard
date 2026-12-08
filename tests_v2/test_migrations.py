"""Exercise upgrades with stored rows, not just fresh empty schemas."""

from datetime import UTC, date, datetime

import duckdb
import pytest

from cdash.paths import data_paths
from cdash.store import market

MIGRATIONS = sorted(market.MIGRATIONS_DIR.glob('[0-9][0-9][0-9][0-9]_*.sql'))


def seed_tables(conn):
    """Populate every data table and column in the historical schema."""
    tables = conn.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_type = 'BASE TABLE' AND table_name <> 'schema_migrations'"
    ).fetchall()
    snapshots = {}
    for (table,) in tables:
        columns = conn.execute(f'DESCRIBE {market.identifier(table)}').fetchall()
        rows = []
        for n in range(3):
            values = {
                'VARCHAR': ['xyz:NVDA', 'BTC', 'hl:xyz:TSLA'][n],
                'DOUBLE': 125.5 + n, 'BIGINT': 10 + n, 'INTEGER': 1 + n,
                'BOOLEAN': bool(n % 2), 'JSON': '{"fixture": true}',
                'VARCHAR[]': ['v1:funding/synthetic'],
                'DATE': date(2026, 12, 1 + n),
                'TIMESTAMP WITH TIME ZONE': datetime(2026, 12, 1 + n, tzinfo=UTC),
            }
            rows.append(tuple(values[column[1]] for column in columns))
        conn.executemany(
            f'INSERT INTO {market.identifier(table)} VALUES '
            f'({", ".join("?" for _ in columns)})', rows,
        )
        snapshots[table] = ([column[0] for column in columns], rows)
    return snapshots


def assert_preserved(conn, snapshots):
    for table, (columns, rows) in snapshots.items():
        columns = columns.copy()
        if table == 'wallet_activity' and 'instrument' in columns:
            index = columns.index('instrument')
            columns[index] = 'instrument_id'
            rows = [tuple(
                ('hl:' + value if not value.startswith('hl:') else value) if i == index
                else value for i, value in enumerate(row)
            ) for row in rows]
        actual = conn.execute(
            f'SELECT {", ".join(map(market.identifier, columns))} '
            f'FROM {market.identifier(table)} ORDER BY 1, 2'
        ).fetchall()
        assert actual == sorted(rows, key=lambda row: row[:2]), table


def schema(conn):
    return (
        conn.execute('SELECT table_name, column_name, data_type, is_nullable, column_default '
                     'FROM information_schema.columns ORDER BY table_name, ordinal_position')
        .fetchall(),
        conn.execute('SELECT table_name, constraint_type, constraint_column_names '
                     'FROM duckdb_constraints() ORDER BY ALL').fetchall(),
    )


@pytest.mark.parametrize('migration', MIGRATIONS, ids=lambda path: path.stem)
def test_each_migration_with_populated_tables(migration):
    version = int(migration.name[:4])
    with market.write_session(data_paths(), 'test') as conn:
        market.run_migrations(conn, until=version - 1)
        snapshots = seed_tables(conn)
        assert market.run_migrations(conn, until=version) == [migration.stem]
        if version < 10:
            # No instrument rename until 0010.
            for table, (columns, rows) in snapshots.items():
                actual = conn.execute(
                    f'SELECT {", ".join(map(market.identifier, columns))} '
                    f'FROM {market.identifier(table)} ORDER BY 1, 2'
                ).fetchall()
                assert actual == sorted(rows, key=lambda row: row[:2]), table
        else:
            assert_preserved(conn, snapshots)
        assert market.run_migrations(conn, until=version) == []


def test_upgrade_from_0009_preserves_rows_and_matches_fresh_schema():
    paths = data_paths()
    with market.write_session(paths, 'test') as conn:
        assert len(market.run_migrations(conn, until=9)) == 9
        snapshots = seed_tables(conn)
    # Reopen to exercise persisted rows and primary-key indexes, as on deployment.
    with market.write_session(paths, 'test') as conn:
        assert market.run_migrations(conn) == ['0010_wallet_stream', '0011_wallet_scores', '0012_cost_samples', '0013_wallet_follow', '0014_wallet_screen']
        assert_preserved(conn, snapshots)
        assert conn.execute('SELECT DISTINCT open_tid FROM wallet_trips').fetchall() == [('',)]
        assert conn.execute('SELECT count(*) FROM wallet_activity WHERE '
                            'buy_notional_usd IS NULL AND sell_notional_usd IS NULL '
                            'AND first_ts IS NULL AND last_ts IS NULL').fetchone() == (3,)
        assert conn.execute('SELECT count(*) FROM wallets WHERE role IS NULL '
                            'AND role_checked_at IS NULL AND role_master IS NULL').fetchone() == (3,)
        with duckdb.connect(':memory:') as fresh:
            market.run_migrations(fresh)
            assert schema(conn) == schema(fresh)
    with market.write_session(paths, 'test') as conn:
        assert market.run_migrations(conn) == []
        assert_preserved(conn, snapshots)


def test_failed_commit_keeps_original_error(tmp_path, monkeypatch):
    migrations = tmp_path / 'migrations'
    migrations.mkdir()
    (migrations / '0001_test.sql').write_text('CREATE TABLE sample (id INTEGER);')
    monkeypatch.setattr(market, 'MIGRATIONS_DIR', migrations)
    original = duckdb.TransactionException('original commit failure')
    with duckdb.connect(':memory:') as conn:
        class FailedCommit:
            def execute(self, sql, *args):
                if sql == 'COMMIT':
                    conn.execute('ROLLBACK')  # Simulate COMMIT already ending the transaction.
                    raise original
                return conn.execute(sql, *args)

        with pytest.raises(duckdb.TransactionException) as caught:
            market.run_migrations(FailedCommit())
        assert caught.value is original
        assert conn.execute('SELECT count(*) FROM schema_migrations').fetchone() == (0,)
        assert conn.execute('SHOW TABLES').fetchall() == [('schema_migrations',)]
