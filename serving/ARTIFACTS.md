# Serving artifacts

`cdash.serving.artifacts.build(conn, paths, now, run_id, stages, history=...)`
uses the existing write-session connection. Tick builds intraday artifacts; collect
and daily also build history. No source calls or second database connection occur.
`publish()` receives only DataFrames/dicts. The web process never imports DuckDB.

Every parquet has `as_of` (UTC computation cutoff) and `source`. Observation times
(`ts`, `observed_at`, `day`, `hour`, `cash_date`) describe the actual data, which may
be older than `as_of`. Changes are fractions, funding is a fraction per native
interval unless named otherwise; annualised funding is a fraction, not percent.
Inherited analytic columns ending in `%` or `apr_%` are percentages. Display the
observation time and source alongside numbers; `as_of` is not a freshness claim.
History retains its original `as_of` when linked. Missing values remain null.
Empty artifacts retain their schema and get a manifest `notes[name]` explanation;
missing options components have their own notes. On a first tick, history contains
empty `as_of, source` frames with a “not built by collect or daily yet” note.

## Intraday inventory

| Artifact | Kind | Columns / fields and construction | Pages |
|---|---|---|---|
| latest_snapshots | parquet | Latest snapshot at/before now per active instrument, plus instrument metadata; `funding_per_hour = funding_rate / funding_interval_h`, `funding_annualised = per_hour * 8760`, `funding_baseline` (HIP-3 only, within 1e-12 of 0.00000625/h), `mark_oracle_premium = mark_px/oracle_px - 1`, `bucket`, `oi_change_{1h,24h,7d}`, `oi_delta_{1h,24h,7d}`, `funding_change_{1h,24h,7d}` | Home, Crypto, Tradfi, Market, Leverage |
| snapshots_48h | parquet | `ts, instrument_id, mark_px, oracle_px, oi_usd, funding_rate, premium, source, as_of`; last native observation in each five-minute bucket in inclusive [now−48h, now], OI **above $1M at that observation**, non-delisted instruments only | Home, Crypto, Tradfi, Market |
| leverage_map | parquet | `bucket, hl_oi_usd, reference_oi_usd, markets, observed_at` (oldest contributing observation), `{hl,reference}_oi_change_{1h,24h,7d}, source, as_of`; separate Hyperliquid and Binance+Bybit cohorts, change only with a complete matched prior cohort | Home, Leverage |
| movers | parquet | `instrument_id, metric` (oi/funding), `period` (1h/24h), `direction, change, observed_at, source, as_of`; top ten positive and negative changes per metric/window | Home, Leverage |
| offhours_board | parquet | Latest equity/index NYSE rows plus `cash_session_open, calendar_source, last_session_close, cash_date, cash_close, cash_source, move_since_cash_close, note`; move is current perp mark / latest completed cash close − 1, not the return of the perp from its own earlier mark | Home, Tradfi |
| liquidations_24h | parquet | `symbol, source, long_usd, short_usd, total_usd, observed_hours, long_hours, short_hours, observed_at, window_start, window_end, coverage, as_of`; hourly rows from the keyed liquidations table in [floor(now to hour)−24h, floor(now to hour)), grouped by coin and source. USD sums of observed rows only; complete requires 24 observations for both sides. Missing hours are labelled partial; absent coins stay unavailable. No daily rows or fallback | Home cascade monitor, Crypto |
| health | JSON | `run_id, generation_id, as_of, source, per_source_status, quality_events, coverage, unclassified_instrument_count, run_times, data_root_bytes, disk`; source statuses include `last_good_at, failing_streak, status, rows, coverage, source, as_of` | Health, trust strip |

Snapshot fields retained: `instrument_id, ts, mark_px, oracle_px, mid_px, prev_day_px,
open_interest, oi_usd, funding_rate, funding_interval_h, premium, day_ntl_vlm,
max_leverage, at_oi_cap, source, run_id` and storage provenance where present.
Metadata: `venue, dex, base, size_multiplier, asset_class, underlying, quote,
session_calendar, listed_at, delisted_at, first_seen_at, updated_at`, plus import
symbol metadata. `premium` is the source's premium; `mark_oracle_premium` explicitly
measures mark versus oracle. No spot leadership or wallet cluster value is invented.

