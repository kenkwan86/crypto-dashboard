# Crypto Dashboard

Personal crypto and Hyperliquid analytics on the Singapore VPS (`kk-vps1`): market
snapshots every five minutes, hourly reference venues, Hyperliquid wallet tracking
for crypto and HIP-3 equity/macro perps, and a daily Claude brief. Free data only.

The app is the `cdash` Python package in `src/cdash/` (FastAPI web app plus CLI jobs).
The old Streamlit app (v1) was retired on 2026-12-08 and lives only in the git tag
`v1-final`; its parquet history stays in the git-ignored `data/` folder here.

## Running

- Dashboard: http://100.91.17.94:8501 (tailnet only), `cdash-web.service` running `cdash serve`.
- Everything scheduled is a systemd `--user` unit from `ops/systemd/`, run from this
  folder's `.venv/bin/cdash` with `CDASH_DATA=/home/kk/data/crypto-dashboard`.
  See `ops/systemd/README.md` for the schedule and install commands.
- Timers pick up new code on their next run; web changes need
  `systemctl --user restart cdash-web`. A running long job keeps its old code.

## Commands (`.venv/bin/cdash <command> --help`)

- `tick` - every Hyperliquid venue into a five-minute observation, follow ranked wallets, publish a serving generation
- `collect` - hourly Binance, Bybit, Coinalyze and Deribit reference data, plus the hourly wallet sweep
- `daily` - options chain, Hyperliquid leaderboard (~47k wallets) and reference universe
- `wallets stream` - always-on public trade stream into `wallet_activity`
- `wallets rank` - daily wallet screen and ranking (see Wallets below)
- `brief` / `weekly` - Claude brief through `claude -p` (subscription login, no API key) and the weekly review
- `backfill` - Hyperliquid history through the shared request budget; never publishes
- `setups run` - log and grade pre-registered setup alerts
- `backup` / `compact` - local DB backups and monthly retention
- `paths` / `validate` - print runtime paths, report store counts

## Data (`/home/kk/data/crypto-dashboard`)

- `market.duckdb` - market and wallet tables; migrations in `src/cdash/store/migrations/`.
- `app.db` - SQLite app state: briefs, setup results, pinned wallets.
- `serving/generations/<id>/` - immutable artifacts plus `manifest.json`; `serving/current`
  points at the newest. Web pages read only the current generation, never the databases.
  Generation ids never go backwards; history artifacts carry forward between ticks.
- `spool/`, `locks/`, `status/`, `logs/`, `briefs/`, `backups/`.
- Market writes take the database lock; readers use shared read locks.

## Wallets (Hyperliquid only)

The priority. Kept deliberately simple (`src/cdash/wallets/rank.py`, `screen.py`):
- Segment from the stream: `hl:COIN` is crypto, `hl:dex:COIN` (HIP-3) is equity and macro.
- Vaults and market makers (turnover or stream-fills ceilings) are excluded first.
- Screen: daily, the top 80 per segment by 30-day PnL (cached bots skipped) get one
  `userFillsByTime` page (7 days, fills merged by time; cached 3 days). A full page gets a
  second, 24h page for the rate (HL keeps only the latest 10,000 fills). It measures orders
  per active day (distinct order ids, a TWAP counts once; stream "trades" are fills and
  overstate activity), taker share, and win rate, profit factor and average win/loss on
  closing orders net of fees.
- Style: bot (> 300 orders/day, listed separately, never followed), active (30-300), swing.
- Ranked and followed: swing/active, all-time PnL > 0, >= 10 closing orders in 7 days,
  ordered by 30-day PnL. Equity and macro also needs >= 20% of 7-day stream volume in
  HIP-3 or >= $250k there. Top 30 per segment, plus pinned wallets, are followed. Followed
  wallets get a cached (30-day) `userRole` check: vaults are excluded, sub-accounts show
  their master. Unranked wallets carry `screen_note` saying why.
- Flow (`aggregate.stream_flow`) is net buying and selling by the top 100 ranked wallets per market;
  the Flow page also rolls followed-wallet prints of the last 4h into one row per wallet,
  market and side, with the wallet's PnL on that position now.
- Consensus shows the dominant side's size-weighted entry and PnL (+ = in profit); 1h/24h
  changes use wallets observed at both times and show when they hold >= 80% of the market.
- Market pages list each followed wallet's position (entry, PnL on entry cost, leverage,
  liquidation distance); market tables carry followed-wallet net and long/short counts;
  liquidation clusters say which side liquidates and at what price.
- The Quality scorer (`wallets/score.py`, control cohorts, S7) is parked. Do not revive
  it, or add other venues, unless asked.

## Gotchas

- Hyperliquid request budget: 800 weight per minute, shared through `ops/budget.py` with
  realtime, hourly and bulk priorities. Wallet following is time-boxed so tick stays under
  its 240-second deadline and collect under its 15-minute limit.
- Binance, Bybit and Deribit block US IPs; collection only works from the VPS.
- Secrets live in `~/.config/crypto-dashboard/secrets.env`, loaded explicitly by
  entry points (`settings.load_secrets`). Never put keys in unit files.
- Check page formatting in the browser after web changes, not only tests. Static assets
  are cache-busted by content hash.

## Tests

```sh
TMPDIR=$PWD/.scratch .venv/bin/python -m pytest tests_v2 -q -p no:cacheprovider --basetemp=.scratch/run; rm -rf .scratch
.venv/bin/ruff check -q src tests_v2
```

`/tmp` has a small quota, so tests use `.scratch/`. All tests are offline with fixtures.

## Docs

- `docs/V2-BUILD-LOG.md` - how the app was built, phase by phase
- `docs/hl-api-facts.md` - verified Hyperliquid API behaviour
- `docs/setup-preregistration.md`, `docs/setup-backtests.md`, `docs/signals.md` - setup research
- `specs/2026-12-07-v2-rebuild-plan.md` - the original plan (wallet scope since narrowed, see above)
