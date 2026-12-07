"""Read-only v1 reconciliation and short, restartable import transactions."""

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import duckdb
import pandas as pd

from cdash.config import load_instruments
from cdash.ops.locks import FileLock, LockBusy, run_lock
from cdash.pipeline.jobs import KEYS
from cdash.store import market
from cdash.universe import instrument

DEFAULT_SOURCE = Path('/home/kk/code/crypto-dashboard/data')
# Ported from collectors.common and analytics.data_access; no operational v1 imports.
V1_KEYS = {
    'ohlcv': ['symbol', 'ts', 'exchange'],
    'funding': ['symbol', 'ts', 'exchange'],
    'open_interest': ['symbol', 'ts', 'exchange'],
    'liquidations': ['symbol', 'ts', 'interval'],
    'options_dvol': ['currency', 'ts'],
    'options_chain': ['instrument', 'ts'],
}
V1_FIELDS = {
    'ohlcv': 'open high low close volume',
    'funding': 'rate interval_h',
    'open_interest': 'oi_usd',
    'liquidations': 'long_usd short_usd',
    'options_dvol': 'open high low close',
    'options_chain': 'strike mark_iv open_interest underlying_price volume',
}
TARGETS = {'ohlcv': 'candles', 'open_interest': 'market_snapshots',
           'hl_snapshots': 'market_snapshots', 'hl_leaderboard': 'leaderboard_daily',
           'universe_history': 'universe_membership', 'universe-history': 'universe_membership',
           'activity': 'wallet_activity', 'universe': 'instruments'}
IMPORT_KEYS = KEYS | {'wallet_activity': ['date', 'address', 'instrument_id']}


def files(directory):
    return sorted(p for p in directory.glob('*.parquet') if not p.name.startswith('_'))


def literal(value):
    return "'" + str(value).replace("'", "''") + "'"


def raw_sql(paths):
    return ('read_parquet([' + ','.join(literal(p) for p in paths)
            + '], union_by_name=true, filename=true, file_row_number=true)')


def reconcile(conn, paths, keys, *, funding=False, year=None, table=None):
    raw = raw_sql(paths)
    names = {r[0] for r in conn.execute(f'DESCRIBE SELECT * FROM {raw}').fetchall()}
    extra = [f'NULL::DOUBLE AS {name}' for name in V1_FIELDS.get(table, '').split()
             if name not in names]
    if table == 'options_chain':
        extra.extend(f'NULL::VARCHAR AS {name}' for name in ('currency', 'expiry', 'option_type')
                     if name not in names)
    if 'ingested_at' not in names:
        extra.append('NULL::TIMESTAMPTZ AS ingested_at')
    if funding and 'kind' not in names:
        extra.append('NULL::VARCHAR AS kind')
    projected = f"SELECT *{', ' + ', '.join(extra) if extra else ''} FROM {raw}"
    if year is not None:
        projected += f' WHERE year(ts) = {int(year)}'
    source_rows = conn.execute(f'SELECT count(*) FROM ({projected})').fetchone()[0]
    order = "CASE kind WHEN 'settled' THEN 2 WHEN 'live' THEN 0 ELSE 1 END DESC, " if funding else ''
    frame = conn.execute(f"""SELECT * FROM ({projected})
        QUALIFY row_number() OVER (PARTITION BY {', '.join(map(market.identifier, keys))}
        ORDER BY {order}TRY_CAST(ingested_at AS TIMESTAMPTZ) DESC NULLS LAST,
        filename DESC, file_row_number DESC) = 1""").fetchdf()
    if table == 'options_chain':
        # The unchanged v1 ATM formula resolves equal distances by input order.
        # Preserve reconciliation order before keyed writes/joins reorder rows.
        frame['v1_row_order'] = range(len(frame))
    return source_rows, frame


def provenance(frame, source):
    frame = frame.copy()
    fallback = frame.filename.map(lambda p: Path(p).stem.split('-', 1)[1]
                                 if len(Path(p).stem) > 4 and Path(p).stem[4] == '-'
                                 and Path(p).parent.name in V1_KEYS else None)
    frame['writer'] = frame['writer'].fillna(fallback) if 'writer' in frame else fallback
    # NULL is intentional for untagged legacy files; it is not evidence of a writer.
    if 'ingested_at' not in frame:
        frame['ingested_at'] = None
    frame['import_source'] = frame.filename.map(lambda p: 'v1:' + Path(p).relative_to(source).as_posix())
    return frame.drop(columns=['filename', 'file_row_number'], errors='ignore')