OI/funding changes match instrument **and source**, using the newest observation
in (now−window−1h, now−window]. A missing denominator stays null; no cross-source
splice or zero fill occurs. Current rows require an observation within 15 minutes for native Hyperliquid ticks
and two hours for hourly sources (including legacy HL); boundaries are inclusive.
Latest snapshots retain stale observations with `stale`, `stale_since` (observation plus grace)
and `listing_hidden`. Listings hide delisted instruments and observations older than seven days,
with a count in the note; detail pages retain them. Stale rows are dimmed with a time chip.
Only fresh observations feed totals, rankings and heat maps.
Reference funding joins the newest funding row at/before now, live or settled, normalized
by its interval, with `funding_observed_at` and `funding_source`. Funding older than its
native interval (minimum two-hour grace) is excluded from heat and funding movers.
Coinalyze rows have no funding; Crypto shows their OI only in a separate aggregate column. Buckets are
crypto majors (BTC/ETH/SOL/HYPE), crypto alts, index, equity (single stocks and
classified ETFs), commodity, fx, pre_ipo and unclassified. Coinalyze aggregate OI
is excluded from leverage totals and venue history to avoid counting native venues
twice; it remains available in latest snapshots and crypto analytics.

NYSE uses pandas-market-calendars if installed. Otherwise `config/calendars.yaml`
provides 2026–2027 holidays and early closes, with 09:30–16:00 America/New_York
weekday hours and DST-aware wall times. The fallback is named in every row and
returns unavailable outside those years. Cash rows from an unfinished cash day
are excluded. Missing cash produces null comparison values and “no cash reference”.

Health skips non-object stage entries and non-object stage maps (including import-v1 `{"errors": []}`); absent or non-string status is unknown. The runs.rows payload is not interpreted.
Health reads runs in time order and quality events through now. Failed/degraded
stages or error events increment the streak once per run; a good stage resets it
and records its run observation time. Warning-only misses do not degrade a good
source. Event-only sources have no invented success time. Coverage reports latest
snapshot counts by stored source (a stage without matching snapshot source has zero).
Unclassified count includes active instruments without snapshots. `data_root_bytes`
counts allocated blocks once per inode; `disk` reports containing-filesystem total,
used and free bytes. Generation ID is inserted by the publisher before serialization.

## History inventory

All are parquet; common `as_of, source` columns are additional to those below.

| Artifact | Columns / construction | Pages |
|---|---|---|
| crypto_cross_section | v1 `cross_sectional_table`: `symbol, funding_rate, funding_z90, oi_usd, oi_src, oi_change_7d, oi_z90, return_30d, momentum_z90, funding_rank, oi_rank`; `crowding` from label_table; current_basis adds `ts, age_h, stale`, each venue's `*_apr_%`, and each pair's `*_apr_%, *_z, *_paying` | Crypto |
| regime | `ts, funding_z, funding_pct, oi_z, momentum_z, breadth, dvol_pct, regime, universe_recorded, n_components`; unchanged compute_regime components and mean | Regime, Home context |
| regime_returns | `bucket, regime_lo, regime_hi, n_days, avg_coins, avg_components, recorded_universe_days`, BTC/universe 7d/30d `{n,p25_%,med_%,p75_%}`, `limitations`; unchanged prior-history bucket_table | Regime |
| lab_regime_buckets | Same bucket table and limitations as regime_returns; v1 `dashboard/pages/6_Research.py` has this one data builder, reused without Streamlit | Lab |
| liquidations_daily | `symbol, day, long_usd, short_usd` from daily_liquidations; hourly sums with at least 20 observations take precedence, otherwise the named daily-row fallback | Liquidations, Crypto |
| flush_events | `symbol, ts, side, usd, ratio, z`; flush_events over hourly-only flush_panel, last 48h | Liquidations, Home |
| flush_after_effects | `sample` (base/long/short), `n, hit_rate, mean_return, threshold, forward_hours, start, end`; unchanged v1 flush.falsifier over the full available hourly panel, exact t+24h Binance close joins. Missing endpoints excluded; base requires both z-score baselines. Hit rate and mean return are fractions. Preliminary descriptive results; clustered events are not independent | Liquidations |
| top_flush_now | `symbol, ts, usd, ratio, z, oi_usd, oi_src, window` (long/short); ten per side, latest observations no older than six hours | Liquidations, Home |
| oi_history_hourly | `hour, bucket, venue, source, oi_usd`; latest instrument observation per hour, then sum by bucket/venue/source, last 90 days; overlapping Coinalyze aggregate excluded | Leverage |
| funding_history_hourly | `instrument_id, hour, observed_at, rate, interval_h, funding_per_hour, premium, kind, source`; latest native observation per hour, 30 days, no interpolation | Crypto, Tradfi, Market |
| options_metrics | Tagged union `component`: term_structure/rr25 have `ts, currency, expiry, days_to_expiry, atm_iv, call25_iv, put25_iv, rr25, total_oi, timestamp_quality`; dvol has `currency, ts, open, high, low, close`; vol_spread has `currency, ts, dvol, rv30_close_to_close, rv30_parkinson, spread, spread_pct` (trailing-year percentile). Null columns across components are intentional | Regime |
| market_detail_series | Tagged union `component`: snapshot has `instrument_id, ts` (hour), `observed_at, oi_usd, mark_px, oracle_px, premium, funding_rate, funding_interval_h, venue, underlying, bucket`; funding has `instrument_id, ts, rate, interval_h, premium`; candle has `instrument_id, ts, interval, open, high, low, close, volume`; cash has `instrument_id, underlying, date, close`. Snapshot/funding/hourly candles cover 90 days; daily candles cover all stored history to listing; cash overlays use completed closes | Market |

