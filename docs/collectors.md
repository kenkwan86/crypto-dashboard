# Collectors

The hybrid collector keeps free Binance, Bybit, Hyperliquid, Coinalyze and Deribit
data in parquet. Cloud and local writers retain separate yearly files. The full
exchange set depends on network reachability; a reachable feed does not establish
coverage for every coin.

Entry points are `python -m collectors.hourly`, `python -m collectors.universe`
and the modules in `collectors/backfill/`. The hourly, universe and backfill entry points explicitly call
`load_environment()` to support existing local configuration. Importing helpers,
analytics, tests or the dashboard does not read the environment file.

## Writes and collection

`append_parquet()` adds `ingested_at` and `writer` to new observations, deduplicates
within its writer file, and atomically replaces via a temporary file. Readers
reconcile complete rows across writers. These changes do not rewrite historical
files. Do not run two simultaneous jobs using the same writer tag.

Funding rows carry `kind`: `settled` (sweeps and Binance backfills, a venue's
settlement history) or `live` (the hourly point sample of the current rate).
When both land on one key, `collectors.common.dedupe_rows()` keeps the settled row
whatever the write order. `collect_funding()` calls `fetch_funding_rates` once per
venue and reuses that response for the funding-interval lookup.

OHLCV refreshes the last 48 closed hours per coin, excluding candles by timestamp.
Funding catch-up checks each coin's freshness instead of the exchange-wide maximum.
Binance OI additionally repairs incomplete recent hourly coverage. Sweeps share a
600-second budget; funding pagination checks the deadline between requests.
The available history endpoints still limit what can be recovered.

Options are fetched when either BTC or ETH lacks a snapshot today, or `--daily`
is passed. Chain `ts` is actual capture time; `snapshot_day` is the partition day.
Repeated forced snapshots can add a new observation rather than overwrite a
midnight-labelled record. Daily collection freshness and actual observation age
are separate concepts. Historical midnight labels remain unchanged.

Each hourly run writes non-sensitive counts and per-source coverage to
`data/collection_health/latest-<writer>.json`. Partial coverage is degraded;
zero added rows can be an idempotent result if existing data remains healthy.
A failure string is never counted as a positive number of rows.

Coinalyze liquidations store complete hours only. `collect_coinalyze` drops any
point at or after the current hour and writes a zero row (`long_usd` and `short_usd`
0.0, interval `1h`) for every whole hour in the 24-hour window without a point, for
each market that returned a `history` list (an empty list is valid). A market whose
`history` is missing or not a list gets no fill and one printed warning; markets
absent from the response get no rows. Without this, a coin with no liquidations
looked stale in coverage and quiet days fell below the 20-row rule in
`daily_liquidations()`. Older gaps are not refilled.

## Universe

`collectors.universe` maintains the current top-50 crypto perpetual universe and
records membership changes in immutable `data/universe_history/*.parquet`
snapshots. Hourly startup also records the observed current membership when it
changes. Effective timestamps are never backdated. Analytics applies recorded
membership from when it was known; earlier membership is explicitly unknown.

`tools/run_universe.sh` runs under `crypto-dashboard-universe.timer` on the first
of each month at 00:37 UTC. It loads secrets like the hourly wrapper and shares
`logs/.collect.lock` with collection and briefing (30-minute wait, exit 75 if busy).
The collector rejects fewer than 40 rows or missing required columns, writes a
temporary parquet then replaces the current file, and prints added/removed bases.
Before replacement it saves the previous file to
`data/universe-history/<UTC rebuild date>.parquet`; repeated runs that day retain
the first backup. These backups do not imply a historical effective date; the
separate `universe_history` observations retain their existing meaning.
`logs/universe.log` records output; atomic `logs/universe-status.json` records
attempt/success times, ok, candidate row count (null if unavailable), and published
membership additions/removals. Failed attempts retain the last success time.
A lock timeout only logs the skip and leaves the last rebuild status unchanged.
Use the wrapper for manual rebuilds too, so they respect the shared lock.

## Backfills and operation