class Mapper:
    def __init__(self, source, now):
        self.source, self.now, self.config = source, now, load_instruments()
        path = source / 'universe.parquet'
        self.universe = pd.read_parquet(path).set_index('base').to_dict('index') if path.exists() else {}

    def identity(self, symbol, exchange):
        venue = {'hyperliquid': 'hl', 'coinalyze_agg': 'coinalyze'}.get(exchange, exchange)
        if venue not in {'hl', 'binance', 'bybit', 'coinalyze'}:
            raise ValueError('Unsupported v1 exchange')
        mapped = self.universe.get(symbol, {}).get(exchange + '_symbol')
        mapped = mapped if pd.notna(mapped) else None
        if venue == 'hl':
            coin = mapped.split('/')[0] if mapped else symbol
        elif venue in {'binance', 'bybit'}:
            coin = mapped.split(':')[0].replace('/', '') if mapped else symbol + 'USDT'
        else:
            coin = symbol
        return self.describe(venue, coin, symbol, mapped)

    def describe(self, venue, coin, legacy=None, exchange_symbol=None):
        row = instrument(venue, legacy or coin, None, venue_id=coin,
                         exchange_symbol=exchange_symbol, config=self.config)
        # Import time is not a listing/observation time.
        row.pop('first_seen_at')
        row.pop('updated_at')
        if venue == 'hl':
            dex = coin.split(':')[0] if ':' in coin else 'main'
            classification = self.config.classify(row['instrument_id'], dex)
            row.update(dex=dex, asset_class=classification.asset_class,
                       underlying=classification.underlying,
                       session_calendar=classification.session_calendar)
        return row

    def convert(self, table, frame):
        frame = provenance(frame, self.source)
        instruments = []
        if table == 'universe':
            instruments = [self.identity(row.base, exchange) for row in frame.itertuples()
                           for exchange in ('binance', 'bybit', 'hyperliquid')
                           if pd.notna(getattr(row, exchange + '_symbol', None))]
            return pd.DataFrame(instruments), pd.DataFrame()
        if table in {'ohlcv', 'funding', 'open_interest', 'liquidations'}:
            identities = {}
            for row in frame.itertuples():
                exchange = 'coinalyze_agg' if table == 'liquidations' else row.exchange
                identities[(row.symbol, exchange)] = self.identity(row.symbol, exchange)
            instruments = list(identities.values())
            frame['instrument_id'] = [identities[(r.symbol, 'coinalyze_agg' if table == 'liquidations'
                                                  else r.exchange)]['instrument_id']
                                      for r in frame.itertuples()]
            frame['source'] = ('coinalyze_agg' if table == 'liquidations' else frame.exchange)
            frame = frame.drop(columns=['symbol', 'exchange'], errors='ignore')
            if table == 'ohlcv':
                frame['interval'] = '1h'
        elif table == 'hl_snapshots':
            instruments = [self.describe('hl', coin) for coin in frame.instrument.unique()]
            frame['instrument_id'] = 'hl:' + frame.instrument
            frame = frame.rename(columns={'funding_1h': 'funding_rate'})
            frame['funding_interval_h'] = 1
            frame['source'] = 'v1:hl_snapshots'
            frame = frame.drop(columns=['instrument', 'venue', 'delisted'], errors='ignore')
        elif table == 'hl_leaderboard':
            frame['date'] = frame.import_source.map(lambda p: pd.Timestamp(Path(p).stem).date())
            windows = [c for c in frame if c.endswith(('_pnl', '_roi', '_vlm'))]
            def performance(row):
                result = {}
                for col in windows:
                    window, field = col.rsplit('_', 1)
                    result.setdefault(window, {})[field] = None if pd.isna(row[col]) else row[col]
                return json.dumps(result)
            frame['windows'] = frame.apply(performance, axis=1)
            frame = frame.drop(columns=windows)
            frame['source'] = 'v1:hl_leaderboard'
        elif table in {'universe_history', 'universe-history'}:
            rows = []
            for row in frame.to_dict('records'):
                # Backup filename is when the old membership was observed, not its start date.
                as_of = row.get('effective_at')
                if pd.isna(as_of):
                    as_of = pd.Timestamp(Path(row['import_source']).stem, tz='UTC')
                for exchange in ('binance', 'bybit', 'hyperliquid'):
                    symbol = row.get(exchange + '_symbol')
                    if pd.isna(symbol) or not symbol:
                        continue
                    coin = symbol.split('/')[0] if exchange == 'hyperliquid' else symbol.split(':')[0].replace('/', '')
                    desc = self.describe('hl' if exchange == 'hyperliquid' else exchange, coin, row['base'], symbol)
                    instruments.append(desc)
                    rows.append(dict(as_of=as_of, instrument_id=desc['instrument_id'], rank=row.get('rank'),
                                     volume_usd=row.get('quote_volume'), rule='v1 top50 binance volume',
                                     **{c: row[c] for c in ('writer', 'ingested_at', 'import_source')}))
            frame = pd.DataFrame(rows)
        elif table == 'activity':
            frame['date'] = pd.to_datetime(frame.ts, utc=True).dt.date
            frame['instrument_id'] = 'hl:' + frame.instrument.str.removeprefix('hl:')
            frame = frame.groupby(['date', 'address', 'instrument_id'], as_index=False).agg(
                notional_usd=('notional_usd', 'sum'), trades=('trades', 'sum'))
            frame['writer'] = 'v1-activity'
        elif table in {'options_dvol', 'options_chain'}:
            frame['source'] = 'deribit'
            if table == 'options_chain':
                frame['legacy_expiry'] = frame.expiry
                frame['expiry'] = pd.to_datetime(frame.expiry, format='%d%b%y', utc=True, errors='coerce')
                if 'snapshot_day' not in frame:
                    frame['snapshot_day'] = pd.to_datetime(frame.ts, utc=True).dt.floor('D')
        return frame, pd.DataFrame(instruments).drop_duplicates('instrument_id') if instruments else pd.DataFrame()


