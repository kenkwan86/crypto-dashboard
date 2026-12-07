"""Read-only v1-compatible DuckDB access; no credentials or parquet reads."""
from contextlib import contextmanager
from contextvars import ContextVar

import pandas as pd

from cdash.analytics.constants import TABLE_KEYS
from cdash.paths import data_paths
from cdash.store import market

SCHEMAS = {
    "ohlcv": "symbol VARCHAR, ts TIMESTAMPTZ, exchange VARCHAR, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE",
    "funding": "symbol VARCHAR, ts TIMESTAMPTZ, exchange VARCHAR, rate DOUBLE, interval_h DOUBLE, kind VARCHAR",
    "open_interest": "symbol VARCHAR, ts TIMESTAMPTZ, exchange VARCHAR, oi_usd DOUBLE",
    "liquidations": "symbol VARCHAR, ts TIMESTAMPTZ, interval VARCHAR, long_usd DOUBLE, short_usd DOUBLE",
    "options_dvol": "currency VARCHAR, ts TIMESTAMPTZ, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE",
    "options_chain": "instrument VARCHAR, ts TIMESTAMPTZ, currency VARCHAR, expiry VARCHAR, strike DOUBLE, option_type VARCHAR, mark_iv DOUBLE, open_interest DOUBLE, underlying_price DOUBLE, volume DOUBLE",
}

_QUERY_CACHE = ContextVar('analytics_query_cache', default=None)
_CONNECTION = ContextVar('analytics_connection', default=None)
_NOW = ContextVar('analytics_now', default=None)
_CUTOFF = ContextVar('analytics_cutoff', default=None)


def analytics_now(now=None):
    value = now if now is not None else _NOW.get()
    stamp = pd.Timestamp.now(tz='UTC') if value is None else pd.Timestamp(value)
    return stamp.tz_localize('UTC') if stamp.tzinfo is None else stamp.tz_convert('UTC')


@contextmanager
def connection_session(connection, *, now):
    """Bind an existing locked connection without opening or changing its transaction."""
    tokens = [(_CONNECTION, _CONNECTION.set(connection)),
              (_NOW, _NOW.set(analytics_now(now))),
              (_CUTOFF, _CUTOFF.set(analytics_now(now)))]
    try:
        with query_cache():
            yield connection
    finally:
        for variable, token in reversed(tokens):
            variable.reset(token)


@contextmanager
def read_session(paths=None, *, now=None, frozen_inputs=False):
    """Bind a read-only transaction and optional as-of cutoff for an entire run.

    Nested callers reuse the transaction. Legacy ingestion times are unknown:
    the cutoff filters observation times, not reconstructed availability times.
    Frozen parity uses all frozen observations to match v1 latest-data functions,
    while keeping the explicit now for date labels and freshness.
    """
    if _CONNECTION.get() is not None:
        if now is not None and analytics_now(now) != _NOW.get():
            raise ValueError('Cannot change as-of inside an analytics session')
        yield _CONNECTION.get()
        return
    with market.connect(paths or data_paths(), write=False) as connection:
        available = {row[0] for row in connection.execute('SHOW TABLES').fetchall()}
        if not {'v1_funding', 'v1_current_universe'} <= available:
            raise RuntimeError('Analytics schema is behind; run cdash validate to apply pending migrations')
        connection.execute("SET timezone = 'UTC'")
        connection.execute('BEGIN TRANSACTION')
        token = _CONNECTION.set(connection)
        clock = _NOW.set(analytics_now(now) if now is not None else None)
        cutoff = _CUTOFF.set(None if frozen_inputs else _NOW.get())
        try:
            with query_cache():
                yield connection
        finally:
            _CUTOFF.reset(cutoff)
            _NOW.reset(clock)
            _CONNECTION.reset(token)
            connection.execute('ROLLBACK')


@contextmanager
def query_cache():
    """Reuse reads within one snapshot only; never across data updates."""
    marker = _QUERY_CACHE.set({})
    try:
        yield
    finally:
        _QUERY_CACHE.reset(marker)


def query(sql: str) -> pd.DataFrame:
    cache = _QUERY_CACHE.get()
    if cache is not None and sql in cache:
        return cache[sql].copy()
    connection = _CONNECTION.get()
    if connection is None:
        with read_session():
            result = query(sql)
    else:
        result = connection.execute(sql).df()
    if cache is not None:
        cache[sql] = result
    return result.copy() if cache is not None else result


