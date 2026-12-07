# v2 build log

Plan: `specs/2026-12-07-v2-rebuild-plan.md` (binding). Rule 12: what was done, check results,
soak checkpoints started and confirmed, open issues, next step. Implementer: Codex CLI
(`gpt-6-astra`); orchestrator and reviewer: Claude Code. Newest entries at the bottom of each
section.

## Soak checkpoints

All must be confirmed before phase 6 (cutover). "Verify" says how anyone can confirm one later.

| Phase | Checkpoint | Started (UTC) | Verify | Status |
|---|---|---|---|---|
| 0b | `crypto-dashboard-wallet-stream.service` up 24h without gaps | 2026-12-07 08:39 | `systemctl --user status crypto-dashboard-wallet-stream` shows active since start with no restarts (`NRestarts=0` in `systemctl --user show -p NRestarts crypto-dashboard-wallet-stream`); `logs/wallet-stream-status.json` `last_flush_utc` within 2 minutes of now; one or more batch files under `data/wallets/activity/<date>/` for every hour since start (`ls data/wallets/activity/*/ \| cut -c10-11 \| sort \| uniq -c`); `reconnects_total` small and `skipped_trades_total` 0 or explained | pending |
| 1 | `cdash-tick` (market part) runs for 24h | 2026-12-07 09:20 UTC (first timer run) | `systemctl --user list-timers cdash-tick.timer` shows it firing every 5 min; `journalctl --user -u cdash-tick --since '24 hours ago' \| grep -c 'Finished'` about 288 and no `Failed`; in DuckDB (`.venv/bin/python -c` with `duckdb.connect('/home/kk/data/crypto-dashboard/market.duckdb', read_only=True)` while no tick runs) `SELECT count(DISTINCT ts) FROM market_snapshots WHERE ts > now() - INTERVAL 24 HOUR` about 288; `serving/current` as-of within 10 min | pending |
| 3 | `cdash-web` on :8502 up 24h | 2026-12-07 13:41 UTC | `systemctl --user show -p NRestarts,ActiveEnterTimestamp cdash-web` shows no restart since start; `.venv/bin/python tools/check_pages.py http://100.91.17.94:8502` all 200; `journalctl --user -u cdash-web --since '24 hours ago' \| grep -c ' 500 '` is 0 | pending |
| 4 | 7 days of daily wallet scoring (rank persistence measurable) | 2026-12-08 01:00 UTC (first `cdash-wallets-score` timer run) | `journalctl --user -u cdash-wallets-score` shows 7 successful daily runs; `/wallets` shows 7-day rank persistence (not "not yet measurable"); `cdash wallets budget-report --since <start>` peak under 800 a minute | pending |
| 5 | 14 days of live alerts graded | 2026-12-07 17:30 UTC (`cdash-setups.timer` installed) | `/setups` live record shows graded alerts with n and hit rate per setup; `sqlite3 app.db "select count(*) from alert_grades"` > 0 and growing; `journalctl --user -u cdash-setups` without failures for 14 days | pending |

## Log

### 2026-12-07 — phase 0b (1): wallet activity stream (v1, `main`)

Built `collectors/wallet_stream.py` from the research prototype: one websocket on every live
HIP-3 market plus the top 30 main-venue markets by OI (215 subscriptions on 2026-12-07),
hourly market refresh, (coin, tid) dedupe in memory plus a persisted per-coin high-water
mark (`data/wallets/activity/_state.json`) so a restart does not re-count the trades
Hyperliquid replays on subscribe. Minute aggregates per (ts, address, instrument, side);
atomic batches every 60 s and on SIGTERM to `data/wallets/activity/<date>/<batch>.parquet`.
Malformed trades are skipped and counted, a failed periodic write is retried next minute.
Status in `logs/wallet-stream-status.json`; unit `ops/systemd/crypto-dashboard-wallet-stream.service`.

Checks: 77 v1 unittest tests pass (13 new). Manual run 08:33–08:35 UTC: 3 batches,
12,962 rows, 2,835 wallets, 215 instruments, exact six-column schema; second run after the
high-water-mark fix wrote `_state.json`. Review found and fixed (by Codex): endless reconnect
on a malformed trade, service exit on a failed write, re-counting replays after restart.
Known: the batch at 08:38 UTC may count up to about 10 replayed trades per market twice
(the first manual run predates the state file). Unit installed and started 08:39 UTC.

### 2026-12-07 — phase 0b (2): Hyperliquid collection status (v1, `main`)

Added atomic `logs/hl-status.json` publication to `collectors.hl_markets`, including
snapshot row/venue counts, failed venue names, leaderboard outcome and safe error
reasons. Snapshot failures preserve the previous success time and existing exit
behaviour; leaderboard-only failures remain partial successes. Collection dates
and status times use an injected `now`. Every shared v1 freshness display now shows
failed/overdue HL collection as an error and partial collection as a warning.

Checks: all 88 offline unittest tests pass, including 11 new tests using MockTransport,
temporary storage and Streamlit AppTest. Covers success, partial/total failure,
discovery/write failure, leaderboard failure and daily skip, last-success retention,
unreadable status, and the exact three-hour boundary. No live collection or service
changes performed; manual run verification remains pending with the reviewer. No new
soak checkpoint started. Next plan step: phase 0b (3), monthly universe rebuild timer.

### 2026-12-07 — phase 0b (3): monthly v1 universe rebuild (v1, `main`)

