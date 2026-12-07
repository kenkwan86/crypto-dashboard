-- Keep the first import path and record the other contributors to merged rows.
ALTER TABLE market_snapshots ADD COLUMN merged_sources VARCHAR[];
ALTER TABLE funding ADD COLUMN merged_sources VARCHAR[];