Binance Vision supplies candles/funding/metrics; Coinalyze provides aggregated
OI/liquidations; Deribit provides DVOL. Only one Vision backfill may run at a time
because it shares a manifest. Historical funding intervals reconstructed by older
migration scripts remain uncertain; this update does not relabel them.

Tests and UI verification do not invoke collectors or load credentials.

## Hourly job and sync status

`tools/run_hourly.sh` runs hourly on the VPS from the systemd --user timer
`crypto-dashboard-collect` (:07 each hour). It loads
`~/.config/crypto-dashboard/secrets.env`, sets `DATA_WRITER_TAG=vps`, takes
`logs/.collect.lock` (shared with the weekly briefing), runs the collector and, on
success, `python -m collectors.prune`. Data stays local: `data/` is git-ignored and
nothing is committed. Each run writes `logs/sync-status.json` (`last_attempt_utc`,
`last_success_utc`, `ok`, `error`); the dashboard reads it through
`collectors.run_status.sync_warning`. Exit 0 ok, 1 collector failed, 75 lock busy.
The earlier GitHub Actions cloud collector and Windows Task Scheduler job are retired.

## Hyperliquid markets (`hl_markets`)

`python -m collectors.hl_markets` runs after the main hourly collector and atomically writes
`logs/hl-status.json` with attempt/success times, snapshot counts and failed venues, and
leaderboard outcome; failed runs retain the last successful snapshot time. A leaderboard
failure alone is partial success, while no snapshot venue answering still exits with failure.

## Wallet activity stream

Run `.venv/bin/python -m collectors.wallet_stream` from the repository root.
This independent public-data service does not load environment files or need keys.
The user unit is `ops/systemd/crypto-dashboard-wallet-stream.service`; the reviewer
installs it. It does not change the hourly collector or its schedule.

One websocket subscribes to all non-delisted HIP-3 markets, including markets with
no recent volume, and the top 30 main-venue markets by open interest times mark
price. The market list refreshes hourly, with subscription additions and removals
on the existing connection. Failed refreshes keep the previous list, report an
error and retry after 120 seconds. Socket failures reconnect with a 5–120 second
exponential delay; ping/pong detects dead connections.

Both buyer and seller are aggregated per UTC trade minute, lower-case address,
instrument and side. Every 60 seconds and on SIGTERM/SIGINT, nonempty batches go to
`data/wallets/activity/<UTC flush date>/<yyyymmddTHHMMSS>-<6 hex>.parquet`.
The six columns are `ts` (UTC timestamp), `address`, `instrument`, `side` (strings),
`notional_usd` (float64) and `trades` (int64). Each batch is written to `.parquet.tmp`,
fsynced, renamed and followed by a directory fsync. Readers must ignore `.tmp`
files and all files whose names start with `_`. Multiple batches may contain the
same aggregation key and should be summed;
future spool ingest must track batch IDs to avoid ingesting a batch twice.

`logs/wallet-stream-status.json` is atomically updated after every flush, including
empty flushes, and on source errors. It contains `last_flush_utc`, `last_batch_rows`,
`connected`, `markets` (subscription count), `reconnects_total`,
`skipped_trades_total` and `last_error`
(the most recent error, retained after recovery). The unit appends output to
`logs/wallet-stream.log`. A flush timestamp is a heartbeat, not proof of new trades.

Malformed trades are skipped and counted, with at most one warning per minute.
Their trade IDs are remembered so replays do not retry them. Failed batch writes
retain buffered rows and retry at the next 60-second flush; a final shutdown flush
can still raise. If the status file cannot be written, the error remains in memory
and is logged.

The 500,000-entry recent `(coin, tid)` cache survives reconnects and flushes.
After successful batch writes, `data/wallets/activity/_state.json` records each
coin's largest written trade time in milliseconds and the IDs at that exact time
(`coin -> {"time": milliseconds, "tids": [...]}`). This file uses the status
file's atomic replace and file/directory fsync pattern. On restart, older trades
and recorded IDs at the mark are skipped without counting them as malformed;
new IDs at the same millisecond remain eligible. Buffered trades do not advance
these marks. Missing or unreadable state starts with no marks and logs one warning.
State write failures are reported and retried on the next flush without writing
the batch again. A crash between the batch and state writes can still replay that
batch; late trades older than a persisted mark are skipped by this policy.
Abrupt process death can lose the unflushed minute. Disconnected intervals are not filled
with invented trades; this stream cannot guarantee recovery of every missed trade.
Run one instance only. Live subscription capacity and the 24-hour soak remain
operational checks; the tests use only synthetic data and mocked connections.