Added `tools/run_universe.sh` and repository service/timer units for day 1 at
00:37 UTC. The wrapper shares the collection/briefing lock, waits 30 minutes and
returns 75 when busy. Universe publication validates the six required columns
and at least 40 rows before atomic replacement, saves the first previous file
per UTC day under `data/universe-history/`, preserves the existing timestamped
membership observations, prints additions/removals and writes atomic run status.
Failures retain the last successful run time; source exception messages are not
logged. Updated commands and operation documentation.

Checks: all 95 offline unittest tests pass (7 new), including atomic publication,
history preservation, row/column refusal, write/replace failures, membership diffs,
status retention and isolated shell-wrapper command/lock/exit checks. Shell syntax
and scoped diff whitespace checks pass. No secrets read, live rebuild, service
installation or systemctl invocation. No new soak checkpoint started. Reviewer
next step: install the two units and manually run the wrapper, then verify the
log, status and history files; phase 0b (2) live verification and the existing
wallet-stream soak remain pending as recorded above.

Reviewer run 2026-12-07 08:45 UTC: `tools/run_universe.sh` exit 0, 50 bases, 23 added and
23 removed against the 2026-09-11 universe (previous file kept as
`data/universe-history/2026-12-07.parquet`). Timer installed and enabled; first run
2027-01-01 00:37 UTC.

### 2026-12-07 — phase 1 setup (v2 worktree)

Worktree `/home/kk/code/crypto-dashboard-v2` on branch `v2`, created from `main` at
5d0ccaa. `pyproject.toml` (Python 3.13, v1's verified pins plus the HUD's web stack),
`uv.lock`, `.venv` via `uv sync` (Codex has no network, so the reviewer syncs). Rule 11
API facts checked live by the reviewer and written to `docs/hl-api-facts.md`; recorded
responses in `tests_v2/fixtures/hl/`. Differences from the plan: a full 2,000-fill page
costs 120 weight, not 25 (event-driven tick fetches stay small); `userRole` costs 60, so it
is cached; account value is per venue; the HIP-3 oracle moves while US cash is closed.

### 2026-12-07 — phase 1b: stores, locks and request budget (blocked on dependency)

Implemented the 23 keyed market tables plus schema_migrations, numbered transactional
DuckDB migrations, pandas upserts, exclusive writer admission and shared reader locks.
Added per-job nonblocking locks (exit 75), advisory owner diagnostics, SQLite WAL app
state with numbered migrations, and `cdash validate` initialization/count reporting.
The shared Hyperliquid budget persists reservations and 429 cooldowns under flock;
sleeps occur outside the lock. A rolling 60-second admission ceiling supplements the
refilling bucket because a bucket alone permits more than 800 weight during a burst.
Completed active minutes append one JSON line to hl-budget.log; peak_per_minute also
includes the current minute from shared state and flushes completed usage.

Checks: `.venv/bin/python -m pytest -q`: 37 passed, 2 failed. Both failures require
missing `pytz`: DuckDB's Python conversion of TIMESTAMPTZ calls that package. A real
`cdash validate` invocation against a new /tmp root fails for the same reason.
`.venv/bin/ruff check .`: clean. Added 17 test cases covering schema keys, idempotence,
migration rollback, upserts, print observation-time preservation, shared/exclusive
contention, run-lock exit, SQLite WAL/rollback, validation, shared budget/refill,
minute-boundary bursts, invalid weights/state, clock rollback and shared 429 backoff.

Status: incomplete, stopped under the executor's new-dependency rule. Reviewer must
add `pytz` to runtime dependencies and sync the venv, then rerun pytest, ruff and
`CDASH_DATA=$(mktemp -d /tmp/cdash-validate-XXXXXX) .venv/bin/cdash validate` before
accepting this step. No packages installed, lockfile changed, secrets read, network
calls, production writes, commits or service changes. No new soak started. Apart from
the stricter rolling-window budget, no planned scope changes; wallet/app schemas remain
minimal for refinement in later phases. Next step: unblock and verify 1b, then continue
phase 1 source collection and publishing.
Reviewer: added `pytz` (DuckDB needs it for TIMESTAMPTZ), `uv sync`; 39 tests pass, ruff
clean, `cdash validate` on a fresh root creates all 24 tables. Accepted the rolling 60 s
ceiling on top of the token bucket (stricter than the plan, never looser).

### 2026-12-07 — phase 1c: instruments and Hyperliquid tick
Built validated YAML classification (342 HIP-3 overrides; 58 explicitly unclassified),
budgeted HTTP parsing/retries, atomic instrument/snapshot ingestion and `cdash tick`.
Added safe quality events, run stages, busy status JSON, validate coverage and future hooks.
Checks: 58 offline tests pass (20 new cases); ruff clean; fresh tmp-root validate passes.
Uses verified API weights (2,000 fills = 120); no other plan deviations or new dependencies.
No live requests, secrets reads, production writes or service changes. Next: step 1d publishing.

### 2026-12-07 — phase 1c review fixes: cash sessions and classifications
Set NYSE sessions on all 13 reviewed US index perps; classified TLT as an equity ETF
and HO as heating oil. Non-US sessions and the remaining unclassified entries are unchanged.
Added 14 regression cases covering US sessions, TLT/HO and non-US session preservation.
Checks: 72 offline tests pass; ruff clean; fresh tmp-root `cdash validate` passes.
No plan deviations. Existing uncommitted step 1c work preserved; no live calls or service changes.
Reviewer 1c: live `cdash tick` against a scratch root 2026-12-07 09:02 UTC: exit 0 in 5 s,
577 markets on 11 venues ($10.1B OI; main $6.12B, xyz $3.88B), 9 main-venue markets at
the OI cap, 56 instruments unclassified (shown by `cdash validate`). Six HIP-3 venues
(abcd, cash, flx, hyna, km, vntl) show zero OI: their markets are delisted (matches v1
phase 0 snapshots). Tick weight is about 460 per run (11 venues × 2 calls), about 92 a
minute, not the plan's 48: OI caps are fetched per venue every tick. Within budget.

