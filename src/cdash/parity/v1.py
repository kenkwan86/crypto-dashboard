"""Compare frozen v1 analytics with a fresh v2 import, without touching either live store."""

import importlib
import json
import math
import sys
import tempfile
from contextlib import ExitStack
from pathlib import Path
from types import FunctionType
from unittest.mock import patch

import numpy as np
import pandas as pd
import yaml

from cdash.analytics import run as runner
from cdash.analytics.data_access import analytics_now
from cdash.importer.v1 import DEFAULT_SOURCE, import_v1
from cdash.paths import DataPaths

CONFIG = Path(__file__).resolve().parents[3] / 'config/parity_known_differences.yaml'


def frozen_source(source):
    source = Path(source).expanduser().resolve()
    if source == DEFAULT_SOURCE.resolve():
        raise ValueError('--v1-data must be a frozen copy, never the live v1 data directory')
    if not source.is_dir():
        raise ValueError('--v1-data must be an existing frozen directory')
    return source


class FixedPandas:
    """Override only module-local clock access; pandas internals remain untouched."""

    def __init__(self, now):
        class Timestamp:
            def __new__(cls, *args, **kwargs):
                return pd.Timestamp(*args, **kwargs)

            @staticmethod
            def now(tz=None):
                return now.tz_convert(tz) if tz else now.tz_localize(None)
        self.Timestamp = Timestamp

    def __getattr__(self, name):
        return getattr(pd, name)


def v1_outputs(source, now, scratch):
    """Isolate legacy imports and restore all module/path state even on failure.

    The frozen tree fixes latest-data inputs. Only module-local clocks are
    bound to now; analytic formulas and input selection remain unchanged.
    """
    prefixes = ('analytics', 'collectors')
    saved = {k: v for k, v in sys.modules.items() if k.split('.')[0] in prefixes}
    for key in saved:
        del sys.modules[key]
    try:
        with ExitStack() as stack:
            stack.enter_context(patch.object(sys, 'path', [str(Path(__file__).resolve().parents[3]), *sys.path]))
            common = importlib.import_module('collectors.common')
            common.DATA_DIR = source
            da = importlib.import_module('analytics.data_access')
            da.DATA_DIR = source
            names = ('crowding', 'flush', 'funding_basis', 'liquidations', 'options_metrics',
                     'regime', 'regime_returns', 'snapshot', 'vol', 'zscores')
            modules = {name: importlib.import_module('analytics.' + name) for name in names}
            modules['regime'].CACHE_PATH = scratch / 'regime.parquet'
            for name, module in list(sys.modules.items()):
                if name.startswith('analytics.') and hasattr(module, 'pd'):
                    stack.enter_context(patch.object(module, 'pd', FixedPandas(now)))
            compute = FunctionType(runner.compute_outputs.__code__, modules)
            with da.query_cache():
                return compute(now)
    finally:
        for key in list(sys.modules):
            if key.split('.')[0] in prefixes:
                del sys.modules[key]
        sys.modules.update(saved)


def frames(value, prefix=''):
    """Include nested facts, scalars and empty mappings, not only DataFrames."""
    if isinstance(value, dict) and value:
        for key, item in value.items():
            yield from frames(item, f'{prefix}.{key}' if prefix else key)
    elif isinstance(value, pd.DataFrame):
        yield prefix, value
    elif isinstance(value, pd.Series):
        yield prefix, value.to_frame()
    elif isinstance(value, list):
        yield prefix, pd.DataFrame(value)
    else:
        yield prefix, pd.DataFrame({'value': [value]})


def aligned(frame):
    frame = frame.copy()
    if not isinstance(frame.index, pd.RangeIndex):
        frame = frame.reset_index()
    keys = [c for c in ('symbol', 'currency', 'instrument', 'exchange', 'source', 'table',
                       'ts', 'day', 'index', 'expiry', 'bucket', 'horizon') if c in frame]
    if keys:
        frame = frame.sort_values(keys, kind='stable', na_position='last')
    return frame.reset_index(drop=True)


