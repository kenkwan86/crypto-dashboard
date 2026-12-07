-- The undated current universe is distinct from point-in-time membership history.
CREATE TABLE v1_current_universe (
    base VARCHAR PRIMARY KEY, rank BIGINT, binance_symbol VARCHAR,
    bybit_symbol VARCHAR, hyperliquid_symbol VARCHAR, imported_at TIMESTAMPTZ
);