### 2026-12-07 — phase 1d: immutable serving publication
Built fsynced generations, atomic current symlink, history links/copy fallback and 48-generation retention.
Added a DuckDB-free reader with corruption fallback and captured bytes that survive retention.
Tick now publishes latest snapshots, 48-hour observations and run health inside its write session.
Documented artifacts; 16 new test cases cover crashes, corruption, concurrency, history and tick windows.
Checks: 88 offline tests pass; ruff and scoped diff whitespace checks clean.
No plan deviations or dependencies; no live calls, production writes or soak started. Changes uncommitted.
Reviewer 1d: two live ticks into a scratch root published two generations; `current`
symlink swapped; 577-row `latest_snapshots`, `snapshots_48h`, `health`. Note for phase 3:
the reader loads every artifact of a generation per open; cache by generation id in the
web app once history artifacts grow.

### 2026-12-07 — phase 1e: backup and compact
Built verified DuckDB/SQLite backups, seven-copy retention, locked compaction and both timer units.
Retention uses UTC cutoffs, calendar years, trip close time and first position per wallet/market/hour.
Compaction verifies every table and keeps the original file until the next successful compact.
Safety refinement: retention runs on a private copy before rewriting; failures preserve live rows (extra temporary disk).
Checks: 99 offline tests pass (13 new; two obsolete stub cases removed); ruff clean; tmp-root CLI validate/backup/dry-run/compact/validate pass.
No dependencies, live calls, production writes, service changes or soak started; restic coverage remains for operational verification.

### 2026-12-07 — phase 1e review fixes
Backup now opens SQLite normally for WAL sidecar recovery and initializes missing app state through app_db.
Backup/compact failures include 200-character messages for database, filesystem and value errors only.
Added 12 regression cases for closed WAL state, missing app state and bounded/class-only diagnostics.
Checks: `.venv/bin/python -m pytest -q`: 111 passed; `.venv/bin/ruff check .`: clean.
No plan deviations, dependencies, live calls or production writes; existing work preserved and uncommitted.

### 2026-12-07 — phase 1f: market tick systemd units
Added tick service/timer and installation, schedule, status and secrets guidance.
Reviewed backup/compact units; their v2 paths and UTC schedules remain unchanged.
Added 24 offline checks for unit contracts, v2 isolation and minute-07 calendar collisions.
Checks: full pytest 135 passed; unit-only pytest 24 passed; ruff clean.
No deviations, dependencies, secrets reads, service installation or systemctl calls.
No soak started; changes uncommitted. Next: reviewer installation and operational checks.

Reviewer 0b (2) live check: v1's 09:07 UTC hourly run wrote `logs/hl-status.json` (ok, 577
rows on 11 venues, leaderboard already_today); the dashboard warning reads it.

### 2026-12-07 — phase 1 automated checks (reviewer)

- Offline tests: 135 pass; ruff clean.
- `cdash tick` one-shot against `/home/kk/data/crypto-dashboard`: exit 0, 577 markets,
  generation published. `cdash backup` one-shot: exit 0, verified copy and app.db
  quick_check ok. `cdash compact` (scratch root): exit 0, row counts preserved.
- Restic: `~/bin/restic-backup` backs up `~/data` with excludes that do not match the v2
  root, and its SQLite pass snapshots `~/data/*/*.db`, so `app.db` is included; the DuckDB
  file is covered by `cdash backup`'s copies in `backups/`.
- Units installed and enabled: `cdash-tick.timer` (every 5 min at :xx:30), `cdash-backup.timer`
  (03:30 UTC), `cdash-compact.timer` (04:30 UTC on day 1). v1 units untouched.

Deviation (orchestration): from phase 2 on, Codex edits a development worktree
`/home/kk/code/crypto-dashboard-v2-dev` (branch `v2-dev`); after review and commit the
reviewer fast-forwards `v2` in `/home/kk/code/crypto-dashboard-v2`, which the live `cdash-*`
units run from. Reason: the units execute the worktree's code every 5 minutes, so edits in
progress would break the phase 1 soak. Branch `v2` stays the plan's branch.