## v2 hourly and daily port (step 2a)

`cdash universe` records the reference crypto membership. It combines Binance
USD-M crypto volume with the latest Hyperliquid main snapshots available at the
supplied UTC cutoff, selects 50 bases and adds the main venue's top 30 OI bases
listed by Binance or Bybit. Stablecoins are excluded. Run `cdash tick` first;
missing Hyperliquid snapshots or a failed reference listing prevents a rebuild
and preserves the previous membership. Membership volume is the combined base
volume; OI is the instrument's latest stored OI when available. A missing value
stays NULL. Native venue ids and legacy symbols remain separate from normalized bases.

`cdash collect` reads the latest membership as of its start time and fetches
Binance/Bybit funding and OI, Binance closed candles and Coinalyze hourly data.
Funding sweeps repair missing or >90-minute-old per-symbol observations over
48 hours; Binance OI also repairs fewer than 47 distinct recent hours. Both
sweeps share a 600-second deadline. Funding intervals remain per symbol and
settled rows win over unknown legacy kinds and live rows, in either write order.
Coinalyze keeps v1's 20-symbol batches and 1.6-second pacing, and backs off on 429.
Its valid-history quiet-hour fill is named `coinalyze:valid_history_zero_fill`;
absent or malformed histories produce quality events and no filled rows.
For liquidations, a missing market history is a warning; collection degrades only
if a base has no market with valid history, or a request fails. Empty history lists
remain valid quiet-market observations. Other source failures still degrade the run.
Both ccxt clients load linear markets only, excluding spot, inverse and options.

The Hyperliquid tick also stores hourly live funding for every market on every
venue, including premium and the native one-hour interval. Only ticks in UTC
minutes 0–4 write these rows; the first stored sample wins, including on retries.
Later ticks leave a missed opening sample as a hole. Funding provenance is
`hyperliquid:metaAndAssetCtxs`, with writer `cdash`.
Missing `COINALYZE_API_KEY` degrades collection without stopping other sources.
Only the CLI explicitly calls `cdash.settings.load_secrets()`; imports and tests
never read the user's secrets file.

`cdash daily` captures BTC/ETH Deribit chains at actual response capture time,
retains the snapshot day and original expiry label, fetches hourly DVOL, fetches
the Hyperliquid leaderboard (20 shared budget weight per GET, including retries)
and checks the universe. Leaderboard dates use the supplied UTC run date.
Wallet fills, HUD closes and Tradytics remain explicit later-phase hooks.

Both jobs fetch before taking the database write lock, wait up to five minutes
for that lock, write keyed batches with `writer=cdash` and ingestion timestamps,
and call the tick publisher. Exit codes are 0 success, 3 partial, 1 failure,
and 75 busy. Runs and quality events are stored in DuckDB; status files also
record database-lock failures. No response bodies are archived or logged.
For Coinalyze multi-response parse failures, the fingerprint hashes the ordered
response hashes and the byte count sums those responses. History serving
artifacts remain phase 3 work. Unit files schedule collect at :22 and daily at
00:20 UTC; installation is a separate reviewer operation.

Offline step check: `.venv/bin/python -m pytest -q tests_v2/test_v1_sources.py tests_v2/test_units.py`.
Then run `.venv/bin/python -m pytest -q` and `.venv/bin/ruff check .`.
For a fresh schema check: `CDASH_DATA=$(mktemp -d /tmp/cdash-step2a-XXXXXX) .venv/bin/cdash validate`.
Live fetch checks require reviewer network access and an explicitly chosen scratch root.

### v1 test disposition

