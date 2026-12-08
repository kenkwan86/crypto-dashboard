"""Read the HUD pointer and daily closes without opening a writable HUD connection."""

import sqlite3
from contextlib import closing
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from cdash.config import DEFAULT_CONFIG, load_instruments
from cdash.sources.hyperliquid import timestamp
from cdash.sources.result import Result

HUD_ROOT = Path('/home/kk/data/market-drivers-hud')
MAPPING = DEFAULT_CONFIG.with_name('cash_reference.yaml')


def read_only_uri(path):
    return Path(path).resolve().as_uri() + '?mode=ro'


def fetch_closes(now, *, root=HUD_ROOT, mapping_path=MAPPING, config=None):
    now = timestamp(now)
    result = Result()
    config = config or load_instruments()
    underlyings = {c.underlying for c in config.instruments.values() if c.underlying}
    try:
        mapping = yaml.safe_load(Path(mapping_path).read_text())
        if not isinstance(mapping, dict) or any(
            key not in underlyings or not isinstance(value, list) or not value
            or not all(isinstance(symbol, str) for symbol in value)
            for key, value in mapping.items()
        ):
            raise ValueError('Invalid cash reference mapping')
        generation = None
        store = Path(root) / 'control/state.sqlite3'
        try:
            with closing(sqlite3.connect(read_only_uri(store), uri=True)) as conn:
                row = conn.execute(
                    'SELECT c.generation_id, g.status FROM current_generation c '
                    'JOIN generation_catalog g USING (generation_id) WHERE c.id = 1'
                ).fetchone()
            if row:
                generation, status = row
                if status != 'published' or Path(generation).name != generation:
                    raise ValueError('Invalid HUD generation')
        except (sqlite3.Error, OSError) as error:
            result.fail('hud:store', error)
            # The legacy adapter is explicit, never a scan for the newest directory.
            if store.exists():
                raise
        layout = 'generation' if generation else 'legacy-flat'
        base = Path(root) / 'serving'
        if generation:
            base = base / 'generations' / generation
        data = pd.read_parquet(base / 'instrument_closes.parquet',
                               columns=['symbol', 'date', 'close', 'source'])
        data['date'] = pd.to_datetime(data['date'], errors='raise').dt.date
        data = data[data.date < now.date()]
        rows, covered = [], set()
        for underlying, symbols in mapping.items():
            # Use one explicitly preferred symbol for the whole series, never splice proxies.
            symbol = next((s for s in symbols if (data.symbol == s).any()), None)
            if symbol is None:
                continue
            selected = data[data.symbol == symbol]
            if selected.date.duplicated().any() or selected.source.isna().any():
                raise ValueError('Ambiguous HUD closes')
            prices = pd.to_numeric(selected.close, errors='raise')
            if not np.isfinite(prices).all() or (prices <= 0).any():
                raise ValueError('Invalid HUD closes')
            covered.add(underlying)
            for item in selected.to_dict('records'):
                rows.append(dict(underlying=underlying, date=item['date'], close=item['close'],
                                 source=f"hud:{layout}:{symbol}:{item['source']}",
                                 hud_generation_id=generation))
        result.add('cash_reference', rows)
        # Only US cash-session underlyings can have a cash close; crypto, FX and other markets
        # never do, so they are not coverage gaps.
        nyse = {c.underlying for c in config.instruments.values()
                if c.underlying and c.session_calendar == 'NYSE'}
        gaps = sorted(nyse - covered)
        if gaps:
            result.errors['hud:coverage'] = dict(
                severity='warning', message=f'HUD layout: {layout}; no cash close for {len(gaps)} NYSE '
                f'underlyings: ' + ', '.join(gaps))
        if not rows:
            result.fail('hud:closes', ValueError())
    except Exception as error:
        result.fail('hud:closes', error)
    return result
