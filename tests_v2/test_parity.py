"""Frozen parity, exact counts, numeric tolerance and source immutability."""
import hashlib
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from cdash.cli import app
from cdash.parity import v1


def tree_state(root):
    return {p.relative_to(root): (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in root.rglob('*') if p.is_file()}


@pytest.fixture
def frozen(tmp_path):
    root = tmp_path / 'frozen'
    root.mkdir()
    times = pd.date_range('2025-01-01', periods=100, freq='8h', tz='UTC')
    for table, fields in {
        'funding': dict(rate=.001, interval_h=8.),
        'open_interest': dict(oi_usd=1000.),
        'ohlcv': dict(open=100., high=110., low=90., close=101., volume=10.),
    }.items():
        (root / table).mkdir()
        pd.DataFrame([dict(symbol='BTC', exchange='binance', ts=t, **fields)
                      for t in times]).to_parquet(root / table / '2025.parquet')
    pd.DataFrame([dict(base='BTC', rank=1, binance_symbol='BTC/USDT:USDT',
                       bybit_symbol=None, hyperliquid_symbol=None, quote_volume=100.)]).to_parquet(root / 'universe.parquet')
    return root


def test_frozen_parity_and_perturbation(frozen, tmp_path, monkeypatch):
    before = tree_state(frozen)
    report = tmp_path / 'report.md'
    now = pd.Timestamp('2025-02-05T09:00Z')
    assert v1.parity(frozen, now, report) == 0, report.read_text()
    original = v1.runner.run

    def perturbed(*args, **kwargs):
        outputs = original(*args, **kwargs)
        outputs['cross_sectional_table'].iloc[0, 0] += 1e-6
        return outputs

    monkeypatch.setattr(v1.runner, 'run', perturbed)
    assert v1.parity(frozen, now, report) == 1
    assert 'cross_sectional_table' in report.read_text()
    assert 'funding_rate' in report.read_text()
    assert tree_state(frozen) == before


def test_live_guard_and_alias(tmp_path):
    live = Path('/home/kk/code/crypto-dashboard/data')
    alias = tmp_path / 'alias'
    alias.symlink_to(live)
    for path in (live, alias):
        with pytest.raises(ValueError, match='frozen copy'):
            v1.frozen_source(path)


def test_comparison_keys_counts_nan_and_tolerance():
    a = pd.DataFrame({'symbol': ['BTC', 'ETH'], 'value': [1., float('nan')], 'count': [1, 2]})
    assert v1.compare('x', a, a.iloc[::-1], {})['passed']
    b = a.copy()
    b.loc[0, 'value'] += 1e-6
    result = v1.compare('x', a, b, {})
    assert not result['passed'] and result['mismatched_rows'] == 1
    assert result['first'][0]['column'] == 'value'
    assert v1.compare('x', a, b, {'x.value': 'test reason'})['passed']
    b = a.copy()
    b.loc[0, 'count'] = 2
    assert not v1.compare('x', a, b, {})['passed']
    assert not v1.compare('x', a, a.iloc[:1], {})['passed']


def test_analytics_migrates_fresh_root():
    result = CliRunner().invoke(app, ['analytics', 'run', '--as-of', '2026-01-01T00:00Z'])
    assert result.exit_code == 0, result.output


def test_old_schema_gets_clear_message_then_cli_migrates(tmp_path, monkeypatch):
    from cdash.analytics import data_access as da
    from cdash.paths import data_paths
    from cdash.store import market

    old = tmp_path / 'old-migrations'
    old.mkdir()
    (old / '0001_core.sql').write_text((market.MIGRATIONS_DIR / '0001_core.sql').read_text())
    with monkeypatch.context() as scoped:
        scoped.setattr(market, 'MIGRATIONS_DIR', old)
        with market.write_session(data_paths(), 'test') as conn:
            market.run_migrations(conn)
    with pytest.raises(RuntimeError, match='cdash validate'), da.read_session(data_paths()):
        pass
    result = CliRunner().invoke(app, ['analytics', 'run', '--as-of', '2026-01-01T00:00Z'])
    assert result.exit_code == 0, result.output


def test_import_preserves_chain_order_for_atm_ties(tmp_path, monkeypatch):

    from cdash.analytics import data_access as da
    from cdash.analytics import options_metrics
    from cdash.importer import v1 as importer
    from cdash.importer.v1 import import_v1
    from cdash.paths import data_paths

    source = tmp_path / 'chain-source'
    directory = source / 'options_chain'
    directory.mkdir(parents=True)
    stamp = pd.Timestamp('2026-11-04T01:25:13.975963Z')
    rows = [dict(instrument=f'ETH-13NOV26-{strike}-{side}', currency='ETH',
                 ts=stamp, expiry='13NOV26', strike=float(strike), option_type=side,
                 mark_iv=50.79 if side == 'C' else 50.78, underlying_price=2268.64,
                 open_interest=10., volume=1.)
            for strike in range(1800, 3001, 50) for side in ('C', 'P')]
    file = directory / '2026.parquet'
    pd.DataFrame(rows + [rows[0]]).to_parquet(file)
    captured = []
    original = importer.reconcile

    def record_order(*args, **kwargs):
        count, frame = original(*args, **kwargs)
        captured.append(frame.copy())
        return count, frame

    monkeypatch.setattr(importer, 'reconcile', record_order)
    paths = data_paths()
    assert import_v1(paths, stamp, source, emit=lambda _: None) == 0
    reconciled = captured[0]
    assert reconciled.v1_row_order.tolist() == list(range(len(rows)))
    with da.read_session(paths, now=stamp):
        loaded = options_metrics.load_chain()
        assert loaded.instrument.tolist() == reconciled.instrument.tolist()
        assert (loaded.ts == stamp).all()
        expected = reconciled.iloc[(reconciled.strike - reconciled.underlying_price).abs().argsort().iloc[0]]
        actual = options_metrics.chain_metrics()
        assert actual.iloc[0].atm_iv == expected.mark_iv
    # Reimport must retain the order as well as the keyed payload.
    assert import_v1(paths, stamp, source, emit=lambda _: None) == 0
    with da.read_session(paths, now=stamp):
        assert options_metrics.load_chain().instrument.tolist() == reconciled.instrument.tolist()


def test_known_differences_are_only_exact_duplicate_scalars():
    import yaml

    known = yaml.safe_load(v1.CONFIG.read_text())
    assert set(known) == {
        f'{prefix}.{table}.duplicate_rows.value'
        for prefix in ('snapshot.health', 'snapshot_facts.data_quality')
        for table in ('ohlcv', 'funding', 'open_interest', 'liquidations', 'options_dvol', 'options_chain')
    } | {'snapshot.coverage.duplicate_rows'}
    a, b = pd.DataFrame({'value': [2]}), pd.DataFrame({'value': [0]})
    result = v1.compare('snapshot.health.funding.duplicate_rows', a, b, known)
    assert result['passed'] and result['known'] and result['mismatched_rows'] == 1
    assert not v1.compare('snapshot.health.funding.expected', a, b, known)['passed']