| v1 test file | Step 2a port | Deferred or inapplicable |
|---|---|---|
| `test_contracts.py` | Native provenance/idempotence, complete funding rows, per-symbol catch-up, actual options capture time, interval keys and failed/partial runs | Loader deduplication/import provenance belongs to 2b/2c; analytics, freshness, signal and briefing tests belong to 2c. Parquet writer file mechanics do not apply to DuckDB. |
| `test_minor_fixes.py` | Settled/live precedence in both orders, newer settled replacement, live-only and legacy unknown kind; one rates request per venue | Cross-writer loading belongs to 2b/2c; latest spread belongs to 2c. |
| `test_liquidation_fill.py` | Valid sparse/empty histories, current-hour exclusion, absent/malformed holes, multiple markets per base | Coverage health and daily aggregation belong to 2c; storage interval separation is checked here. |
| `test_funding_daily.py` | Native per-symbol interval storage supports its inputs | All daily settlement-mean, normalization, duplicate-loader and eligibility assertions belong to 2c; no collector cases in this file. |
| `test_staleness.py` | Per-symbol collection/sweep cutoff is tested separately | All five existing cases concern completed-day analytics eligibility and belong to 2c. |

Additional offline cases cover ccxt OI conversion, pagination and shared sweep
deadlines, Coinalyze pacing/retries, universe ranking and timestamp cutoffs,
leaderboard budget/retries, migration preservation, CLI secret-loading boundaries,
job locks and the two unit schedules. Fixtures are synthetic, not live recordings.

### v2 read-only v1 import (step 2b)

`cdash import v1 --source /path/to/v1/data` imports the six legacy market tables,
current universe identities, both universe history directories, phase 0 snapshots
and leaderboard, and phase 0b activity batches. The default source is
`/home/kk/code/crypto-dashboard/data`; use a frozen copy for analytic parity.
Set `CDASH_DATA` to a separate temporary directory for verification. `--dry-run`
reports counts without changing either store. No source file is written, removed,
renamed or locked, including successfully imported activity batches.

Market reconciliation uses v1 keys and its complete-row ordering: funding kind
(settled, unknown, live), ingestion time, filename, then row number. Files are
reconciled together before each observation-year write, even if a row was stored
in a differently named year file. Native `writer='cdash'` rows win; older imports
can be refreshed. Instruments already in v2 are retained. Reports distinguish new
inserts, updates, native conflicts and already ingested activity batches.

When legacy OI and phase-0 snapshots overlap, legacy `open_interest.oi_usd`
has priority in either import order; phase 0 fills missing snapshot fields.
The same rule gives legacy funding priority over phase-0 funding on a shared key.
Other cross-family columns keep existing non-NULL values and fill only holes.
Migration 0004 keeps the first `import_source` and records additional paths in
`merged_sources`. Reimports refresh their own family's values while preserving
legacy OI/funding priority and native rows. Provenance metadata stays with the
first source; the `source` field for OI/funding identifies the preferred series.

Original writer and ingestion time are retained; absent writer falls back to the
filename tag, or NULL for untagged legacy files. Import paths are relative and
prefixed `v1:`. Hyperliquid coin mapping uses `universe.parquet`, falling back to
the legacy symbol; Binance/Bybit use the universe exchange symbol or the legacy
symbol plus USDT. Both the instrument's legacy and venue identities are retained.
History with `effective_at` keeps it; backups without it use the filename date as
an observation of the previous membership, not a claimed inception date. The
current universe file supplies identities only, without inventing a membership date.

Each activity batch sums both sides by UTC date, address and instrument. Its
`v1-activity:<date>/<file>` marker commits with the aggregate, so retries cannot
count it twice. Underscore files/directories, temporary files, wallet research
outputs, collection health and analytics caches are excluded. Each write batch
releases the database lock; reconciliation holds no writer lock. Failures produce
quality events and a failed run, with a nonzero command exit; committed batches
remain available and safe to retry. This step does not publish serving artifacts.

### v2 HUD closes and Hyperliquid history (step 2e)

