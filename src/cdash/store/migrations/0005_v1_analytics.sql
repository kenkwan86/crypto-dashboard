-- v1 compatibility only: HIP-3 is excluded; HL OI retains its hourly cadence.

CREATE VIEW _v1_ohlcv_provenance AS SELECT coalesce(i.legacy_symbol, i.base) AS symbol, s.ts, CASE i.venue WHEN 'hl' THEN 'hyperliquid' WHEN 'coinalyze' THEN 'coinalyze_agg' ELSE i.venue END AS exchange, s.open, s.high, s.low, s.close, s.volume, s.ingested_at, s.import_source
FROM candles s JOIN instruments i USING (instrument_id)
WHERE (i.venue IN ('binance', 'bybit', 'coinalyze') OR (i.venue = 'hl' AND coalesce(i.dex, 'main') = 'main')) AND s.interval = '1h';

CREATE VIEW v1_ohlcv AS SELECT * EXCLUDE(import_source) FROM _v1_ohlcv_provenance;

CREATE VIEW _v1_funding_provenance AS SELECT coalesce(i.legacy_symbol, i.base) AS symbol, s.ts, CASE i.venue WHEN 'hl' THEN 'hyperliquid' WHEN 'coinalyze' THEN 'coinalyze_agg' ELSE i.venue END AS exchange, s.rate, s.interval_h, s.kind, s.ingested_at, s.import_source
FROM funding s JOIN instruments i USING (instrument_id)
WHERE (i.venue IN ('binance', 'bybit', 'coinalyze') OR (i.venue = 'hl' AND coalesce(i.dex, 'main') = 'main')) AND TRUE;

CREATE VIEW v1_funding AS SELECT * EXCLUDE(import_source) FROM _v1_funding_provenance;

CREATE VIEW _v1_open_interest_provenance AS SELECT coalesce(i.legacy_symbol, i.base) AS symbol, s.ts, CASE i.venue WHEN 'hl' THEN 'hyperliquid' WHEN 'coinalyze' THEN 'coinalyze_agg' ELSE i.venue END AS exchange, s.oi_usd, s.ingested_at, s.import_source
FROM market_snapshots s JOIN instruments i USING (instrument_id)
WHERE (i.venue IN ('binance', 'bybit', 'coinalyze') OR (i.venue = 'hl' AND coalesce(i.dex, 'main') = 'main')) AND s.oi_usd IS NOT NULL AND (i.venue <> 'hl' OR extract(minute FROM s.ts) = 0);

CREATE VIEW v1_open_interest AS SELECT * EXCLUDE(import_source) FROM _v1_open_interest_provenance;

CREATE VIEW _v1_liquidations_provenance AS SELECT coalesce(i.legacy_symbol, i.base) AS symbol, s.ts, s.interval, s.long_usd, s.short_usd, s.ingested_at, s.import_source
FROM liquidations s JOIN instruments i USING (instrument_id)
WHERE (i.venue IN ('binance', 'bybit', 'coinalyze') OR (i.venue = 'hl' AND coalesce(i.dex, 'main') = 'main')) AND i.venue = 'coinalyze';

CREATE VIEW v1_liquidations AS SELECT * EXCLUDE(import_source) FROM _v1_liquidations_provenance;

CREATE VIEW _v1_options_dvol_provenance AS SELECT currency, ts, open, high, low, close, ingested_at, import_source FROM options_dvol;

CREATE VIEW v1_options_dvol AS SELECT * EXCLUDE(import_source) FROM _v1_options_dvol_provenance;

CREATE VIEW _v1_options_chain_provenance AS SELECT instrument, ts, currency, coalesce(legacy_expiry, upper(strftime(expiry AT TIME ZONE 'UTC', '%d%b%y'))) AS expiry, strike, option_type, mark_iv, open_interest, underlying_price, volume, ingested_at, import_source FROM options_chain;

CREATE VIEW v1_options_chain AS SELECT * EXCLUDE(import_source) FROM _v1_options_chain_provenance;
