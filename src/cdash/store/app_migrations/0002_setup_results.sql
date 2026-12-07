CREATE TABLE setup_results (
    setup_id TEXT NOT NULL,
    run_at TEXT NOT NULL,
    setups_hash TEXT NOT NULL,
    costs_hash TEXT NOT NULL,
    period_start TEXT,
    period_end TEXT NOT NULL,
    events INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('incubating', 'passed', 'failed', 'descriptive')),
    summary_json TEXT NOT NULL,
    limitations TEXT NOT NULL,
    PRIMARY KEY (setup_id, run_at)
);
