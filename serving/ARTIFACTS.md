# Serving artifacts

Every request opens one immutable generation. `manifest.json` records its UTC `as_of`,
write time `published_at`, generation ID, and each artifact's path, kind, rows, byte size,
SHA256 and `written_or_linked` (`written`, `linked`, or cross-filesystem `copied`).
JSON has `rows: null`; parquet counts actual rows. Artifact names omit file extensions.
`Artifact('history', content)` replaces history; omitted history or explicit `None`
carries forward the previous valid generation. Intraday content must always be supplied.
The caller holds the database write lock throughout publication.

| Name | Kind | Columns / fields | Planned phase-3 readers |
|---|---|---|---|
| latest_snapshots | intraday parquet | All snapshot columns below, plus instrument metadata below; latest observed row per instrument at or before as_of | Home, markets, market detail |
| snapshots_48h | intraday parquet | All snapshot columns below; all markets, inclusive [as_of − 48 hours, as_of], native 5-minute observations | Home, markets, market detail charts |
| health | intraday JSON | run_id, as_of (UTC ISO), per_source_status (endpoint/venue → status and rows), quality_events (this run's stored event records), unclassified_instrument_count | Health, freshness indicators |

Snapshot columns: instrument_id, ts (UTC observation time), mark_px, oracle_px, mid_px,
prev_day_px (quote prices), open_interest (contracts), oi_usd (USD), funding_rate
(fraction per funding_interval_h hours), funding_interval_h, premium (fraction),
day_ntl_vlm (24-hour quote notional), max_leverage, at_oi_cap, source, run_id.
Instrument metadata: venue, dex, base, size_multiplier, asset_class, underlying, quote,
session_calendar, listed_at, delisted_at, first_seen_at, updated_at (timestamps UTC).
Quality events: run_id, source, ts, severity, stage, message, response_bytes, response_sha256.

Missing observations remain holes; there is no filling or source substitution. A failed
source can leave an older row in latest_snapshots: display its own ts/source together
with health status. The reader's stale_note names a corrupt generation fallback.
An empty Snapshot has kind="empty" and must be rendered as “No data yet”.
Readers capture artifact bytes once so an already opened request survives retention.
SHA256 validation is optional (`open_current(..., verify_sha256=True)`); size checks
always run. No history artifacts or pages are introduced in phase 1.
