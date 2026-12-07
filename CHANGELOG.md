# Changelog

## Setups and costs

1. 2026-12-07: Pre-registration of S1-S8 and the cost schema, amended in review
   before any backtest or outcome inspection. Historical tests: S1, crypto S2/S3,
   S4 from listing, hourly venue-premium S5 and matched-base S6. HIP-3 S2/S3,
   wallet S7 and cap S8 are forward/incubating; S5's 5-minute version is graded
   separately forward. Named historical_availability_assumption replaces the
   blanket exclusion of imported history; actual starts are data-derived, ends
   are run now. Numeric thresholds unchanged. Costs remain null pending
   venue-specific measurements; no setup is marked passed.
   Costs measured by the reviewer on 2026-12-07 14:18-14:29 UTC (Hyperliquid l2Book
   by asset class; Binance and Bybit order books for crypto) before any backtest;
   half_spread_bp is the p75 cost of a $10k walk from mid. Classes with no market on
   a venue stay null and refuse.
   Canonical validated YAML fingerprint (both files): `b5602f68ef657ead3bcfc229d001b529e2ebc073165abe194bb805e7a8d6b779`.
