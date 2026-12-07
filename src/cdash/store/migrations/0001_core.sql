-- Native venue intervals and source identity are preserved; missing values stay NULL.
CREATE TABLE IF NOT EXISTS schema_migrations (
    version VARCHAR PRIMARY KEY, applied_at TIMESTAMPTZ
);
CREATE TABLE instruments (
    instrument_id VARCHAR PRIMARY KEY, venue VARCHAR, dex VARCHAR, base VARCHAR,
    size_multiplier DOUBLE, asset_class VARCHAR DEFAULT 'unclassified', underlying VARCHAR,
    quote VARCHAR, session_calendar VARCHAR, listed_at TIMESTAMPTZ, delisted_at TIMESTAMPTZ,
    first_seen_at TIMESTAMPTZ, updated_at TIMESTAMPTZ
);
CREATE TABLE universe_membership (
    as_of TIMESTAMPTZ, instrument_id VARCHAR, rank INTEGER, oi_usd DOUBLE,
    day_ntl_vlm DOUBLE, rule VARCHAR, PRIMARY KEY (as_of, instrument_id)
);
CREATE TABLE market_snapshots (
    instrument_id VARCHAR, ts TIMESTAMPTZ, mark_px DOUBLE, oracle_px DOUBLE,
    mid_px DOUBLE, prev_day_px DOUBLE, open_interest DOUBLE, oi_usd DOUBLE,
    funding_rate DOUBLE, funding_interval_h DOUBLE, premium DOUBLE, day_ntl_vlm DOUBLE,
    max_leverage DOUBLE, at_oi_cap BOOLEAN, source VARCHAR, run_id VARCHAR,
    PRIMARY KEY (instrument_id, ts)
);
CREATE TABLE funding (
    instrument_id VARCHAR, ts TIMESTAMPTZ, rate DOUBLE, interval_h DOUBLE,
    premium DOUBLE, kind VARCHAR, source VARCHAR, run_id VARCHAR,
    PRIMARY KEY (instrument_id, ts)
);
CREATE TABLE candles (
    instrument_id VARCHAR, interval VARCHAR, ts TIMESTAMPTZ, open DOUBLE,
    high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE, source VARCHAR, run_id VARCHAR,
    PRIMARY KEY (instrument_id, interval, ts)
);
CREATE TABLE liquidations (
    instrument_id VARCHAR, ts TIMESTAMPTZ, interval VARCHAR,
    long_usd DOUBLE, short_usd DOUBLE, source VARCHAR, run_id VARCHAR,
    PRIMARY KEY (instrument_id, ts, interval)
);
CREATE TABLE options_dvol (
    currency VARCHAR, ts TIMESTAMPTZ, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE,
    source VARCHAR, run_id VARCHAR, PRIMARY KEY (currency, ts)
);
CREATE TABLE options_chain (
    instrument VARCHAR, ts TIMESTAMPTZ, currency VARCHAR, expiry TIMESTAMPTZ,
    strike DOUBLE, option_type VARCHAR, mark_iv DOUBLE, open_interest DOUBLE,
    underlying_price DOUBLE, volume DOUBLE, delta DOUBLE, source VARCHAR, run_id VARCHAR,
    PRIMARY KEY (instrument, ts)
);
CREATE TABLE cash_reference (
    underlying VARCHAR, date DATE, close DOUBLE, source VARCHAR, run_id VARCHAR,
    PRIMARY KEY (underlying, date)
);
CREATE TABLE quality_events (
    run_id VARCHAR, source VARCHAR, ts TIMESTAMPTZ, severity VARCHAR, stage VARCHAR,
    message VARCHAR, response_bytes BIGINT, response_sha256 VARCHAR,
    PRIMARY KEY (run_id, source, ts)
);
CREATE TABLE runs (
    run_id VARCHAR PRIMARY KEY, job VARCHAR, started_at TIMESTAMPTZ,
    finished_at TIMESTAMPTZ, status VARCHAR, stages JSON, rows JSON
);
CREATE TABLE spool_ingested (batch_id VARCHAR PRIMARY KEY, ingested_at TIMESTAMPTZ, run_id VARCHAR);
CREATE TABLE leaderboard_daily (
    date DATE, address VARCHAR, account_value DOUBLE, windows JSON, source VARCHAR,
    PRIMARY KEY (date, address)
);
CREATE TABLE wallets (
    address VARCHAR PRIMARY KEY, class VARCHAR, first_seen_at TIMESTAMPTZ,
    last_seen_at TIMESTAMPTZ, discovery_source VARCHAR
);
CREATE TABLE wallet_activity (
    date DATE, address VARCHAR, instrument VARCHAR, notional_usd DOUBLE, trades BIGINT,
    PRIMARY KEY (date, address, instrument)
);
CREATE TABLE wallet_fills (
    address VARCHAR, tid VARCHAR, ts TIMESTAMPTZ, instrument VARCHAR, oid VARCHAR,
    side VARCHAR, price DOUBLE, size DOUBLE, fee DOUBLE, closed_pnl DOUBLE,
    PRIMARY KEY (address, tid)
);
CREATE TABLE wallet_funding (
    address VARCHAR, ts TIMESTAMPTZ, instrument VARCHAR, amount DOUBLE,
    PRIMARY KEY (address, ts, instrument)
);
CREATE TABLE wallet_trips (
    address VARCHAR, instrument VARCHAR, open_ts TIMESTAMPTZ, close_ts TIMESTAMPTZ,
    realized_pnl DOUBLE, fees DOUBLE, PRIMARY KEY (address, instrument, open_ts)
);
CREATE TABLE wallet_daily (
    address VARCHAR, date DATE, segment VARCHAR, realized_pnl DOUBLE, funding_pnl DOUBLE,
    unrealized_pnl DOUBLE, account_value DOUBLE, PRIMARY KEY (address, date, segment)
);
CREATE TABLE wallet_scores (
    date DATE, address VARCHAR, segment VARCHAR, quality_rank INTEGER, tradytics_rank INTEGER,
    covered_from TIMESTAMPTZ, covered_to TIMESTAMPTZ, followed BOOLEAN, control_cohort BOOLEAN,
    metrics JSON, PRIMARY KEY (date, address, segment)
);
CREATE TABLE wallet_positions (
    ts TIMESTAMPTZ, address VARCHAR, instrument VARCHAR, size DOUBLE, entry DOUBLE,
    notional_usd DOUBLE, unrealized_pnl DOUBLE, leverage DOUBLE, liquidation_price DOUBLE,
    PRIMARY KEY (ts, address, instrument)
);
CREATE TABLE prints (
    address VARCHAR, print_id VARCHAR, instrument VARCHAR, first_seen_at TIMESTAMPTZ,
    last_fill_ts TIMESTAMPTZ, size DOUBLE, notional_usd DOUBLE, side VARCHAR, label VARCHAR,
    PRIMARY KEY (address, print_id)
);
CREATE TABLE tradytics_flow (
    date DATE, instrument VARCHAR, bought_usd DOUBLE, sold_usd DOUBLE, wallet_count BIGINT,
    source VARCHAR, PRIMARY KEY (date, instrument)
);
