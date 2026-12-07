ALTER TABLE wallet_activity RENAME COLUMN instrument TO instrument_id;
UPDATE wallet_activity SET instrument_id = 'hl:' || instrument_id
WHERE NOT starts_with(instrument_id, 'hl:');
ALTER TABLE wallet_activity ADD COLUMN buy_notional_usd DOUBLE;
ALTER TABLE wallet_activity ADD COLUMN sell_notional_usd DOUBLE;
ALTER TABLE wallet_activity ADD COLUMN first_ts TIMESTAMPTZ;
ALTER TABLE wallet_activity ADD COLUMN last_ts TIMESTAMPTZ;
-- This is the newly ingested address set for the most recently committed tick.
CREATE TABLE wallet_seen (address VARCHAR PRIMARY KEY, last_trade_ts TIMESTAMPTZ);