def table_exists(table: str) -> bool:
    if table not in SCHEMAS:
        raise ValueError(f'Unknown table: {table}')
    return bool(query(f'SELECT EXISTS(SELECT 1 FROM v1_{table}) AS present').iloc[0, 0])


def deduped_sql(table: str) -> str:
    if table not in SCHEMAS:
        raise ValueError(f'Unknown table: {table}')
    keys = ', '.join(TABLE_KEYS[table])
    # v2 stores one row per key. Reconciliation happened at write/import time,
    # so _duplicate_count is zero, not a count of the original writer files.
    cutoff = _CUTOFF.get()
    where = f"WHERE v.ts <= TIMESTAMPTZ '{cutoff.isoformat()}'" if cutoff is not None else ''
    order = ''
    ordering_join = ''
    if table == 'options_chain':
        ordering_join = 'LEFT JOIN options_chain original USING (instrument, ts)'
        order = 'ORDER BY year(v.ts), original.v1_row_order NULLS LAST, v.instrument, v.ts'
    return f"""SELECT v.*, coalesce(p.import_source, 'cdash') AS _source_file,
        v.ingested_at IS NULL AS _legacy, 0 AS _duplicate_count
        FROM v1_{table} v LEFT JOIN _v1_{table}_provenance p USING ({keys}) {ordering_join} {where} {order}"""


def load_table(table: str) -> pd.DataFrame:
    return query(f"SELECT * FROM ({deduped_sql(table)}) ORDER BY ts")


def load_funding() -> pd.DataFrame:
    return query(f"""SELECT symbol, ts, avg(rate * 8.0 / interval_h) AS rate,
        count(DISTINCT exchange) AS venue_count FROM ({deduped_sql('funding')})
        WHERE interval_h > 0 AND isfinite(rate)
        GROUP BY symbol, ts ORDER BY symbol, ts""")


BINANCE_SETTLEMENT_HOURS = (0, 8, 16)


def binance_funding_filter() -> str:
    """Binance rows at UTC hours every funding schedule (1h/2h/4h/8h) settles at.

    The hour set does not depend on stored `interval_h` labels, which sweeps
    and gap fills assign from the current interval, not the historical one.
    """
    hours = ", ".join(str(hour) for hour in BINANCE_SETTLEMENT_HOURS)
    return (f"exchange = 'binance' AND interval_h > 0 AND isfinite(rate) "
            f"AND extract(hour FROM ts) IN ({hours})")


def load_daily_funding() -> pd.DataFrame:
    """Per (symbol, UTC day): mean per-8h Binance rate over the 00/08/16 samples."""
    return query(f"""SELECT symbol, date_trunc('day', ts) AS ts,
        avg(rate * 8.0 / interval_h) AS rate, max(ts) AS observed_at
        FROM ({deduped_sql('funding')}) WHERE {binance_funding_filter()}
        GROUP BY symbol, date_trunc('day', ts) ORDER BY symbol, ts""")


def load_open_interest(exchange: str) -> pd.DataFrame:
    if exchange not in {"binance", "bybit", "hyperliquid", "coinalyze_agg"}:
        raise ValueError("Unknown OI source")
    return query(f"""SELECT symbol, ts, oi_usd FROM ({deduped_sql('open_interest')})
        WHERE exchange = '{exchange}' AND oi_usd > 0 ORDER BY symbol, ts""")


def load_open_interest_binance() -> pd.DataFrame:
    return load_open_interest("binance")


def load_open_interest_coinalyze() -> pd.DataFrame:
    return load_open_interest("coinalyze_agg")


def load_daily_closes() -> pd.DataFrame:
    return query(f"""SELECT symbol, date_trunc('day', ts) AS ts,
        last(close ORDER BY ts) AS close, sum(volume * close) AS dollar_volume,
        count(DISTINCT ts) AS hours, max(ts) AS observed_at
        FROM ({deduped_sql('ohlcv')}) WHERE exchange = 'binance' AND close > 0
        GROUP BY symbol, date_trunc('day', ts) ORDER BY symbol, ts""")


def load_liquidations() -> pd.DataFrame:
    return load_table("liquidations")


def load_dvol() -> pd.DataFrame:
    return query(f"SELECT currency, ts, close FROM ({deduped_sql('options_dvol')}) ORDER BY currency, ts")