def batches(source):
    """Yield one reconciliation unit at a time, entirely outside the writer lock."""
    with duckdb.connect() as conn:
        conn.execute("SET timezone='UTC'")
        if (source / 'universe.parquet').exists():
            yield 'universe', 'current', lambda: reconcile(conn, [source / 'universe.parquet'], ['base'])
        for table, keys in V1_KEYS.items():
            paths = files(source / table)
            if paths:
                years = conn.execute(f'SELECT DISTINCT year(ts) FROM {raw_sql(paths)} ORDER BY 1').fetchall()
                for (year,) in years:
                    yield table, str(year), lambda paths=paths, keys=keys, table=table, year=year: reconcile(
                        conn, paths, keys, funding=table == 'funding', year=year, table=table)
        for table, keys in [('hl_snapshots', ['instrument', 'ts', 'venue']),
                            ('hl_leaderboard', ['address']),
                            ('universe_history', ['base']), ('universe-history', ['base'])]:
            for path in files(source / table):
                yield table, path.name, lambda path=path, keys=keys: reconcile(conn, [path], keys)
        for directory in sorted((source / 'wallets' / 'activity').glob('*')):
            if directory.is_dir() and not directory.name.startswith('_'):
                for path in files(directory):
                    def read(path=path):
                        frame = conn.execute(f'SELECT * FROM {raw_sql([path])}').fetchdf()
                        return len(frame), frame
                    yield 'activity', directory.name + '/' + path.name, read


