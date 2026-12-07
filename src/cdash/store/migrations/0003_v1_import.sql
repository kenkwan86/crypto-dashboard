-- Existing auxiliary rows were collected natively before import was introduced.
ALTER TABLE universe_membership ADD COLUMN writer VARCHAR DEFAULT 'cdash';
ALTER TABLE universe_membership ADD COLUMN ingested_at TIMESTAMPTZ;
ALTER TABLE universe_membership ADD COLUMN import_source VARCHAR;
ALTER TABLE leaderboard_daily ADD COLUMN writer VARCHAR DEFAULT 'cdash';
ALTER TABLE leaderboard_daily ADD COLUMN ingested_at TIMESTAMPTZ;
ALTER TABLE leaderboard_daily ADD COLUMN import_source VARCHAR;
ALTER TABLE wallet_activity ADD COLUMN writer VARCHAR DEFAULT 'cdash';
