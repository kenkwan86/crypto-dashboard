ALTER TABLE wallets ADD COLUMN role VARCHAR;
ALTER TABLE wallets ADD COLUMN role_checked_at TIMESTAMPTZ;
ALTER TABLE wallets ADD COLUMN role_master VARCHAR;
ALTER TABLE wallet_fills ADD COLUMN raw JSON;
ALTER TABLE wallet_funding ADD COLUMN raw JSON;
ALTER TABLE wallet_trips ADD COLUMN partial BOOLEAN;
ALTER TABLE wallet_trips ADD COLUMN coverage_gap BOOLEAN;
ALTER TABLE wallet_trips ADD COLUMN side VARCHAR;
ALTER TABLE wallet_trips ADD COLUMN max_size DOUBLE;
ALTER TABLE wallet_trips ADD COLUMN entry_vwap DOUBLE;
ALTER TABLE wallet_trips ADD COLUMN exit_vwap DOUBLE;
ALTER TABLE wallet_trips ADD COLUMN holding_hours DOUBLE;
ALTER TABLE wallet_trips ADD COLUMN funding DOUBLE;
ALTER TABLE wallet_daily ADD COLUMN pnl DOUBLE;
ALTER TABLE wallet_daily ADD COLUMN active BOOLEAN;
ALTER TABLE wallet_daily ADD COLUMN start_unrealized_missing BOOLEAN;
ALTER TABLE wallet_daily ADD COLUMN daily_marks_complete BOOLEAN;
ALTER TABLE wallet_scores ADD COLUMN as_of TIMESTAMPTZ;
ALTER TABLE wallet_scores ADD COLUMN class VARCHAR;
ALTER TABLE wallet_scores ADD COLUMN underwater BOOLEAN;
ALTER TABLE wallet_scores ADD COLUMN ceiling_hit BOOLEAN;
ALTER TABLE wallet_scores ADD COLUMN control BOOLEAN;
ALTER TABLE wallet_scores ADD COLUMN venue_count INTEGER;
CREATE TABLE wallet_score_progress (
    as_of TIMESTAMPTZ, address VARCHAR, PRIMARY KEY (as_of, address)
);
CREATE TABLE wallet_control_cohort (
    month DATE, segment VARCHAR, address VARCHAR, selected_at TIMESTAMPTZ,
    PRIMARY KEY (month, segment, address)
);
CREATE TABLE wallet_control_months (
    month DATE PRIMARY KEY, selected_at TIMESTAMPTZ
);
CREATE TABLE wallet_rank_persistence (
    date DATE, segment VARCHAR, week_share DOUBLE, month_share DOUBLE, note VARCHAR,
    PRIMARY KEY (date, segment)
);
-- Account snapshots include empty venues: no positions is an observation, not missing data.
CREATE TABLE wallet_accounts (
    ts TIMESTAMPTZ, address VARCHAR, dex VARCHAR, account_value DOUBLE,
    unrealized_pnl DOUBLE, gross_exposure DOUBLE, PRIMARY KEY (ts, address, dex)
);
-- Recorded fills contain distinct trips starting in the same millisecond.
-- Retain the opening trade id instead of overwriting one of those trips.
ALTER TABLE wallet_trips RENAME TO wallet_trips_legacy;
CREATE TABLE wallet_trips (
    address VARCHAR, instrument VARCHAR, open_ts TIMESTAMPTZ, close_ts TIMESTAMPTZ,
    realized_pnl DOUBLE, fees DOUBLE, partial BOOLEAN, coverage_gap BOOLEAN,
    side VARCHAR, max_size DOUBLE, entry_vwap DOUBLE, exit_vwap DOUBLE,
    holding_hours DOUBLE, funding DOUBLE, open_tid VARCHAR DEFAULT '',
    PRIMARY KEY (address, instrument, open_ts, open_tid)
);
INSERT INTO wallet_trips SELECT *, '' FROM wallet_trips_legacy;
DROP TABLE wallet_trips_legacy;