def merge_updates(table, frame, keys, additive):
    """Legacy series own OI/funding; phase 0 fills the remaining snapshot fields.

    Remember contributing families even when phase 0 arrived first, so a retry
    cannot replace legacy OI with phase-0 OI. Keep the first import provenance.
    """
    merging = table in {'market_snapshots', 'funding'} and 'import_source' in frame
    updates = []
    if merging:
        old_family = f"split_part({table}.import_source, '/', 1)"
        new_family = "split_part(excluded.import_source, '/', 1)"
        sources = f"coalesce({table}.merged_sources, []::VARCHAR[])"
        families = f"list_transform({sources}, p -> split_part(p, '/', 1))"
        same = f'({old_family} = {new_family} OR list_contains({families}, {new_family}))'
        cross = f'({old_family} IS NOT NULL AND {new_family} IS NOT NULL AND {old_family} <> {new_family})'
        legacy = 'v1:open_interest' if table == 'market_snapshots' else 'v1:funding'
        has_legacy = f"({old_family} = '{legacy}' OR list_contains({families}, '{legacy}'))"
        owned = {'oi_usd', 'source'} if table == 'market_snapshots' else {'rate', 'interval_h', 'kind', 'source'}
    for column in frame:
        if column in keys:
            continue
        name = market.identifier(column)
        old, new = f'{table}.{name}', f'excluded.{name}'
        value = f'{old} + {new}' if additive and column in {'notional_usd', 'trades'} else new
        if table == 'options_chain' and column == 'v1_row_order':
            value = f'coalesce({old}, {new})'
        if merging:
            if column in {'import_source', 'writer', 'ingested_at'}:
                value = f'CASE WHEN {cross} THEN coalesce({old}, {new}) ELSE {new} END'
            else:
                value = f'CASE WHEN {same} THEN {new} ELSE coalesce({old}, {new}) END'
                if column in owned:
                    value = (f"CASE WHEN {new_family} = '{legacy}' THEN "
                             f'CASE WHEN {same} THEN {new} ELSE coalesce({new}, {old}) END '
                             f'WHEN {has_legacy} THEN coalesce({old}, {new}) ELSE {value} END')
        updates.append(f'{name} = {value}')
    if merging:
        updates.append(f'merged_sources = CASE WHEN {cross} THEN '
                       f'list_sort(list_distinct(list_append({sources}, excluded.import_source))) '
                       f'ELSE {table}.merged_sources END')
    return ', '.join(updates)


def apply(conn, table, frame, *, dry_run=False, additive=False, preview_keys=None):
    """Native rows win, including rows written between reconciliation and admission."""
    if frame.empty:
        return dict(inserted=0, updated=0, skipped_native=0)
    keys = IMPORT_KEYS[table]
    if frame[keys].isna().any().any() or frame.duplicated(keys).any():
        raise ValueError('Import keys must be non-null and unique')
    columns = {r[0] for r in conn.execute(f'DESCRIBE {table}').fetchall()}
    frame = frame[[c for c in frame if c in columns]]
    conn.register('incoming', frame)
    try:
        join = ' AND '.join(f't.{market.identifier(k)} = s.{market.identifier(k)}' for k in keys)
        native = "t.writer = 'cdash'" if 'writer' in columns else 'TRUE'
        existing, skipped = conn.execute(f"""SELECT count(*), count(*) FILTER (WHERE {native})
            FROM {table} t JOIN incoming s ON {join}""").fetchone()
        if dry_run and preview_keys is not None:
            missing = conn.execute(f"SELECT s.* FROM incoming s ANTI JOIN {table} t ON {join}").fetchdf()
            new_keys = set(missing[keys].itertuples(index=False, name=None))
            existing += len(new_keys & preview_keys)
            preview_keys.update(new_keys)
        if not dry_run:
            cols = ', '.join(map(market.identifier, frame.columns))
            updates = merge_updates(table, frame, keys, additive)
            action = f"DO UPDATE SET {updates} WHERE {table}.writer IS DISTINCT FROM 'cdash'" if 'writer' in columns else 'DO NOTHING'
            conn.execute(f'INSERT INTO {table} ({cols}) SELECT {cols} FROM incoming '
                         f"ON CONFLICT ({', '.join(map(market.identifier, keys))}) {action}")
        return dict(inserted=len(frame) - existing, updated=existing - skipped, skipped_native=skipped)
    finally:
        conn.unregister('incoming')


@contextmanager
def destination(paths, dry_run):
    if dry_run:
        if paths.db_path.exists():
            with FileLock(paths.db_lock, shared=True, read_only=True):
                with duckdb.connect(str(paths.db_path), read_only=True) as conn:
                    yield conn
        else:
            with duckdb.connect() as conn:
                market.run_migrations(conn)
                yield conn
    else:
        with market.write_session(paths, 'import-v1') as conn:
            yield conn


