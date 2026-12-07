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
