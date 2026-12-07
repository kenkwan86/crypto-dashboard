-- Legacy HL series retain imported coverage; native rows require recorded membership.
-- Merged imports retain legacy ownership even when phase 0 was imported first.

CREATE OR REPLACE VIEW _v1_funding_provenance AS SELECT coalesce(i.legacy_symbol, i.base) AS symbol, s.ts, CASE i.venue WHEN 'hl' THEN 'hyperliquid' WHEN 'coinalyze' THEN 'coinalyze_agg' ELSE i.venue END AS exchange, s.rate, s.interval_h, s.kind, s.ingested_at, s.import_source
FROM funding s JOIN instruments i USING (instrument_id)
WHERE (i.venue IN ('binance', 'bybit', 'coinalyze') OR (i.venue = 'hl' AND coalesce(i.dex, 'main') = 'main')) AND (i.venue <> 'hl' OR
    (s.import_source IS NOT NULL AND (split_part(s.import_source, '/', 1) = 'v1:funding' OR
    list_contains(list_transform(coalesce(s.merged_sources, []::VARCHAR[]), p -> split_part(p, '/', 1)), 'v1:funding'))) OR
    (s.import_source IS NULL AND EXISTS (
        SELECT 1 FROM universe_membership u WHERE u.instrument_id = s.instrument_id)));

CREATE OR REPLACE VIEW _v1_open_interest_provenance AS SELECT coalesce(i.legacy_symbol, i.base) AS symbol, s.ts, CASE i.venue WHEN 'hl' THEN 'hyperliquid' WHEN 'coinalyze' THEN 'coinalyze_agg' ELSE i.venue END AS exchange, s.oi_usd, s.ingested_at, s.import_source
FROM market_snapshots s JOIN instruments i USING (instrument_id)
WHERE (i.venue IN ('binance', 'bybit', 'coinalyze') OR (i.venue = 'hl' AND coalesce(i.dex, 'main') = 'main')) AND s.oi_usd IS NOT NULL AND (i.venue <> 'hl' OR extract(minute FROM s.ts) = 0) AND (i.venue <> 'hl' OR
    (s.import_source IS NOT NULL AND (split_part(s.import_source, '/', 1) = 'v1:open_interest' OR
    list_contains(list_transform(coalesce(s.merged_sources, []::VARCHAR[]), p -> split_part(p, '/', 1)), 'v1:open_interest'))) OR
    (s.import_source IS NULL AND EXISTS (
        SELECT 1 FROM universe_membership u WHERE u.instrument_id = s.instrument_id)));
