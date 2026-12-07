CREATE TABLE wallet_follow_progress (
    address VARCHAR PRIMARY KEY, positions_at TIMESTAMPTZ,
    all_venues_at TIMESTAMPTZ, fills_at TIMESTAMPTZ, all_venues_due_at TIMESTAMPTZ
);
CREATE TABLE consensus_events (
    instrument_id VARCHAR, cohort VARCHAR, direction VARCHAR, first_seen_at TIMESTAMPTZ,
    window_start TIMESTAMPTZ, notional_usd DOUBLE, wallets INTEGER,
    source VARCHAR, PRIMARY KEY (instrument_id, cohort, direction, first_seen_at)
);
ALTER TABLE prints ADD COLUMN first_fill_ts TIMESTAMPTZ;
ALTER TABLE prints ADD COLUMN avg_px DOUBLE;