Analytics reuse the existing v1-compatible views and formulas under an injected
observation cutoff and query cache. No query may select future observations.
Options expiries and return horizon names can refer to future dates; they are
contracts, not future observations. Legacy availability times and historical
classification revisions cannot be reconstructed. Lab/regime returns explicitly
retain the survivorship, overlapping-window and unknown-membership limitations;
they are descriptive context, not passed setups.

## Publication, cache and measured size

Manifest fields: `generation_id, as_of, published_at, artifacts, notes`. Each entry
has `path, kind, rows, bytes, sha256, written_or_linked`. Files and manifest are
fsynced before atomic pointer swap; retain 48 generations. Omitted history is
hard-linked (named cross-filesystem copy fallback), including its missing-input
notes. Rebuilt history replaces its prior notes.

Reader LRU holds **three generations**, keyed by data-root generation directory
and generation ID. Requests resolve current once, stat files for corruption or
removal, and reuse captured bytes and decoded tables. Returned DataFrames and
manifests are copies. Optional SHA256 verification upgrades an unverified cache
entry. Corrupt/missing generations fall back with a stale note. Captured requests
survive retention. Tests cover concurrent publication and DuckDB-free imports.

Frozen v1 copy imported read-only into `/tmp/cdash-step3a-frozen`, cutoff
2026-12-07 09:00 UTC (Parquet bytes, not in-memory sizes):

| Intraday artifact | Rows | Bytes |
|---|---:|---:|
| latest_snapshots | 815 | 110,765 |
| snapshots_48h | 9,488 | 127,672 |
| leverage_map | 8 | 5,604 |
| movers | 60 | 6,302 |
| offhours_board | 175 | 52,600 |
| health | JSON | 593 |

History build/publication: 29.11 s; subsequent tick: 0.28 s, all 11 history files
linked. Largest history: market_detail_series, 600,396 rows / 7,819,497 bytes;
options_metrics: 202,176 rows / 5,359,330 bytes. Frozen data has only a few hours
of HIP-3 observations, so this is not a full two-day live-size projection. The
$1M cutoff limits the high-frequency series; every active market remains in
latest_snapshots and history. The manifest exposes exact sizes on every publish.

## Open items

Binance spot / perp basis: **not collected**. v1 never collected Binance spot,
and v2 has no spot source. Mark / oracle premium is separate context, not an
observed Binance spot basis.

`liquidations_hourly` is an intraday artifact: `ts, source, long_usd, short_usd,
observed_markets, as_of`, hourly-only observed sums in the same 24h window as
`liquidations_24h`. Home uses this compact chart and the top ten coin totals.
Home caps funding at 30 markets by OI, movers at five per list and off-hours at ten
by absolute move. All tables cap at 200 rows with counts; chart tables collapse.
Daily liquidation charts sum observed coins by source/day, retain the latest 200
observations, and label varying coverage. No missing observations are zero-filled.
Trust chips group eight providers by worst current status; job-prefixed backfill
stages are excluded from provider groups; a collapsed Jobs section shows the latest run per backfill job. Provider mapping uses explicit stage prefixes. Shared web formatting uses USD
suffixes, signed percentages, funding bp/hour and UTC dates, with missing tooltips.
### Wallet scoring history (step 4c)

`cdash wallets score` publishes `wallet_scores` and `wallet_rank_persistence` as history
artifacts, alongside refreshed intraday health and market artifacts. Both include
`source` and `published_as_of`; scores retain their scoring `as_of` and covered fill span.
Metrics remain a JSON object in `wallet_scores`, including mark coverage and benchmark
availability. Subsequent tick publication links these history files unchanged.
Ranks describe the observed past; only events after the score's `as_of` qualify for S7.