### 2026-12-07 — step 2a: reference sources, universe and daily collection
Built migration 0002, universe ranking, ccxt/Coinalyze/Deribit ports, collect/daily publishing and :22/00:20 UTC units.
Checks: 167 offline tests pass; ruff clean; fresh /tmp-root validate applies both migrations; scoped whitespace check clean.
Ported test_contracts (provenance, catch-up, capture), test_minor_fixes (funding kinds/calls), test_liquidation_fill (collection); 29 source/job cases plus unit checks.
Deferred to 2c: test_funding_daily, test_staleness and the above files' analytics/health assertions; cross-file import/loader checks span 2b/2c.
Parquet writer-file mechanics do not apply to keyed DuckDB writes; detailed test disposition is in docs/collectors.md.
No scope deviations; extra snapshot_day/legacy_expiry and leaderboard metadata preserve v1 fields for lossless import. No new dependencies.
No secrets read, live calls, production writes, systemctl, commits or soak started; changes remain uncommitted for review.
Review fixes: linear-only ccxt markets, non-degrading Coinalyze market warnings with base/request failures retained, first-slot hourly HL live funding; 5 new cases, 172 tests pass, ruff clean, fresh tmp-root validate passes; no deviations; live universe <60 s target awaits reviewer timing.
Reviewer 2a live run (scratch root, 09:30-09:44 UTC): universe 8 s after restricting Bybit to
linear markets (5 min 40 s before); collect exit 0 in 5 min 24 s (binance 2,700 rows incl.
48 h sweeps, bybit 104, coinalyze 2,646; 4 Coinalyze markets without history logged as
warnings, as v1 skipped them); daily exit 0 (Deribit 2,068 rows, leaderboard 47,692
wallets, 1,615 universe rows). Collect's duration matches v1's (339 s).

### 2026-12-07 — step 2b: read-only v1 import
Built `cdash import v1`, exact v1 reconciliation, provenance, native protection and table-year write batches.
Imported phase 0 snapshots/leaderboard, universe histories and atomic, idempotent phase 0b activity batches.
Added migration 0003 for auxiliary provenance, read-only preview locks, run records and failure quality events.
Checks: 184 offline tests pass (13 new cases; obsolete import stub removed); ruff and whitespace checks clean.
Scratch-root CLI dry-run/import/re-import/validate pass; source hashes and mtimes unchanged in tests.
No scope deviations or dependencies; undated universe backups use filename observation dates, documented in collectors.md.
No live calls, secrets reads, production writes, commits or soak started; next: 2c analytics, then 2d frozen-copy parity.

### 2026-12-07 — step 2b review fix: overlapping import families
Added column-wise merging with legacy OI/funding priority in either import order.
Migration 0004 keeps the first import path and records other contributors in merged_sources.
Six new offline cases cover both orders, retries, source refresh, native protection and source immutability.
Checks: 190 tests pass; ruff clean; fresh /tmp-root validate applies all four migrations.
No plan deviations or dependencies; existing uncommitted work preserved; no production writes or live calls.
Reviewer 2b: frozen copy of v1 data taken 2026-12-07 09:51 UTC at
`/home/kk/data/crypto-dashboard/parity/v1-frozen-20261207` (89 MB, md5 list kept); import into
a scratch root in 1 min 44 s: ohlcv 1,695,153, funding 495,807, open_interest 733,261,
liquidations 179,638, DVOL 99,568, chain 270,142 rows after v1's dedupe; phase-0 snapshots
2,308; leaderboard 47,687; 0b activity 78 batches. Re-run idempotent (batches skipped);
source tree unchanged (md5). Fixed in review: a phase-0 snapshot no longer overwrites v1's
ccxt Hyperliquid OI at the same hour (column-wise merge, order independent).

### 2026-12-07 — step 2c: DuckDB analytics port
Built v1 compatibility views, unchanged analytic formulas, shared read-only UTC/as-of sessions and `cdash analytics run`.
Checks: 231 offline tests pass (41 added/ported); ruff and scoped whitespace checks clean; frozen import plus analytics CLI succeed in /tmp.
Ported funding_daily, staleness, minor_fixes funding/vol, liquidation_fill health/totals and contracts analytics; added view/session/CLI integration checks.
Skipped parquet writer/reconciliation and collector-only cases already covered in 2a/2b; briefing writes deferred; exact disposition in docs/analytics.md.
Deviations: migration 0005 because 0003/0004 exist; dropped unread regime cache; bound legacy clock reads to the run's now for --as-of, without formula changes.
No dependencies, network, production writes, commits or soak started; numeric parity remains step 2d. Changes uncommitted for review.
Reviewer 2c: `cdash analytics run` on the imported frozen v1 copy completes in 40 s
(cross section 81 coins, regime 2,142 days, funding basis 11,318 hours, chain metrics 3,020,
daily liquidations 71,520). Port diffs against v1 are limited to imports, `now`
injection (`analytics_now`), the universe source (membership table instead of
universe.parquet) and the dropped regime cache file.

### 2026-12-07 — step 2d: frozen parity (one exception awaiting approval)
Built parity CLI/reporting, current-universe import, HL compatibility scope and persisted options reconciliation order; v1 formulas unchanged.
ETH ATM mismatch was an equal-distance call/put tie reordered by storage/join, not timestamp loss or different deduplication; all 3,020 chain outputs now pass.
Frozen source v1-frozen-20261207 at 2026-12-07T09:00Z: 131 outputs pass, 12 known, 1 fail; coverage has 655 matching rows and all fields except duplicate_rows match exactly.
Known list: snapshot.health.{funding,liquidations,ohlcv,open_interest,options_chain,options_dvol}.duplicate_rows and snapshot_facts.data_quality.{funding,liquidations,ohlcv,open_interest,options_chain,options_dvol}.duplicate_rows.
Remaining failure: snapshot.coverage.duplicate_rows (510 rows); same discarded-copy count, but outside the user's exact exception list; requested approval to add that one column before rerunning.
Checks: 240 offline tests pass; ruff and scoped whitespace checks clean; added scope, merged/native provenance, ATM-order/reimport and exact-exception regressions.
Report: /tmp/report-v1-2026-12-07.md (sandbox cannot write requested data-root destination); no other deviations, dependencies, live writes or commits; step 2d remains incomplete pending exception approval.