def compare(name, left, right, known):
    left, right = aligned(left), aligned(right)
    result = dict(output=name, rows_v1=len(left), rows_v2=len(right), mismatched_rows=0,
                  max_abs=0., max_rel=0., first=[], known=[], passed=True)
    bad_rows = set()
    unexpected = False

    def mismatch(row, column, a, b):
        nonlocal unexpected
        bad_rows.add(row)
        reason = known.get(f'{name}.{column}') if column not in ('<columns>', '<row>') else None
        if reason:
            if reason not in result['known']:
                result['known'].append(reason)
        else:
            unexpected = True
        if len(result['first']) < 5:
            result['first'].append(dict(row=row, column=str(column), v1=str(a), v2=str(b), reason=reason, key={str(c): str(left.at[row, c]) for c in left.columns if isinstance(row, int) and row < len(left) and c in ('symbol', 'currency', 'ts', 'day', 'index', 'source', 'table')}))

    if set(left.columns) != set(right.columns):
        mismatch('schema', '<columns>', list(left.columns), list(right.columns))
    for row in range(max(len(left), len(right))):
        if row >= min(len(left), len(right)):
            mismatch(row, '<row>', 'present' if row < len(left) else 'missing',
                     'present' if row < len(right) else 'missing')
            continue
        for column in left.columns.intersection(right.columns):
            a, b = left.at[row, column], right.at[row, column]
            if isinstance(a, dict) or isinstance(b, dict):
                equal = a == b
            elif pd.isna(a) or pd.isna(b):
                equal = bool(pd.isna(a) and pd.isna(b))
            elif (str(column).endswith(('count', 'rows')) or column in ('hours', 'n_components', 'coins', 'venue_count') or name.endswith(('.expected', '.healthy', '.missing', '.stale', '.unknown_time', '.duplicate_rows'))):
                equal = a == b
            elif isinstance(a, float | np.floating) or isinstance(b, float | np.floating):
                equal = math.isclose(a, b, rel_tol=1e-9, abs_tol=1e-12)
                if math.isfinite(a) and math.isfinite(b):
                    absolute = abs(a-b)
                    relative = absolute / max(abs(a), abs(b)) if a or b else 0.
                    result['max_abs'] = max(result['max_abs'], absolute)
                    result['max_rel'] = max(result['max_rel'], relative)
            else:
                equal = a == b
            if not equal:
                mismatch(row, column, a, b)
    result['mismatched_rows'] = len(bad_rows)
    result['passed'] = not unexpected
    return result


def parity(source, now, report=None, *, emit=print):
    source = frozen_source(source)
    now = analytics_now(now)
    # Kept for review: default report and imported database remain in this tmp root.
    paths = DataPaths(Path(tempfile.mkdtemp(prefix='cdash-parity-')))
    paths.ensure()
    report = Path(report).expanduser().resolve() if report else paths.status / f'parity-v1-{now.strftime("%Y%m%dT%H%M%SZ")}.md'
    if report.is_relative_to(source) or report.is_relative_to(DEFAULT_SOURCE.resolve()):
        raise ValueError('Report must be outside the frozen and live v1 trees')
    emit(f'Frozen source: {source}; as of {now.isoformat()}; scratch: {paths.root}')
    left = dict(frames(v1_outputs(source, now, paths.root)))
    if import_v1(paths, now, source, emit=emit):
        raise RuntimeError('Frozen v1 import failed')
    right = dict(frames(runner.run(paths, now, frozen_inputs=True)))
    known = yaml.safe_load(CONFIG.read_text()) or {}
    if not isinstance(known, dict) or any(not isinstance(reason, str) or not reason.strip() for reason in known.values()):
        raise ValueError('Each known difference must have a nonempty reason')
    results = [compare(name, left.get(name, pd.DataFrame()), right.get(name, pd.DataFrame()), known)
               for name in sorted(left.keys() | right.keys())]
    passed = all(r['passed'] for r in results)
    lines = [f'# v1 parity as of {now.isoformat()}', '', f'Source: {source}',
             f'v2 scratch: {paths.root}', '', 'PASS' if passed else 'FAIL', '',
             'Tolerance: relative 1e-9 or absolute 1e-12; NaN equals NaN. Latest-data inputs use the entire frozen copy on both sides; clocks use as-of.', '',
             '| Output | Rows v1 | Rows v2 | Mismatched rows | Max abs | Max rel | Result |',
             '|---|---:|---:|---:|---:|---:|---|']
    for r in results:
        lines.append(f"| {r['output']} | {r['rows_v1']} | {r['rows_v2']} | {r['mismatched_rows']} | {r['max_abs']:.12g} | {r['max_rel']:.12g} | {'known' if r['known'] and r['passed'] else 'pass' if r['passed'] else 'FAIL'} |")
    for r in results:
        if r['first']:
            lines += ['', f"## {r['output']}", *r['known'], '```json', json.dumps(r['first'], indent=2), '```']
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text('\n'.join(lines) + '\n')
    emit(f"{'PASS' if passed else 'FAIL'}: {report}")
    return 0 if passed else 1