The scoring window contains 30 UTC calendar dates ending at `as_of` (the last date can
be partial). Daily marks use the latest observed account snapshot on each date; the
opening mark must have been observed at or before the window start, within one day.
Missing initial or daily marks withhold Quality ranking, rather than assuming an open
position's historical unrealized PnL was zero. Today's benchmark uses the latest stored
Hyperliquid mark at or before `as_of`; a missing mark or closed candle leaves a hole.
The hedger rule's otherwise undefined “within 20% of zero” uses gross position notional
as its USD denominator. This classification is descriptive, not proof of hedging.

Operational command: `.venv/bin/cdash wallets score [--limit N] [--as-of ISO_TIMESTAMP]`.
`--limit` bounds new work; repeat with the same `--as-of` to continue committed batches.
Historical cutoffs require stored account snapshots at that exact cutoff and a prior
role observation; current-state API responses are never assigned a historical time.
Roles are cached in `wallets` for 30 days. HTTP runs outside the database lock and each
batch of up to 20 wallets commits its progress marker with its data. Failed wallets have
quality events and remain retryable. All API requests use the shared 800-weight budget
plus the scoring job's 400-weight rolling-minute ceiling, as specified in the plan.

Polling estimates use observed peak fills per five-minute/hourly bucket, verified API
weights from `docs/hl-api-facts.md`, actual venue counts, and the plan's 20 event wallets
per tick. Unpinned followed wallets are removed from the worst rank first; if necessary,
controls are suspended too. Pins are retained and an over-budget estimate is reported;
the shared limiter still prevents requests exceeding its cap. Monthly controls use a
SHA-256 ordering seeded by UTC month, frozen when the candidate pool completes. Empty
rank history yields NULL persistence and an explanation; an observed later ranking with
no survivors yields zero. The month horizon is a calendar month.

Schema refinement from the recorded fills: `wallet_trips` also keys on `open_tid`.
This is the opening fill ID plus `:carry` for an already-open inferred leg or `:entry`
for a new leg; the discriminator preserves both sides of a flip at a coverage gap.
Multiple distinct trips in one millisecond therefore survive persistence. Suspended
control members remain in the monthly cohort table and carry an explicit metrics flag.

Scoring cost controls (4c follow-up): new candidates receive one newest-fill screen
before account, role or funding requests. `metrics.screened_out` records rejection;
these rows cannot rank or join the control cohort. Screens expire after seven days;
pins bypass the cooldown, and activity newer than the screen can reopen it when
seven-day notional reaches twice the larger of $25,000 and the screen's notional
(`rescreen_notional_multiplier` in `config/wallets.yaml`). MM/HFT screens store no
fills, trips, funding or account snapshots.

Funding normally uses hourly positions reconstructed from fills and stored hourly
rates, labelled `funding_source: estimated_from_positions`. Prices use an oracle or
mark at/before the hour (at most one hour old), or a closed hourly candle. Missing
rates/prices, position gaps or holdings without fill history use `userFunding` paging,
with the affected coins/reasons in metrics; followed/pinned wallets also use that
endpoint. Estimated rows never become an actual-funding paging cursor.

`max_weight_per_run` defaults to 120,000, alongside the existing 400/minute pacing
and shared 800/minute bucket. Admission reserves the maximum response size before
each request/retry; actual base and row weights are counted. An interrupted wallet
remains unscored and is retried next run. Priority tiers are pins, previously followed
and control, leaderboard, then stream; oldest coverage leads within each tier to
rotate the tail, followed by 30-day leaderboard PnL or seven-day stream notional.
The run stage and published wallet-score notes report pool size, scored, screened,
cached screens, deferred and weight spent, plus observed average cost per outcome.
Per-wallet metrics and logs carry actual weight spent and scoring time.

### Wallet following (Step 4d)

Tick and collect publish these intraday artifacts, each with `as_of` and
`source=hyperliquid:wallet observations`. Empty inputs remain empty with a manifest note.

| Artifact | Columns and meaning | Planned consumers |
|---|---|---|
| `consensus` | `instrument_id`, signed `net_notional_usd`, `long_wallets`, `short_wallets`, dollar `change_1h`, `change_24h`, size-weighted `average_entry`, `mark`, fractional `entry_vs_mark`, `position_as_of`, `mark_as_of`, `stale_wallets` (>15 minutes) | Consensus, Home, market detail |
| `prints_feed` | Stored print fields, including address, instrument, open/add/trim/close/flip label and immutable `first_seen_at`; followed wallets, at least $5,000, last seven days, newest observation first | Flow, wallet profile, market detail |
| `flow` | `instrument`, UTC `session_day`, `bought_usd`, `sold_usd`, distinct `wallets`, `wallet_addresses`; deduplicated retained fills from followed wallets | Flow |
| `liquidation_bands` | `instrument_id`, one-percentage-point `band_lower_pct`/`band_upper_pct`, absolute `notional_usd`, distinct wallets, position/mark observation times; within ±10% of mark, followed or top-50 quality/Tradytics ranks | Leverage, Consensus, market detail |
| `consensus_events` | `instrument_id`, followed/control `cohort`, long/short `direction`, detection `first_seen_at`, `window_start`, net `notional_usd`, distinct `wallets`, source | S7 evaluation in Phase 5 |