### 2026-12-07 — phase 2 parity check (reviewer)

`cdash parity v1 --v1-data /home/kk/data/crypto-dashboard/parity/v1-frozen-20261207 --as-of
2026-12-07T09:00:00+00:00` exits 0. Report: `/home/kk/data/crypto-dashboard/parity/report-v1-2026-12-07.md`.
144 outputs: 131 pass exactly within rel 1e-9 / abs 1e-12 with identical row counts
(regime, cross section, crowding, funding basis, flush, liquidations, options chain
metrics and DVOL, regime returns, snapshot facts); 13 known differences, all the same
column: `duplicate_rows` (v1 counts superseded copies across writer files; v2 stores one
row per key, so it cannot reproduce them). Listed in `config/parity_known_differences.yaml`.
Fixed on the way: v1-compatible views exposed Hyperliquid coins outside v1's universe
(coverage 843 vs 655 rows) and one options-chain row resolved a same-key tie differently
(ETH ATM IV 50.78 vs 50.79); both now match. The run takes about 5 minutes.
### 2026-12-07 — step 3b: web shell and Health
Built serving-only FastAPI shell, copied HUD assets/palette, grouped navigation, trust strip, tiles, Health and `cdash serve`.
Checks: 249 offline tests pass (19 new web checks); ruff and scoped whitespace checks clean.
Missing health history/timings/coverage stay explicitly unavailable; unclassified list uses latest_snapshots with its limitation labelled.
Test-only polling selector handles sandbox-denied socketpair wakeups; unique /tmp basetemp avoids concurrent pytest cleanup collisions.
No scope deviations or dependencies; no secrets reads, network, production writes, service changes or soak started.
Changes uncommitted; next: review shell, integrate full artifacts/pages, then operational web soak.

Deviation (orchestration, 2026-12-07): to save wall-clock time, steps 2e and 3b were built by
Codex in parallel throwaway worktrees (`crypto-dashboard-v2-dev-e`, `-dev-w`, branches
`v2-dev-e`, `v2-dev-w`) while 2d ran, then cherry-picked onto `v2-dev` in plan order (2d, 2e,
3b) with conflicts resolved by the reviewer (2e's migration renumbered 0006 → 0009, CLI stub
lists merged). The side worktrees and branches are removed after the pick; `v2` stays the
single plan branch. A Codex sandbox run of the web tests hung (TestClient inside the
sandbox); the same tests pass outside it in 4 s; the stuck processes were stopped.

### 2026-12-07 — step 3a: page serving artifacts
Built six intraday and eleven history artifacts, shared tick/collect/daily builders, manifest notes, NYSE calendar and three-generation reader LRU.
Health now supplies last-good times/failure streaks; Coinalyze per-market OI misses warn, with base-level failure when no market is valid.
Checks: 292 offline tests pass (21 new cases); ruff and scoped whitespace checks clean; generated/empty pages, DuckDB-free reader and concurrent publication pass.
Frozen v1 import/publish in /tmp: history 29.11 s, tick 0.28 s, all eleven history files linked; intraday sizes 593–127,672 bytes, documented in ARTIFACTS.md.
Choices: $1M OI cutoff for 48h charts; omit overlapping Coinalyze aggregates from venue totals; reuse the one bucket table actually present in v1 Research.
No new dependencies, network, production writes, service changes or commits; no soak started. Changes ready for reviewer checks and commit.

### 2026-12-07 — step 3c: market pages
Built all eight serving-only market pages, sortable tables, Plotly histories/cash overlays, provenance, baseline chips and phase placeholders.
Checks: 301 offline tests pass (9 new cases); 28 web tests pass without hangs; ruff and scoped whitespace checks clean.
Tests cover generated/empty routes, unknown-market 404, manifest notes, read-only briefs, basis units, oracle context and DuckDB-free page builders.
Artifact-limited deviations: rolling 24h liquidation totals, flush falsifier after-effects and Binance spot basis remain explicitly unavailable; daily totals and threshold flush events are labelled alternatives.
No new dependencies, secrets reads, network, production writes, service changes or soak started; scratch directories removed.
Changes uncommitted. Next: reviewer checks and commit, then operational web soak.
Review fixes 3a/3c: tolerate import-run JSON shapes; log write tracebacks per job; publish/display hourly-only rolling 24h liquidation sums with coverage and unchanged v1 flush falsifier; spot basis documented not collected. Added 10 regression cases; full suite 311 passed (600s timeout), final affected checks 63 passed, ruff clean; no deviations or dependencies; scratch directories removed, changes uncommitted.
Review fixes 3c usability/correctness: excluded stale/retired markets, split HL/reference OI, grouped provider trust chips with backfill details on Health, shared formatting, bounded Home panels/charts and 200-row tables; 9 new regression cases include 700-market Home <400 KB and liquidations <1 MB; full offline suite 320 passed (timeout 600), ruff clean; no plan deviations or dependencies; scratch directories removed, changes uncommitted.
Review fixes 3c round 2: explicit provider prefixes and collapsed latest backfill Jobs; retained dimmed stale market observations with seven-day listing cutoff; joined latest reference funding with native intervals/time/source and separated Coinalyze aggregate OI. Added 4 regression tests; full offline suite 324 passed (timeout 600), ruff clean; no plan deviations or dependencies; scratch directories removed, changes uncommitted.
Reviewer 3c: pages rendered against a full generation built from a copy of the live database
(`/home/kk/data/crypto-dashboard/parity/scratch-web`, fresh tick): all routes 200; Home 75 KB,
/crypto 700 KB, /tradfi 340 KB, /liquidations 164 KB, /health 16 KB; unknown market 404.
Review rounds fixed: a crash building health from import runs, stale v1 instruments summed
into current OI, per-coin stages flooding the trust strip, a substring bug mapping the HIP-3
`cash` venue to "HUD closes", missing reference-venue funding, number formatting. Not
collected: Binance spot (spot-vs-perp context panel shows "not collected").

