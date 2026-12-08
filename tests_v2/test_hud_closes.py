"""HUD pointer contract using only temporary read-only source stores."""

import sqlite3
from contextlib import closing
from pathlib import Path

import pandas as pd
import pytest
import yaml

from cdash.config import load_instruments
from cdash.paths import data_paths
from cdash.pipeline.jobs import execute
from cdash.sources.hud_closes import fetch_closes, read_only_uri
from cdash.store import market

NOW = pd.Timestamp('2026-12-07', tz='UTC')


def hud(tmp_path, *, legacy=False):
    root = tmp_path / 'hud'
    store = root / 'control/state.sqlite3'
    store.parent.mkdir(parents=True)
    with sqlite3.connect(store) as conn:
        conn.executescript('CREATE TABLE current_generation (id INTEGER, generation_id TEXT);'
                           'CREATE TABLE generation_catalog (generation_id TEXT, status TEXT);')
        if not legacy:
            conn.execute("INSERT INTO current_generation VALUES (1, 'chosen')")
            conn.execute("INSERT INTO generation_catalog VALUES ('chosen', 'published')")
    base = root / 'serving' if legacy else root / 'serving/generations/chosen'
    base.mkdir(parents=True)
    pd.DataFrame([
        dict(symbol='EQ:NVDA', date='2026-12-04', close=140., source='polygon'),
        dict(symbol='EQ:NVDA', date='2026-12-07', close=999., source='polygon'),
        dict(symbol='SPX', date='2026-12-04', close=6000., source='fred'),
        dict(symbol='ALIEN', date='2026-12-04', close=1., source='unknown'),
    ]).to_parquet(base / 'instrument_closes.parquet')
    return root, store


@pytest.mark.parametrize('legacy', [False, True])
def test_hud_contract_read_only_upsert_and_coverage(tmp_path, legacy):
    root, store = hud(tmp_path, legacy=legacy)
    before = store.stat().st_mtime_ns
    result = fetch_closes(NOW, root=root)
    assert not result.degraded
    rows = result.tables['cash_reference']
    assert len(rows) == 2
    assert {r['underlying'] for r in rows} == {'NVDA', 'SPX'}
    assert {r['hud_generation_id'] for r in rows} == ({None} if legacy else {'chosen'})
    layout = 'legacy-flat' if legacy else 'generation'
    assert all(f'hud:{layout}:' in r['source'] for r in rows)
    assert 'no cash close for' in result.errors['hud:coverage']['message']
    assert 'AAPL' in result.errors['hud:coverage']['message']
    with closing(sqlite3.connect(read_only_uri(store), uri=True)) as conn:
        with pytest.raises(sqlite3.OperationalError, match='readonly'):
            conn.execute('CREATE TABLE forbidden (x)')
    assert store.stat().st_mtime_ns == before
    paths = data_paths()
    for _ in range(2):
        assert execute(paths, 'hud-test', NOW, lambda: [('hud', result)]) == 0
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM cash_reference').fetchone()[0] == 2


def test_missing_and_corrupt_hud_are_quality_events(tmp_path):
    result = fetch_closes(NOW, root=tmp_path / 'missing')
    assert result.degraded and not result.tables
    assert 'hud:store' in result.errors
    root, store = hud(tmp_path)
    store.write_bytes(b'not sqlite')
    result = fetch_closes(NOW, root=root)
    assert result.degraded and not result.tables


def test_missing_current_artifact_never_uses_another_generation(tmp_path):
    root, _ = hud(tmp_path)
    (root / 'serving/generations/chosen/instrument_closes.parquet').unlink()
    assert fetch_closes(NOW, root=root).degraded


def test_mapping_contains_only_configured_underlyings():
    config = load_instruments()
    mapping = yaml.safe_load(Path('config/cash_reference.yaml').read_text())
    assert set(mapping) <= {c.underlying for c in config.instruments.values()}


def test_daily_wires_hud_and_records_unavailable_store(tmp_path, monkeypatch):
    from unittest.mock import MagicMock

    from cdash.pipeline.daily import daily
    from cdash.sources.result import Result

    root, _ = hud(tmp_path)
    monkeypatch.setattr('cdash.pipeline.daily.fetch_universe', lambda *args: Result())
    monkeypatch.setattr('cdash.pipeline.daily.fetch_closes',
                        lambda now: fetch_closes(now, root=root))
    options, hl = MagicMock(), MagicMock()
    options.fetch.return_value = Result()
    hl.fetch_leaderboard.return_value = [dict(date=NOW.date(), address='0xabc')]
    paths = data_paths()
    assert daily(paths, NOW, deribit=options, hl=hl) == 0
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM cash_reference').fetchone()[0] == 2
    monkeypatch.setattr('cdash.pipeline.daily.fetch_closes',
                        lambda now: fetch_closes(now, root=tmp_path / 'missing'))
    assert daily(paths, NOW, deribit=options, hl=hl) == 3
    with market.connect(paths) as conn:
        assert conn.execute("SELECT count(*) FROM quality_events WHERE source='hud:store'").fetchone()[0] == 1
