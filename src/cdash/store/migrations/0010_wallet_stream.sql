-- Rebuild atomically: DuckDB cannot commit ALTER/UPDATE/ALTER on populated tables.
CREATE TABLE wallet_activity_new (
    date DATE, address VARCHAR, instrument_id VARCHAR, notional_usd DOUBLE, trades BIGINT,
    writer VARCHAR DEFAULT 'cdash', buy_notional_usd DOUBLE, sell_notional_usd DOUBLE,
    first_ts TIMESTAMPTZ, last_ts TIMESTAMPTZ,
    PRIMARY KEY (date, address, instrument_id)
);
INSERT INTO wallet_activity_new (date, address, instrument_id, notional_usd, trades, writer)
SELECT date, address,
    CASE WHEN starts_with(instrument, 'hl:') THEN instrument ELSE 'hl:' || instrument END,
    notional_usd, trades, writer
FROM wallet_activity;
DROP TABLE wallet_activity;
ALTER TABLE wallet_activity_new RENAME TO wallet_activity;
-- This is the newly ingested address set for the most recently committed tick.
CREATE TABLE wallet_seen (address VARCHAR PRIMARY KEY, last_trade_ts TIMESTAMPTZ);