### 2026-12-07 — step 3d: web unit and publication under load
Built cdash-web.service with Tailscale wait/restart, debug-only artifact traces, and sidebar/asset-class HTTP checker.
Added load/retention, debug opt-in, checker success/failure and web unit checks; every fixture row carries its generation id.
Checks: 333 offline tests pass (600s timeout); final load/checker rerun 7 passed; ruff clean, including tools/check_pages.py; no TestClient hangs.
Preserved existing unknown-market 404 behavior, including empty roots; empty sidebar pages return 200 and checker reports unavailable market links.
No dependencies or other plan deviations; no secrets reads, network, production writes, systemctl or commits.
Scratch directories removed; service installation, live checker and 24-hour web soak await reviewer deployment.

### 2026-12-07 — phases 2 and 3 complete (reviewer)

Phase 2 automated check: parity passes (see the parity entry above). Live root: v1 imported
(`cdash import v1`, 2 min 21 s; native v2 rows kept), HL backfills running in the background
(`logs/backfill-2026-12-07.log`: 1d candles done; 90 days of funding; then 1h candles),
using the shared budget (peaks logged at 800, never above).
Phase 3 automated checks: 333 offline tests (every page 200 from a generation and from an
empty root, duckdb-not-imported test, publish-under-load test with no mixed generations);
live `tools/check_pages.py http://100.91.17.94:8502` all 200 (12 sidebar routes and one
market per asset class, slowest 0.8 s). `cdash-web.service` enabled 13:41 UTC. v1's 8501 still
200. Live `cdash collect` published history artifacts (6 min 49 s).
### 2026-12-07 — step 4a: wallet stream and spool ingest
Ported v1 replay/flush logic to cdash wallets stream; serving-only market selection with named budgeted HTTP fallback.
Built transactional tick spool ingest, daily side totals, wallet discovery, per-tick wallet_seen and always-on service unit.
Migration 0010 normalizes activity instrument_id; updated v1 importer; retained existing first_seen_at/last_seen_at names for compatibility.
Checks: 317 offline tests pass; ruff clean; fresh /tmp-root validate applies ten migrations; scoped whitespace check clean.
Tests: 18 v1 stream cases ported, refresh/CLI/unit checks, two-batch sums, rollback, replay-after-commit deletion and serving selection.
No scope deviations or dependencies; test-only polling selector and unique basetemp handle sandbox wakeups/cleanup; transient quota recovered.
No live calls, production writes, service changes or commits; no soak started. Ready for reviewer; next: step 4b.
### 2026-12-07 — step 4b continuation: wallet fetchers and maths
Preserved and reviewed fetchers, trips, marked daily PnL, prints and metrics; fixed pre-window trip inclusion.
Added a synthetic fixture and two metric regressions; 25 wallet cases cover paging, role TTL, flips, partials and all six prototype defects.
Checks: full offline suite 317 passed; ruff clean; scratch data removed; no production writes, migrations or commits.
Remaining: role cache is in memory; wallets has no role columns, including in the current step 4a migration.
Durable wiring awaits the shared schema contract requested from the reviewer, respecting this step's no-migration rule.
Step remains incomplete pending that contract; no new dependencies or soak started.

### 2026-12-07 — step 4b review fixes
Position discontinuities now close the prior trip at its last fill with coverage_gap and restart partial.
Trip results expose per-instrument gap counts; incomplete trips are excluded from trip statistics.
Replaced the raising regression and added two cases for repeated gaps, flat restarts and flips; 27 wallet cases total.
Checks: full offline pytest 319 passed using /tmp/cdash-4b-review-tests; ruff clean; scratch directory removed.
Role-cache persistence explicitly deferred to step 4c's role/role_checked_at migration; adapter unchanged, no migration here.
No other deviations, dependencies, production writes or commits; review fixes complete.

### 2026-12-07 — step 4c: daily wallet scoring
Built validated config, candidate pool, screening, classes/ranks, followed/control sets, batch resume, durable roles, persistence, publication and 01:00 UTC units.
Checks: 359 offline tests pass; ruff clean; fresh tmp-root validate (11 migrations) and empty-pool score CLI pass; synthetic full scoring produces both ranks within budget.
Added 14 scoring tests, including recorded MockTransport, lock separation, crash recovery, role TTL, point-in-time, ranking and budget regressions; updated schema/stub tests.
Schema deviation: recorded trips collide at one millisecond, so the trip key includes the opening fill/leg identifier; no trips are discarded.
Clarifications: 30 UTC calendar dates including partial today; hedger tolerance uses gross notional; missing initial/daily marks withhold Quality; historical scoring requires stored snapshots.
Budget uses observed fill buckets and actual venue counts; controls can be suspended while retaining monthly membership; pins retained with explicit over-budget warnings and shared admission still enforced.
No new dependencies, live calls, production writes, commits or soak started; scratch roots removed. Reviewer performs the live scoring smoke check.
Review fix 4a/4c: rebuilt populated wallet_activity atomically; added migration cutoff and original-error preservation; 13 regressions cover every populated migration and 0009 upgrade/schema parity; full offline suite 372 passed (600 s timeout), ruff clean, tmp-root validate/scoring smoke preserved 398,509 synthetic rows; no deviations, production writes or dependencies; scratch roots removed.