Consensus changes use the same current followed addresses at both endpoints; missing
historical inputs stay null. They describe positions as last observed, not inferred
live positions. Failed position requests preserve the old observation and emit quality
events; the age and stale-wallet count expose that gap. Successful empty venue checks
write zero positions. Liquidation bands are context, not predicted liquidations.

Events use print observation time, not fill time, within four hours and strictly after
the ranking's `as_of`. Orders last filled before ranking are excluded even when
first discovered by a later sweep, so scoring backfills cannot create live events.
Signed opening/addition notionals are netted per wallet before
counting contributors. A market/cohort/direction has no second event within four hours.
Thresholds are `consensus_event.min_wallets` and `.notional_usd` in `config/setups.yaml`
when that section exists, otherwise the named fallback is `config/wallets.yaml`
(3 wallets, $1 million). This is an incubating trigger, not evidence of an edge.
Phase 5 must use the first market snapshot strictly after event `first_seen_at` for
copy entry, never the fill price; costs, outcome grading and cross-market dependence
are not implemented by these artifacts.

Wallet following previews immutable pending spool batches before fetching; the final
write transaction validates/ingests them with positions, fills, prints and publication.
Stored activity plus fill checkpoints preserve deferred stream work after `wallet_seen`
is reset. Positions use held venues and venues traded in the last seven days. Stable
wallet phases distribute all-venue checks over twelve ticks; failures remain due.
The oldest completed wallet check runs first. New wallets without a fill cursor fetch
seven days, a bounded initial window; paging ceilings/stalls are visible quality events.
Hourly collect sweeps every followed/control wallet even when the market universe is missing.

The shared budget admits `realtime` up to 800 rolling weight/minute, `hourly` only with
150 tokens left, and `bulk` only with 300 tokens left and rolling total at most 500.
Score/backfill use bulk; collect/daily use hourly. Tick stages record market/follow
weights. `cdash wallets budget-report --since <timezone-aware timestamp>` reads completed
minutes in `logs/hl-budget.log` plus the current shared minute and reports peak rolling
weight and per-part totals. Old log lines without parts remain valid. HTTP 429 cooldowns
are shared by every priority. No new network calls are introduced by reporting.

### Wallet pages (step 4e)

`wallet_rankings` (history, score/hourly/daily publication) contains the latest score
batch per segment: address, both ranks, class, covered_from/to, followed/control,
pinned, ceiling_hit, underwater and scalar PnL, win rate, profit factor, drawdown,
Sharpe and closed-trip metrics, plus mark_as_of and coverage_note (hourly price
sources or named coverage gaps, displayed on rankings and profiles).
`rank_persistence` (history) selects the latest
measurable seven-day and monthly cohorts per segment, otherwise the latest unmeasured week cohort;
its date is the cohort start, not the publication date. Both include source/as_of.

`wallet_profiles` (intraday) has one row per followed, pinned or top-200 wallet in
either ranking: address, source/as_of, JSON daily/trips/positions/prints/markets.
Daily contains up to 400 wallet_daily observations, trips the newest 100, prints
the newest 100; open positions use latest observations per instrument as of cutoff.
Markets include all stored trips/prints at cutoff and current open positions.
The daily equity chart shows observed account value, not inferred returns; deposits
can change it. Missing account marks remain holes. Score-derived content only changes
when a scoring job writes it; intraday profiles refresh positions and prints on ticks.

Consumers: `/wallets`, `/wallet/{address}`, `/flow`, `/consensus`; consensus, prints_feed,
flow and liquidation_bands retain the step 4d contracts. Flow displays the UTC session
date at the generation cutoff, with no fallback to an older day. Home uses five changes and
five opening prints per segment; market detail filters positioning by instrument.
Wallet tables show at most 30 rows with shown/total counts; the profile chart/table
shows 60 recent daily rows. Rankings are side by side on wide screens. Personal labels
and pins are read/written only in app.db; POSTs require an exact same-origin Origin.
Addresses are shortened in displayed table text; full addresses appear in profile
headers and navigation/form URLs. No external identity labels are used.
