-- Live setup record: alerts carry the pre-registration hash and entry/horizon details.
ALTER TABLE alerts ADD COLUMN setups_hash TEXT;
ALTER TABLE alerts ADD COLUMN direction INTEGER;
ALTER TABLE alerts ADD COLUMN entry_ts TEXT;
ALTER TABLE alerts ADD COLUMN entry_price REAL;
ALTER TABLE alerts ADD COLUMN horizon_end TEXT;
ALTER TABLE alerts ADD COLUMN logged_at TEXT;
ALTER TABLE alerts ADD COLUMN source TEXT;
ALTER TABLE alert_grades ADD COLUMN hit INTEGER;
ALTER TABLE alert_grades ADD COLUMN gross REAL;
ALTER TABLE alert_grades ADD COLUMN cost REAL;
ALTER TABLE alert_grades ADD COLUMN exit_ts TEXT;
CREATE INDEX alerts_setup_market ON alerts (setup, instrument_id, ts);
CREATE TABLE setup_live_state (
    scope TEXT PRIMARY KEY NOT NULL, evaluated_to TEXT NOT NULL, run_at TEXT
);
-- Briefs: generation, facts and status so a failure is a stored row, not a gap.
ALTER TABLE briefs ADD COLUMN generation_id TEXT;
ALTER TABLE briefs ADD COLUMN facts_json TEXT;
ALTER TABLE briefs ADD COLUMN status TEXT;
ALTER TABLE briefs ADD COLUMN model TEXT;
ALTER TABLE briefs ADD COLUMN reason TEXT;