2026-12-07 — step 4c cost follow-up: built early screens/cooldown, hourly funding estimates, rolling priority cap (120,000 weight), cost logs/notes; fixed tick rollback assertion. Checks: 423 offline tests pass (600s timeout), Ruff clean; 10 added cases cover screening, funding, priority/caps and logging. Expected cost: at most 120 weight/screen; synthetic full-page screen average 120 and small scored-wallet average 83 (20 fills, one venue, new role); live averages now logged. Deviation: named userFunding fallback also covers missing prices/position history to avoid fabricated PnL. No dependencies or production writes; scratch directories removed; changes uncommitted.

### 2026-12-07 — step 4d: wallet following and consensus
Built bounded tick following, hourly fills sweep, immutable print observation times, consensus/flow/liquidation artifacts and followed/control events; migration 0013.
Added shared realtime/hourly/bulk admission reserves, per-part budget logs and wallets budget-report; score/backfill use bulk.
Checks: 441 offline tests pass (18 new following/budget cases), Ruff clean, whitespace clean; fresh scratch-root validate and budget-report CLI pass.
Regressions cover venue scope, seen-only fills, hourly misses, retry/deferral, first_seen_at, consensus coverage/math, bands, cohort triggers and priority starvation.
Implementation refinement: preview spool before fetching, then ingest atomically with results; first fills fetch is bounded to seven days. Copy-entry grading remains phase 5.
No dependencies, live calls, production writes, service changes or commits; no new soak. Scratch data removed; ready for reviewer and step 4e.

### 2026-12-07 — step 4d review fix: deterministic publication load test
Changed the load test to publish exactly 60 generations while two readers continuously check pages.
Synchronized initial reads and final checks preserve all existing HTTP, generation consistency and retention assertions.
Checks: load test passed three consecutive runs; full offline suite 441 passed; Ruff clean.
No new tests; strengthened the existing regression. No plan deviations or dependencies; existing step 4d work preserved.
All scratch data used .scratch/4d-fix (including TMPDIR) and was removed; changes remain uncommitted.

### 2026-12-07 — step 4e: wallet pages and panels
Built ranking/persistence/profile artifacts, four wallet routes, Home and market positioning panels, and same-origin label/pin forms in app.db.
Latest measurable week/month cohorts are selected independently; current-day Flow has no older-day fallback; addresses are shortened outside profile headers.
Checks: 451 offline tests pass (10 new cases); Ruff and scoped whitespace checks clean; generated/empty routes, 500 KB budgets and publication under load pass.
Tests cover filters, privacy, unknown-wallet 404, app.db round trips, CSRF, profile cutoff/selection, persistence and DuckDB-free web imports.
No plan deviations or dependencies; existing scorer pin reads reused. No live calls, production writes, service changes or commits; no soak started.
All scratch data used .scratch/4e with one reused pytest basetemp and was removed; ready for reviewer checks and commit.

2026-12-08 — step 4c MTM follow-up: replaced opening wallet snapshots with reconciled fill paths and hourly marks; named gaps withhold Quality and remain visible in wallet pages. Checks: 463 offline tests pass (12 added cases), Ruff and whitespace clean. Refinements: beta exposure uses the hourly path; partial final hour explicitly uses its opening mark. No dependencies or other deviations; one reused .scratch/4c-mtm root removed, no production writes, changes uncommitted.

### 2026-12-07 — step 5a: setup and cost pre-registration
Built budgeted l2Book sampler/CLI, migration 0012, S1-S8 YAML, placeholder costs, validated loaders, combined hash and changelog.
Checks: 356 offline tests pass (23 new); 65 focused/migration checks pass; ruff clean; CLI help and fingerprint match checked.
No backtest or forward outcome read; no live requests, secrets reads, production writes, dependencies or commits.
Conservative choice: all primary periods start forward on 2026-12-07 plus required history, avoiding unknown legacy availability.
S8 fixes premium as primary; HIP-3 fees conservatively double the base fee; definitions and measurement procedure documented.
Reviewer next: sample live books, verify fees, fill venue-specific null costs/provenance and update hash before testing; scratch directories removed.

### 2026-12-07 — step 5a review fix: historical eligibility
Registered historical S1, crypto S2/S3, S4-S6; separate HIP-3 S2/S3 forward specs and forward S7/S8.
Named historical_availability_assumption in every result; data-derived starts, run-now ends, hourly/5-minute S5 distinction.
Numeric thresholds unchanged; source/entry contracts, period validation, preregistration docs and changelog amended before testing outcomes.
Checks: 372 offline tests pass (timeout 600); 16 new registration cases, 26 focused tests pass; ruff clean.
No deviations, dependencies, outcome reads, backtests, network or production writes; reviewer recomputes hash at commit.
Scratch directories removed; existing step 5a work preserved and all changes uncommitted.

### 2026-12-07 — step 5a review fix: per-lookup costs
Removed the unused loader backtest flag; only an unmeasured requested cost blocks a backtest.
Updated two tests for valid measured-cost hash changes, base/HIP-3 formulas and equity/Binance refusal; corrected docs.
Checks: 372 offline tests passed (timeout 600, isolated /tmp basetemp); Ruff clean.
No plan deviations or dependencies; costs/setups YAML and CHANGELOG untouched; existing work preserved uncommitted.
Scratch directory removed; no network, production writes or services touched.