`cdash daily` reads the HUD SQLite pointer with `mode=ro`, joins `current_generation`
to `generation_catalog`, and reads the selected generation's `instrument_closes.parquet`.
With no pointer, the named `legacy-flat` adapter reads that exact artifact under `serving/`;
it does not reinterpret `price_history.parquet` or choose a generation by modification time.
An unreadable store or missing artifact records a quality event. The inspected HUD has
generation close artifacts; its control database was inaccessible to the executor.
`config/cash_reference.yaml` selects one preferred HUD symbol per configured underlying.
Raw SPX levels are preferred over ETF proxies; equity aliases include the HUD's `EQ:` prefix.
Source labels include layout, symbol and upstream source; `hud_generation_id` retains the
pointer identity. Only prior-date closes are imported. Missing overlays are listed in a
coverage quality event; no prices are guessed or filled.

After `cdash tick` has discovered main-venue instruments, run:

- `.venv/bin/cdash backfill hl-funding --days 30 --coins BTC --coins xyz:NVDA`
- `.venv/bin/cdash backfill hl-candles --interval 1d`
- `.venv/bin/cdash backfill hl-candles --interval 1h --coins xyz:SP500`

Omit `--coins` for stored HL instruments plus configured HIP-3 instruments. Funding without
`--days` requests all reachable history; retries start at the newest stored settled timestamp,
including that boundary for deduplication. Daily candles page backward in 5,000-open windows;
hourly candles request the newest 5,000 completed hours. Empty older windows end candle
history. Discovery timestamps are not treated as exchange listing dates. Requests use the
shared budget and 429 handling. Writes commit per coin, including successful pages before a
later failure; errors are recorded and other coins continue. All native history uses writer
`cdash`. These commands use the configured v2 root; offline tests use temporary roots only.

### v2 wallet stream and spool (step 4a)

`cdash wallets stream` ports the phase 0b aggregation, replay high-water marks,
reconnects and SIGTERM flush. It reads the serving generation's `latest_snapshots`
for listed HIP-3 markets and the top 30 main markets by USD OI. With no valid
generation, it names an HTTP fallback in `status/wallet-stream.json` and fetches
through the shared Hyperliquid budget and 429 backoff. It never opens DuckDB.

Minute/address/instrument/side aggregates are fsynced and renamed from
`spool/wallet_trades/<batch-id>.parquet.tmp` to `.parquet`; no raw trades are kept.
Tick ingests complete batches, sums daily activity, discovers wallets, and records
batch ids in the same transaction. Only committed files are deleted. `wallet_seen`
is replaced each tick with addresses from newly ingested batches, including delayed
trades, for step 4d. Wallet discovery keeps the existing `first_seen_at` and
`last_seen_at` column names and preserves an existing discovery source.
Migration 0010 normalizes activity instrument ids to `hl:<coin>`; the v1 importer
uses that key too. Unknown side totals in historical imports remain NULL rather
than claiming zero; newly streamed rows have both side totals and trade bounds.

The stream unit runs alongside v1 (one additional public websocket connection).
Install/start and live soak remain reviewer operations; no service is started by tests.

### Wallet marked PnL (step 4c follow-up)

Scoring reconstructs each coin's signed position from its first in-window fill's
`startPosition`, applies fills in `(time, tid)` order, and checks each start and the
final clearinghouseState size (relative tolerance 1e-8 with a one-unit floor).
A coin with no fills uses its current size throughout the window. Stored opening
wallet snapshots are no longer required. The underwater flag still uses current
clearinghouseState unrealized PnL.

Each coin uses one complete hourly price series: exact-hour Hyperliquid
`market_snapshots` marks (including tick and v1 imports), or, as a named fallback,
HL 1h candle closes at the candle's end hour. The sources are recorded in score
metrics and the visible coverage note. Series are never spliced or forward-filled.
Only observations at or before `now` are eligible; the partial final hour uses
its opening hourly mark, named by `mark_as_of`.

Hourly trading PnL is post-fill inventory times the next mark change, plus signed
fill size times (hourly mark minus fill price), less fees. Funding is added, and
changes are summed into UTC days, padded with zero only when inactive. The daily
realized component retains closedPnl less fees; the remainder is delta unrealized.
Average gross exposure for beta now uses the same hourly position path and marks.
Missing required marks or position inconsistencies leave holes in the daily curve,
write named quality events, and withhold Quality ranking. A complete series can
rank on its first scoring run; following and S7 remain strictly after scoring.
