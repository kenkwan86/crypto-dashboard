"""Synthetic, offline import parity and source immutability checks."""

import hashlib
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from analytics import data_access
from cdash.cli import app
from cdash.importer.v1 import import_v1
from cdash.paths import DataPaths
from cdash.store import market
from collectors import common

NOW = pd.Timestamp('2026-12-07T10:00Z')
TS = pd.Timestamp('2026-12-06T00:00Z')


def write(source, name, rows):
    path = source / name
    path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(rows).to_parquet(path, index=False)
    return path


def fingerprint(source):
    return {p.relative_to(source): (p.stat().st_mtime_ns, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in source.rglob('*') if p.is_file()}


def rows(paths, table):
    with market.connect(paths) as conn:
        return conn.execute(f'SELECT * FROM {table}').fetchdf()


@pytest.fixture
def tree(tmp_path):
    source = tmp_path / 'v1'
    source.mkdir()
    return source, DataPaths(tmp_path / 'v2')


@pytest.mark.parametrize('table,payload,value', [
    ('ohlcv', dict(exchange='binance', symbol='BTC', open=1, high=2, low=0, volume=3), 'close'),
    ('funding', dict(exchange='binance', symbol='BTC', interval_h=8), 'rate'),
    ('open_interest', dict(exchange='binance', symbol='BTC'), 'oi_usd'),
    ('liquidations', dict(symbol='BTC', interval='1h', short_usd=2), 'long_usd'),
    ('options_dvol', dict(currency='BTC', open=1, high=2, low=0), 'close'),
    ('options_chain', dict(instrument='BTC-25DEC26-100-C', currency='BTC', expiry='25DEC26',
                          strike=100, option_type='C', open_interest=1, underlying_price=100, volume=2), 'mark_iv'),
])
def test_v1_sql_parity(tree, monkeypatch, table, payload, value):
    source, paths = tree
    # Independent keys exercise ingestion time, filename, row number, and funding kind.
    for tag, ingested, amount in [('cloud', None, 10), ('local', NOW, 20), ('vps', NOW, 30)]:
        data = []
        for hour in range(4):
            row = payload | dict(ts=TS + pd.Timedelta(hours=hour), **{value: amount})
            if hour != 0:
                row['ingested_at'] = ingested
            if table == 'funding' and hour == 3:
                row['kind'] = 'settled' if tag == 'cloud' else 'live'
            data.extend([row, row | {value: amount + 1}])
        write(source, f'{table}/2026-{tag}.parquet', data)
    # An untagged older file and a row stored in the wrong year still reconcile globally.
    write(source, f'{table}/2025.parquet', [payload | dict(ts=TS, **{value: 99})])
    before = fingerprint(source)
    monkeypatch.setattr(common, 'DATA_DIR', source)
    monkeypatch.setattr(data_access, 'DATA_DIR', source)
    expected = data_access.query(data_access.deduped_sql(table)).sort_values('ts')
    assert import_v1(paths, NOW, source) == 0
    target = {'ohlcv': 'candles', 'open_interest': 'market_snapshots'}.get(table, table)
    actual = rows(paths, target).sort_values('ts')
    assert actual[value].tolist() == expected[value].tolist()
    assert actual.import_source.tolist() == ['v1:' + Path(p).relative_to(source).as_posix()
                                              for p in expected._source_file]
    assert actual.writer.tolist() == [Path(p).stem.split('-')[1] for p in expected._source_file]
    assert actual.ingested_at.isna().tolist() == expected.ingested_at.isna().tolist()
    assert import_v1(paths, NOW, source) == 0
    pd.testing.assert_frame_equal(rows(paths, target).sort_values('ts').reset_index(drop=True),
                                  actual.reset_index(drop=True))
    assert fingerprint(source) == before


def test_mapping_phase_zero_and_activity(tree):
    source, paths = tree
    universe = dict(base='1000PEPE', binance_symbol='1000PEPE/USDT:USDT',
                    bybit_symbol='1000PEPE/USDT:USDT', hyperliquid_symbol='kPEPE/USDC:USDC',
                    rank=1, quote_volume=100)
    write(source, 'universe.parquet', [universe])
    write(source, 'universe_history/20261206T000000000000Z.parquet', [universe | dict(effective_at=TS)])
    write(source, 'universe-history/2026-12-07.parquet', [universe])
    write(source, 'funding/2026.parquet', [dict(ts=TS, symbol='1000PEPE', exchange='hyperliquid', rate=.01, interval_h=1)])
    write(source, 'open_interest/2026.parquet', [dict(ts=TS, symbol='1000PEPE', exchange=e, oi_usd=10)
                                               for e in ['hyperliquid', 'binance', 'bybit', 'coinalyze_agg']])
    write(source, 'hl_snapshots/2026-12.parquet', [dict(ts=TS, venue='xyz', instrument='xyz:NVDA',
          delisted=False, mark_px=100, oi_usd=200, funding_1h=.001)])
    write(source, 'hl_leaderboard/2026-12-06.parquet', [dict(address='0xabc', observed_at=TS,
          account_value=100, day_pnl=5, day_roi=.05, day_vlm=1000, display_name='A')])
    batch = [dict(ts=TS, address='a', instrument='xyz:NVDA', side=side, notional_usd=10, trades=2)
             for side in ['B', 'A']]
    write(source, 'wallets/activity/2026-12-06/a.parquet', batch)
    write(source, 'wallets/activity/2026-12-06/_ignore.parquet', batch)
    (source / 'wallets/activity/2026-12-06/b.parquet.tmp').write_bytes(b'partial')
    write(source, 'wallets/research.parquet', batch)
    before = fingerprint(source)
    assert import_v1(paths, NOW, source) == 0
    assert set(rows(paths, 'market_snapshots').instrument_id) == {
        'hl:xyz:NVDA', 'hl:kPEPE', 'binance:1000PEPEUSDT', 'bybit:1000PEPEUSDT', 'coinalyze:1000PEPE'}
    ins = rows(paths, 'instruments').set_index('instrument_id')
    assert ins.loc['hl:kPEPE', 'legacy_symbol'] == '1000PEPE'
    assert ins.loc['hl:xyz:NVDA', 'asset_class'] == 'equity'
    assert len(rows(paths, 'universe_membership')) == 6
    assert rows(paths, 'funding').writer.isna().all()
    assert rows(paths, 'leaderboard_daily').observed_at.iloc[0] == TS
    assert rows(paths, 'wallet_activity').notional_usd.iloc[0] == 20
    assert import_v1(paths, NOW, source) == 0
    assert rows(paths, 'wallet_activity').trades.iloc[0] == 4
    assert fingerprint(source) == before
    write(source, 'wallets/activity/2026-12-06/b.parquet', batch)
    assert import_v1(paths, NOW, source) == 0
    assert rows(paths, 'wallet_activity').notional_usd.iloc[0] == 40
    assert len(rows(paths, 'spool_ingested')) == 2


def test_native_protection_updates_and_dry_run(tree):
    source, paths = tree
    row = dict(ts=TS, symbol='BTC', exchange='binance', rate=.01, interval_h=8, kind='settled')
    path = write(source, 'funding/2026-local.parquet', [row])
    out = []
    assert import_v1(paths, NOW, source, dry_run=True, emit=out.append) == 0
    assert not paths.root.exists()
    assert 'inserted=1' in out[-1]
    assert import_v1(paths, NOW, source) == 0
    write(source, path.relative_to(source), [row | dict(rate=.02)])
    assert import_v1(paths, NOW, source) == 0
    assert rows(paths, 'funding').rate.iloc[0] == .02
    with market.write_session(paths, 'test') as conn:
        conn.execute("UPDATE funding SET rate=.03, writer='cdash'")
    before = fingerprint(paths.root)
    assert import_v1(paths, NOW, source, dry_run=True, emit=out.append) == 0
    assert fingerprint(paths.root) == before
    assert 'skipped-native=1' in out[-1]
    assert import_v1(paths, NOW, source) == 0
    assert rows(paths, 'funding').rate.iloc[0] == .03


def test_activity_transaction_failure_retries(tree, monkeypatch):
    from cdash.importer import v1
    source, paths = tree
    write(source, 'wallets/activity/2026-12-06/a.parquet', [dict(ts=TS, address='a',
          instrument='BTC', notional_usd=10, trades=1, side='B')])
    original = v1.apply
    def fail(conn, table, frame, **kwargs):
        result = original(conn, table, frame, **kwargs)
        if table == 'wallet_activity':
            raise ValueError('after write')
        return result
    monkeypatch.setattr(v1, 'apply', fail)
    assert import_v1(paths, NOW, source) == 1
    assert rows(paths, 'wallet_activity').empty
    assert rows(paths, 'spool_ingested').empty
    assert len(rows(paths, 'quality_events')) == 1
    monkeypatch.setattr(v1, 'apply', original)
    assert import_v1(paths, NOW, source) == 0
    assert rows(paths, 'wallet_activity').trades.iloc[0] == 1


def test_cli(tree, monkeypatch):
    source, paths = tree
    monkeypatch.setenv('CDASH_DATA', str(paths.root))
    result = CliRunner().invoke(app, ['import', 'v1', '--source', str(source), '--dry-run'])
    assert result.exit_code == 0, result.output
    assert not paths.root.exists()
    with pytest.raises(ValueError, match='separate'):
        import_v1(DataPaths(source / 'dest'), NOW, source)


def test_auxiliary_native_rows_and_new_batch_preview(tree):
    source, paths = tree
    batch = [dict(ts=TS, address='a', instrument='BTC', side='B', notional_usd=10, trades=1)]
    for name in ['a', 'b']:
        write(source, f'wallets/activity/2026-12-06/{name}.parquet', batch)
    output = []
    assert import_v1(paths, NOW, source, dry_run=True, emit=output.append) == 0
    assert 'inserted=1, updated=1' in output[-1]
    assert import_v1(paths, NOW, source) == 0
    with market.write_session(paths, 'test') as conn:
        conn.execute("UPDATE wallet_activity SET writer='cdash', notional_usd=123")
    write(source, 'wallets/activity/2026-12-06/c.parquet', batch)
    assert import_v1(paths, NOW, source, emit=output.append) == 0
    assert 'skipped-native=1' in output[-1]
    assert rows(paths, 'wallet_activity').notional_usd.iloc[0] == 123
    assert len(rows(paths, 'spool_ingested')) == 3


def test_explicit_writer_and_missing_hl_mapping(tree):
    source, paths = tree
    write(source, 'funding/2026-vps.parquet', [dict(ts=TS, symbol='ETH', exchange='hyperliquid',
          rate=.01, interval_h=1, writer='recorded-writer', ingested_at=NOW)])
    assert import_v1(paths, NOW, source) == 0
    result = rows(paths, 'funding').iloc[0]
    assert result.writer == 'recorded-writer'
    assert result.instrument_id == 'hl:ETH'
    assert result.ingested_at == NOW
    assert result.import_source == 'v1:funding/2026-vps.parquet'


def test_bad_parquet_is_a_failed_run_and_quality_event(tree):
    source, paths = tree
    (source / 'hl_snapshots').mkdir()
    (source / 'hl_snapshots/2026-12.parquet').write_bytes(b'incomplete')
    assert import_v1(paths, NOW, source) == 1
    assert rows(paths, 'market_snapshots').empty
    assert rows(paths, 'runs').status.tolist() == ['failed']
    assert rows(paths, 'quality_events').source.tolist() == ['v1:hl_snapshots/2026-12.parquet']


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('table', ['market_snapshots', 'funding'])
def test_cross_family_merge_is_order_independent(tree, table, reverse):
    from cdash.importer.v1 import apply

    _, paths = tree
    family = 'open_interest' if table == 'market_snapshots' else 'funding'
    legacy_path = f'v1:{family}/2026-vps.parquet'
    phase0_path = 'v1:hl_snapshots/2026-12.parquet'
    common = dict(instrument_id='hl:BTC', ts=TS, writer='vps', ingested_at=NOW)
    if table == 'market_snapshots':
        legacy_values = dict(oi_usd=123., source='hyperliquid')
        phase0_values = dict(oi_usd=999., mark_px=100., oracle_px=101.,
                             funding_rate=.001, funding_interval_h=1., source='v1:hl_snapshots')
        metric = 'oi_usd'
        filled = {'mark_px': 100., 'oracle_px': 101., 'funding_rate': .001}
    else:
        legacy_values = dict(rate=.002, interval_h=8., kind='settled', source='hyperliquid')
        phase0_values = dict(rate=.001, interval_h=1., kind='live', premium=.003,
                             source='v1:hl_snapshots')
        metric = 'rate'
        filled = {'premium': .003, 'interval_h': 8., 'kind': 'settled'}
    legacy = common | legacy_values | dict(import_source=legacy_path)
    phase0 = common | phase0_values | dict(import_source=phase0_path)
    ordered = [phase0, legacy] if reverse else [legacy, phase0]
    with market.write_session(paths, 'test') as conn:
        market.run_migrations(conn)
        for row in ordered:
            apply(conn, table, pd.DataFrame([row]))
        for _ in range(2):
            for row in ordered:
                apply(conn, table, pd.DataFrame([row]))
        stored = conn.execute(f'SELECT * FROM {table}').fetchdf().iloc[0]
        assert stored[metric] == legacy_values[metric]
        assert stored.source == 'hyperliquid'
        assert stored.import_source == ordered[0]['import_source']
        assert list(stored.merged_sources) == [ordered[1]['import_source']]
        for name, value in filled.items():
            assert stored[name] == value
        # A changed file within the legacy family still refreshes its series.
        apply(conn, table, pd.DataFrame([legacy | {metric: 456.}]))
        apply(conn, table, pd.DataFrame([phase0]))
        assert conn.execute(f'SELECT {metric} FROM {table}').fetchone()[0] == 456.
        # Native data and its provenance are untouched by either family.
        conn.execute(f"UPDATE {table} SET writer='cdash'")
        before = conn.execute(f'SELECT * FROM {table}').fetchall()
        for row in ordered:
            apply(conn, table, pd.DataFrame([row]))
        assert conn.execute(f'SELECT * FROM {table}').fetchall() == before


@pytest.mark.parametrize('reverse', [False, True])
def test_import_hl_overlap_keeps_v1_oi(tree, reverse):
    source, paths = tree
    oi = ('open_interest/2026-vps.parquet', [dict(ts=TS, symbol='BTC',
          exchange='hyperliquid', oi_usd=123.)])
    snapshot = ('hl_snapshots/2026-12.parquet', [dict(ts=TS, venue='main', instrument='BTC',
                oi_usd=999., mark_px=100., oracle_px=101., funding_1h=.001)])
    ordered = [snapshot, oi] if reverse else [oi, snapshot]
    write(source, *ordered[0])
    assert import_v1(paths, NOW, source) == 0
    write(source, *ordered[1])
    before = fingerprint(source)
    for _ in range(2):
        assert import_v1(paths, NOW, source) == 0
        result = rows(paths, 'market_snapshots').iloc[0]
        assert result.oi_usd == 123.
        assert result.mark_px == 100.
        assert result.oracle_px == 101.
        assert result.funding_rate == .001
        assert result.import_source == 'v1:' + ordered[0][0]
    assert fingerprint(source) == before