def import_v1(paths, now, source=DEFAULT_SOURCE, *, dry_run=False, emit=print):
    source = Path(source).resolve()
    if not source.is_dir():
        raise ValueError('v1 source directory does not exist')
    if paths.root == source or paths.root.is_relative_to(source) or source.is_relative_to(paths.root):
        raise ValueError('Source and destination must be separate trees')
    now = pd.Timestamp(now)
    run_id, counts, errors = uuid4().hex, {}, []
    preview_keys = {}
    emit(f"Source: {source}; as of {now.isoformat()}; dry-run={dry_run}")
    # A dry run does not create directories, a run record, or migrations on disk.
    @contextmanager
    def admission():
        if dry_run:
            yield
        else:
            paths.ensure()
            with run_lock(paths, 'import-v1'):
                with market.write_session(paths, 'import-v1') as conn:
                    market.run_migrations(conn)
                    conn.execute('INSERT INTO runs VALUES (?, ?, ?, NULL, ?, ?, ?)',
                                 [run_id, 'import-v1', now, 'running', '{}', '{}'])
                yield
    try:
        with admission():
            try:
                mapper = Mapper(source, now)
                for table, label, read in batches(source):
                    target = TARGETS.get(table, table)
                    try:
                        source_rows, raw = read()
                        frame, instruments = mapper.convert(table, raw)
                        batch_id = 'v1-activity:' + label if table == 'activity' else None
                        with destination(paths, dry_run) as conn:
                            if not dry_run:
                                conn.execute('BEGIN')
                            try:
                                seen = batch_id and conn.execute('SELECT 1 FROM spool_ingested WHERE batch_id=?', [batch_id]).fetchone()
                                result = dict(inserted=0, updated=0, skipped_native=0)
                                if not seen:
                                    if table == 'universe' and not dry_run:
                                        current = raw.reindex(columns=['base', 'rank', 'binance_symbol', 'bybit_symbol', 'hyperliquid_symbol']).copy()
                                        current['imported_at'] = now
                                        conn.register('current_universe_import', current)
                                        conn.execute('DELETE FROM v1_current_universe')
                                        conn.execute('INSERT INTO v1_current_universe SELECT * FROM current_universe_import')
                                        conn.unregister('current_universe_import')
                                    if not instruments.empty:
                                        apply(conn, 'instruments', instruments, dry_run=dry_run)
                                    result = apply(conn, target, frame, dry_run=dry_run, additive=bool(batch_id),
                                                   preview_keys=preview_keys.setdefault(target, set()) if dry_run else None)
                                    if batch_id and not dry_run:
                                        conn.execute('INSERT INTO spool_ingested VALUES (?, ?, ?)', [batch_id, datetime.now(UTC), run_id])
                                if not dry_run:
                                    conn.execute('COMMIT')
                            except BaseException:
                                if not dry_run:
                                    conn.execute('ROLLBACK')
                                raise
                        result.update(source_rows=source_rows, after_v1_dedupe=len(frame), skipped_batch=int(bool(seen)))
                        total = counts.setdefault(table, dict.fromkeys(result, 0))
                        for key, value in result.items():
                            total[key] += value
                    except Exception as error:
                        errors.append((f'{table}/{label}', type(error).__name__))
                        emit(f'{table}/{label}: failed ({type(error).__name__}); source not imported')
            except Exception as error:
                errors.append(('source', type(error).__name__))
                emit(f'Source import failed ({type(error).__name__})')
            if not dry_run:
                with market.write_session(paths, 'import-v1') as conn:
                    conn.execute('BEGIN')
                    for name, error in errors:
                        conn.execute('INSERT INTO quality_events VALUES (?, ?, ?, ?, ?, ?, NULL, NULL)',
                                     [run_id, 'v1:' + name, now, 'error', 'import', f'Import failed ({error})'])
                    conn.execute('UPDATE runs SET finished_at=?, status=?, stages=?, rows=? WHERE run_id=?',
                                 [datetime.now(UTC), 'failed' if errors else 'ok',
                                  json.dumps(dict(errors=errors)), json.dumps(counts), run_id])
                    conn.execute('COMMIT')
    except LockBusy:
        emit('Import lock busy')
        return 75
    for table, result in counts.items():
        emit(f'{table}: ' + ', '.join(f'{k.replace("_", "-")}={v}' for k, v in result.items()))
    return 1 if errors else 0
