-- 0010 and 0011 are reserved for the wallet worktree.
CREATE TABLE cost_samples (
    ts TIMESTAMPTZ NOT NULL, instrument_id VARCHAR NOT NULL, asset_class VARCHAR NOT NULL,
    half_spread_bp DOUBLE NOT NULL, walk_10k_bp DOUBLE, walk_50k_bp DOUBLE,
    source VARCHAR NOT NULL, PRIMARY KEY (ts, instrument_id)
);
