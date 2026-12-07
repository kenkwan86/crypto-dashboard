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