### 2026-12-07 — step 5b: setup engine and historical tests
Built S1–S8 point-in-time triggers, independent-event backtests/benchmarks, SQLite result migration and CLI; added archive comparisons and operating notes.
Checks: 401 offline tests pass (30 backtest cases); Ruff clean; frozen YAML/hash unchanged; market.duckdb SHA-256 unchanged after research reads.
Frozen v1 copy: all ten latest result/status/hash records verified; S1/S2/S6 have 26/10/7 independent events, others zero; all incubating as of 2026-12-07.
Archive reruns use current funding and UTC daily buckets; crowding and whole-history regime comparisons are recorded in docs/setup-backtests.md.
Fixed legacy unknown intervals, crypto cost mapping, UTC joins, event-level random draws, wallet persistence and registered S3/S4 exclusions.
No plan deviations, dependencies, network, production writes, configuration edits or soak started; missing premium/wallet/listing inputs remain explicit limitations.
Scratch data removed; changes uncommitted for reviewer checks and commit. Next: live-copy premium validation and later phase-5 alert/grading work.
Review fix 5b: S3 now uses point-in-time observation/listed_at age bounds; zero-event CLI/results name input coverage (including S4 candles/cash, S5 premium and S7 wallets); archives use descriptive status and computed spread comparisons. Added 6 cases and corrected the S3 regression; full offline suite 407 passed, Ruff clean; no plan deviations/dependencies, frozen configs/changelog/load test untouched, scratch removed, changes uncommitted.
Reviewer 5b: `cdash setups backtest` on a copy of the live database (2026-12-07 16:02 UTC, 9 min):
S1 26 independent events (needs 30: incubating; hit 38% vs base 42%, median -315 bp net),
S2 crypto 10 (incubating), S3 45 events FAILED its pass rule, S6 7 (incubating; 0% hit, median
-32 bp net of two-venue costs), S4/S5/S7/S8 0 events with the missing inputs named (S4: no HL
1h candles and no cash_reference yet; S5: HIP-3 premium history for only 3 instruments while
the funding backfill runs; S7/S8: forward only). Archive re-runs under the 2026-10-15 funding
definition: crowding labels and regime buckets still do not separate forward returns beyond
the archived spread (descriptive). Fixed in review: S3 listing age used no lower bound (0 events).

### 2026-12-08 — steps 5c and 5d: live setups, briefs, weekly review
`cdash setups run` logs alerts (id = setup, market, trigger time; one alert per market per horizon) and grades them at the horizon with the backtest's own endpoint windows, net of `Costs.for_backtest`; records are grouped by `setups_hash` and clustered into independent events. Migration 0003 extends alerts, alert_grades and briefs.
Tick step 4 runs S2 (HIP-3), S7 and S8 after the write on a read connection, boxed to 2 s; failures are quality events. `setups_state` artifact feeds `/setups`, Home "Live setups" (passed only) and each market's alert history.
`cdash brief` / `cdash weekly`: facts bundle (as_of, source, age, gaps) from the serving generation and app.db, `claude -p --tools ""`, 600 s; success or a failed row with the reason in app.db, markdown under `briefs/`. Weekly grades, rebuilds the universe, then builds the facts (so universe changes include that rebuild). New units: cdash-setups (:35), cdash-brief, cdash-weekly.
Tests: test_setups_live.py and test_brief.py added; frozen YAML/CHANGELOG untouched; nothing installed or started; scratch removed.

### 2026-12-07/08 — phases 4 and 5 deployed; build complete pending soaks (reviewer)

Orchestration change (KK, 2026-12-08 00:18 +08): Codex runs stopped over token use; 5c/5d
were built by one Sonnet subagent, everything else after that by the reviewer directly.
Codex runs used: 47 (at least 2.8M tokens); 7 were cut short by an app restart or the
/tmp quota and re-run. Lessons: no parallel Codex jobs; scratch on the worktree disk.

Deployed `v2` 1fea7a2 (pushed). Checks: full suite 568 passed, ruff clean; migrations
0010-0013 tested on a copy of the live database first; live: `cdash-wallet-stream` (372
markets), `cdash-wallets-score` (01:00 UTC), `cdash-setups` (:35), `cdash-brief` (08:00 SGT),
`cdash-weekly` (Sunday 15:00 SGT) installed. Live `cdash setups backtest` stored results for
every setup (S3 failed on 45 events; S1, S2, S6 incubating on 26, 10 and 7 events; S4, S5
waiting for HL 1h candles, cash_reference and HIP-3 premium history; S7, S8 forward only;
archive crowding and regime re-runs descriptive, still null). Live `cdash brief` wrote
`briefs/2026-12-07-daily.md` from the current generation (claude -p, sonnet).
Live fixes: S8 crashed on NULL at_oi_cap; a long backfill published generations stamped
with its start time, so they sorted before newer ticks (brief read a 3-hour-old
generation) — ids now never go backwards.
Open: HL funding (90 d) and 1h candle backfills still running (`logs/run-backfill.sh`);
Quality wallet ranks need hourly marks, so the first useful followed set comes after the
1h candle backfill; the brief's crypto funding block was missing (cross-section history
artifact not in that generation); `CLAUDE.md`/`README.md` still describe v1.
Next: confirm soaks; then KK decides cutover (phase 6). Nothing in v1 changed.
