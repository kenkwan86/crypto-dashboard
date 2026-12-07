# Crypto Dashboard v2: rebuild plan

Date: 2026-12-07. Status: final, reviewed (see section 13). Built so far: phase 0 (data that
cannot be backfilled) and the wallet research prototype (section 7.6). The rest is a plan.

This plan rebuilds the crypto dashboard on the Market Drivers HUD's architecture and
re-aims it at how leveraged trading works at the end of 2026: perpetuals, mostly on
Hyperliquid, on crypto majors and increasingly on tokenized equities, indices and
commodities. Positioning, funding and liquidations stay at the centre. The plan adds a
second pillar: finding the most skilled Hyperliquid wallets, in crypto and in equity perps,
and following what they hold and trade.

## 1. Summary

- **Front end:** the same stack and look as the HUD. FastAPI renders Jinja templates. HTMX
  handles partial refreshes. Plotly draws interactive charts and the HUD's `charts.js`
  draws small SVG ones. Both use the HUD's `app.css` tokens. There is no React and no
  JavaScript build step. Streamlit is retired.
- **Back end:** the HUD's pattern. One DuckDB store has a single writer (the collect job).
  The collect job publishes an immutable serving snapshot, and the web app reads only
  that snapshot. Jobs run as systemd user timers. Data lives in
  `/home/kk/data/crypto-dashboard/`, not in the repo.
- **Scope shift:** the universe changes from "Binance's top 50 coins" to "what is traded
  on perps now". That means Hyperliquid's main venue plus its builder-deployed (HIP-3)
  venues, with Binance and Bybit kept as the reference for crypto majors. Equity, index and
  commodity perps become first-class instruments.
- **Effectiveness:** the September research found the daily z-score labels do not predict
  returns (`docs/signals.md`). Those numbers are archived under the pre-2026-10-15 funding
  definition and were never re-run, so phase 5 re-tests them before relying on that result. v2 replaces "descriptive z-scores" with a small set of
  setups. Each setup has a stated hypothesis, horizon and falsifier. Every alert is logged
  and graded on a track-record page, as the HUD's `/track` does for narratives.
- **Urgent, before any rebuild:** Hyperliquid has no open-interest history endpoint. OI for
  the equity perps exists only from the day we start collecting it. Phase 0 (done
  2026-12-07) adds hourly snapshots of every Hyperliquid market on all 11 venues, and a
  daily leaderboard snapshot, to the current collector.
- **Wallet intelligence (section 7), a main pillar:** rebuild Tradytics' stock-perp wallet product from
  Hyperliquid's public data, for crypto and equity perps. That means finding wallets that
  win consistently, separating them from market makers, bots and hedgers, following their
  positions and prints, and testing whether following them pays. It has its own jobs,
  tables and pages, a home-page panel, a setup (S7) and a phase (4). A working prototype is
  in `research/wallets/`.

## 2. Evidence: what the market looks like now

Measured live from Hyperliquid's public API on 2026-12-07 at about 05:50 UTC
(`perpDexs`, `metaAndAssetCtxs` for every venue):

| Hyperliquid venue | Markets | Open interest | 24h volume |
|---|---|---|---|
| main (crypto) | 235 | $6.04B | $6.76B |
| xyz (trade.xyz, HIP-3) | 153 | $3.84B | $1.80B |
| io (EntropyIO, HIP-3) | 27 | $0.08B | $0.03B |
| 8 other HIP-3 venues | 0 to 41 each | about $0.01B combined | under $0.01B |

- **Share of OI:** trade.xyz holds about 39% of all Hyperliquid open interest.
- **Largest non-crypto markets by OI:** SP500 ($495M), ANT/Anthropic pre-IPO ($440M), XYZ100
  ($330M), NVDA ($297M), GOLD ($236M), GOOGL ($198M), SK Hynix ($164M), MU ($157M), WTI
  and Brent oil ($126M and $115M), SPCX/SpaceX ($108M), AAPL ($103M).
- **Largest crypto markets by OI:** BTC ($2.34B), HYPE ($1.18B), ETH ($1.16B), SOL
  ($274M), ZEC ($217M). HYPE and ZEC rank far higher here than in a Binance-volume universe.
- **Smart-money flow data:** Tradytics (KK's existing key) reports daily stock-perp flow from
  profitable traders: value bought and sold, and wallet count, per market. On 2026-12-06
  the top names were NDX, SPX, NVDA, ANT and SK Hynix. Live wallet positioning and wallet
  profiles need Tradytics Pro.
- **Wallets are public.** Every Hyperliquid trade names both wallets, and each wallet's
  fills, funding and open positions can be read per venue. In 25 minutes on Sunday
  2026-12-07 the HIP-3 trade stream showed 2,491 distinct wallets. The public leaderboard
  lists 47,687 wallets with 30-day PnL, but only 17% of those HIP-3 traders were on it.
- **What history can be fetched:**
  - **Funding:** hourly funding history works for HIP-3 markets (`fundingHistory`,
    `xyz:NVDA`: 168 rows in 7 days, with the premium).
  - **Candles:** daily candles go back to listing (`xyz:SP500` from 2026-03-18). Requests
    are capped at 5,000 candles each.
  - **Leaderboard:** the public leaderboard (`stats-data.hyperliquid.xyz`) answers.
  - **Open interest:** there is no OI history endpoint on any venue.
- **Funding on equity perps behaves differently.** Many xyz markets showed exactly
  +0.0006%/h, apparently a floor or baseline rate rather than a crowding signal. Funding
  z-scores must be judged per asset class, and a "pinned at baseline" state must be
  detected and shown as such, not read as neutral.

The current dashboard sees none of the HIP-3 markets. For Hyperliquid it collects only
the main venue, and only for coins in Binance's top 50.

### 2.1 What no longer applies

| Current assumption | Why it no longer fits | v2 |
|---|---|---|
| Universe = top 50 Binance USDT perps by volume, rebuilt by hand (last 2026-09-11) | Hyperliquid OI ranks differ (HYPE, ZEC); a large share of OI is non-crypto; the manual rebuild never ran | Universe from OI and volume across venues, rebuilt weekly by a job, membership history kept |
| 8h funding is the canonical clock | Hyperliquid funds hourly and most active trading is there | Store at the venue's native interval; display per hour and annualised; 8h only for Binance comparisons |
| Crypto only | Equity, index, commodity and pre-IPO perps are about 39% of Hyperliquid OI | Asset class on every instrument; cash-market reference for non-crypto |
| Daily crowding quadrant and regime score as trade signals | Falsified (null) in `docs/signals.md` | Kept as context panels. Signals move to tested setups (section 6) |
| Liquidations only as Coinalyze daily and hourly aggregates | Coinalyze does not cover HIP-3 equity perps | Coinalyze kept for crypto. HIP-3 liquidations are an open question (section 10) |
| Options = Deribit BTC/ETH chain snapshot | Still the main crypto options venue, but only for BTC and ETH | Keep, as one panel, not a pillar |
| Weekly briefing | Perps move hourly; a weekly note is stale by Tuesday | Daily brief, plus a weekly review that grades the setups |
| Streamlit app, parquet in the repo folder, GitHub and Windows PC collectors | Retired on 2026-12-07 or replaced by the HUD's stack | v2 stack (section 4) |

Industry changes not measured above, such as other perp DEXs (Lighter, Aster and others)
and new CEX equity-perp listings, are unverified here. Phase 1 checks each candidate
venue's API and size before adding it. A venue joins only if it adds coverage that
Hyperliquid, Binance and Bybit do not.

## 3. What the dashboard answers

Each morning, and on demand intraday:

1. **Where is leverage, and is it building or unwinding?** OI level and change by asset class
   and market. Funding and premium. Who is paying whom.
2. **Where is it fragile?** Crowded funding with rising OI, OI build without price movement,
   recent liquidation cascades and whether they finished.
3. **What is different from the cash market?** For equity, index and commodity perps: the
   premium to the underlying when cash is open, and the move while cash is closed (nights,
   weekends, holidays).
4. **Which wallets are actually good, and what are they doing now?** A ranked list of
   consistently profitable directional wallets per segment (crypto, equity and macro). For
   each: open positions, entries, liquidation prices and new prints. Their combined net
   positioning per market, and how it changed in the last hour and day.
5. **Which setups are live, and how have they done before?** Every setup with its record.

## 4. Architecture (borrowed from the HUD)

### 4.1 Stack

| Layer | HUD | Crypto v2 |
|---|---|---|
| Language and packaging | Python 3.12, uv, `pyproject.toml`, `uv.lock` | Python 3.13 (v1's pins are verified on it), uv, `pyproject.toml`, `uv.lock` |
| Location | separate repo | git worktree `/home/kk/code/crypto-dashboard-v2` on branch `v2`, with its own `.venv`. The v1 folder `/home/kk/code/crypto-dashboard` stays on `main` until cutover (rule 1) |
| CLI | Typer (`mdhud collect`, `read`, `daily`, `serve`, `validate`) | `cdash tick` (5-minute), `collect` (hourly), `daily`, `weekly`, `setups` (hourly evaluation and grading), `brief`, `wallets stream / score`, `universe`, `serve`, `backfill`, `import`, `validate`, `backup`, `compact` |
| Store | `market.duckdb`, single writer, numbered SQL migrations | `market.duckdb`, one writer at a time (4.2), numbered SQL migrations |
| App state | `app.db` (SQLite, WAL) | `app.db` (SQLite, WAL): `alerts`, `alert_grades`, `briefs`, `notes`, `wallet_labels`, `pinned_wallets`. The only store the web app writes |
| Serving | Immutable generations, pointer in a SQLite control store | Immutable generations, pointer as an atomically swapped symlink; no catalogue database (4.3) |
| Web | FastAPI, Jinja, HTMX, Plotly (served from the installed package), `charts.js`, `app.css` tokens | Same files copied with their licence headers, including every CSS variable `plotly-charts.js` uses (`--line`, `--line-2`, `--dim`, `--mut`, `--mono`, `--panel-2`, `--fg`); no Streamlit |
| LLM | `claude -p` / Anthropic SDK in the `read` job | `claude -p` with the machine login (works today), only in `cdash brief` |
| Ops | systemd user units in `ops/systemd/`, one operation lock, health page | Same, plus a shared Hyperliquid request budget (4.5) |
| Tests | pytest, offline, keys removed by an autouse fixture, socket guard | Same; port the 59 current tests where the code survives |

### 4.2 Data flow

```
sources (Hyperliquid REST, Binance/Bybit via ccxt, Coinalyze, Deribit,
         Tradytics (optional), HUD daily closes)    Hyperliquid trade websocket
   │  fetched OUTSIDE the write lock                    │ cdash wallets stream (always on)
   │  parse, validate                                   ▼
   │                                spool/wallet_trades/<batch-id>.parquet
   │                                (written as .tmp, then renamed; immutable)
   ▼  short locked write: upsert + spool ingest          │
/home/kk/data/crypto-dashboard/market.duckdb  ◄─────────┘
   │     instruments, snapshots, funding, OI, candles, liquidations, options,
   │     wallets, wallet scores, fills, funding, positions, prints, quality events
   ▼  publish (inside the same short lock)
serving/generations/<id>/  →  serving/current (symlink, swapped atomically)
   │
   ├──► cdash setups (hourly, plus fast checks in the tick): evaluates and grades
   │    setups, reading market.duckdb read-only; writes app.db
   ├──► cdash brief (08:00 SGT): LLM brief from serving + app.db; writes app.db
   ▼
web app (FastAPI): reads serving/ and app.db only. Never imports duckdb.
```

- **No raw archive.** KK's rule is to keep only what the dashboard and briefing read, so v2
  parses in memory. A parse failure is logged as a quality event with the response's size
  and hash, not its body.
- **Short write lock.** One DuckDB write lock (`locks/db.lock`) is held only for the upsert
  and publish of a batch, seconds and never a network call. Jobs fetch first, then take
  the lock. Long jobs (`wallets score`, `backfill`, `import`) commit in batches, taking and
  releasing the lock per batch.
  - Jobs wait up to 5 minutes for the lock. Only the 5-minute tick skips (it logs a quality
    event) if it cannot get the lock within 60 seconds.
  - Each job also has its own run lock (`locks/<job>.lock`), so a slow run never overlaps
    the next run of the same job.
- **Idempotent spool.** The stream service flushes a batch every 60 seconds and on SIGTERM.
  It writes `<batch-id>.parquet.tmp`, fsyncs, then renames to `.parquet`, so readers never
  see a partial file. The ingesting job records each batch id in `spool_ingested` in the
  same DuckDB transaction as the upsert, and deletes the file afterwards. A crash between
  commit and delete is harmless: the batch is skipped next time.
- **Readers.** The web app never opens DuckDB. `cdash setups` and `cdash brief` open it
  read-only, as the HUD's `read` does.

### 4.3 Serving snapshot, simplified

The HUD's generation protocol (SQLite catalogue, rollback commands) suits a daily job. v2
publishes every 5 minutes, so it keeps the safety parts and drops the catalogue:

- **Generation id:** `<UTC yyyymmddTHHMMSS.ffffff>-<6 hex>`, never reused.
- **Contents:** a generation holds two kinds of artifact, listed in `serving/ARTIFACTS.md`
  (written in phase 3 with each file's columns and the page that reads it):
  - **Intraday** artifacts, rewritten every tick: the latest snapshot per market, the last
    48h of 5-minute series for the markets on screen, followed-wallet positions,
    consensus, recent prints, live setup state and the health summary. These are small.
  - **History** artifacts, rewritten only by the hourly, daily and score jobs: daily and
    hourly series, wallet scores, setup records. A publish that does not change them
    hard-links (`os.link`) the previous generation's files instead of copying.
- **Publish steps:** write files, fsync each, write `manifest.json` (file list, row counts,
  sizes, as-of time) and fsync it, then point a new symlink at the generation and
  `rename()` it over `serving/current`.
- **Reading:** the web app resolves `serving/current` once per request (`os.path.realpath`)
  and reads only from that directory. If the manifest is missing or a listed file is
  absent, it falls back to the newest earlier generation with a valid manifest and shows
  a "stale data" note.
- **Retention:** keep the newest 48 generations; prune older ones after each publish.

### 4.4 Data model (DuckDB)

| Table | Key | Notes |
|---|---|---|
| `instruments` | `instrument_id` (e.g. `hl:BTC`, `hl:xyz:NVDA`, `binance:BTCUSDT`, `coinalyze:BTC`) | venue, dex, base (normalised, e.g. `kPEPE` and `1000PEPE` → `PEPE` with a size multiplier), asset_class (crypto, index, equity, commodity, fx, pre_ipo, unclassified), underlying (e.g. `NVDA`), quote, listed_at, delisted_at, session calendar. Hyperliquid does not supply class, underlying or calendar, so they come from `config/instruments.yaml`. New markets default to `unclassified` and appear on the health page until classified |
| `universe_membership` | `(as_of, instrument_id)` | rank, OI, volume and the rule that admitted it; point-in-time research uses this |
| `market_snapshots` | `(instrument_id, ts)` | 5-minute: mark, oracle, mid, OI (contracts and USD), funding, premium, 24h volume, `at_oi_cap` (from `perpsAtOpenInterestCap`, if phase 1 confirms the endpoint) |
| `funding` | `(instrument_id, ts)` | funding at the venue's interval, interval_h, premium, and `kind` (settled or live, as in v1) |
| `candles` | `(instrument_id, interval, ts)` | 1h and 1d |
| `liquidations` | `(instrument_id, ts, interval)` | Coinalyze aggregates for crypto (`coinalyze:<BASE>`); venue-native where available |
| `options_dvol` | `(currency, ts)` | Deribit DVOL hourly, as v1 |
| `options_chain` | `(instrument, ts)` | daily chain snapshots, as v1, so `options_metrics` keeps parity |
| `cash_reference` | `(underlying, date)` | daily cash closes, from the HUD (contract in 10) |
| `quality_events` | `(run_id, source, ts)` | every failed or partial fetch; shown on the health page |
| `runs` | `run_id` | timings, row counts, status per stage |
| `spool_ingested` | `batch_id` | spool batches already ingested (4.2) |
| `leaderboard_daily` | `(date, address)` | account value; PnL, ROI and volume per window |
| `wallets` | `address` | class (directional, mm_hft, hedger, vault), first and last seen, discovery source. Labels live in `app.db` only |
| `wallet_activity` | `(date, address, instrument)` | notional and trade count from the trade stream (discovery) |
| `wallet_fills` | `(address, tid)` | every scored wallet: newest fills, kept 45 days |
| `wallet_funding` | `(address, ts, instrument)` | funding paid or received, kept 45 days |
| `wallet_trips` | `(address, instrument, open_ts)` | closed round trips (flat to flat), kept 1 year; the profile page's trip list |
| `wallet_daily` | `(address, date, segment)` | realized, funding and unrealized PnL, account value; kept 1 year; the equity curve |
| `wallet_scores` | `(date, address, segment)` | the section 7.3 metrics, both ranks, covered span, followed flag, control-cohort flag |
| `wallet_positions` | `(ts, address, instrument)` | size, entry, notional, unrealized PnL, leverage, liquidation price; 5-minute, thinned to hourly after 30 days |
| `prints` | `(address, print_id)` | `print_id` = `twap:<twapId>` or `oid:<oid>`. Upserted as fills arrive; `first_seen_at` (when we saw it) is never overwritten, `last_fill_ts` and size are updated. Label: open, add, trim, close or flip. Only prints of $5k or more are shown |
| `tradytics_flow` | `(date, instrument)` | optional cross-check (phase 4b) |

Funding is stored at the venue's native interval and never averaged across venues (as
today). OI uses one source per instrument through time (as today).

### 4.5 Jobs and timing

All v2 units are named `cdash-*`, run from the v2 worktree, and use the v2 data root. They
never use v1's minute (:07) or port (8501).

| Unit | When | Does |
|---|---|---|
| `cdash-tick.timer` | every 5 min | (1) Hyperliquid `metaAndAssetCtxs` for every venue; (2) ingest the spool; (3) for followed wallets: positions (only venues where they hold or traded), and fills only for wallets the stream saw trading since the last tick; (4) fast setup checks (S2, S7 and S8); (5) one publish |
| `cdash-collect.timer` | hourly at :22 | Binance/Bybit funding and OI, Coinalyze, candles, catch-up sweeps, and a fills sweep of all followed wallets (catches trades the stream missed); publish |
| `cdash-setups.timer` | hourly at :35 | evaluate all setups, log alerts, grade alerts whose horizon has passed (`app.db`) |
| `cdash-daily.timer` | 00:20 UTC | Deribit options, Hyperliquid leaderboard, universe check, HUD daily closes, daily aggregates, optional Tradytics flow; publish |
| `cdash-wallets-score.timer` | 01:00 UTC | screen new candidates, fetch fills since each wallet's last fetch, re-score, re-rank, choose the followed set and the control cohort, rank persistence; publish |
| `cdash-brief.timer` | 08:00 SGT | daily brief (`claude -p`) |
| `cdash-weekly.timer` | Sunday 15:00 SGT | weekly review (after v1's 14:30 briefing), universe rebuild |
| `cdash-backup.timer` | 03:30 UTC | `cdash backup`: DuckDB `CHECKPOINT` then copy, and SQLite backup API for `app.db`, to `backups/` (keep 7). Restic already backs up `/home/kk/data` nightly; phase 1 confirms the new root is included |
| `cdash-compact.timer` | monthly | `cdash compact`: apply retention (fills 45d, positions thinning), then rewrite the DuckDB file to reclaim space |
| `cdash-wallet-stream.service` | always | websocket trades on every HIP-3 market and the top 30 crypto markets; writes spool batches; reconnects; refreshes the market list hourly |
| `cdash-web.service` | always | `cdash serve` on 100.91.17.94:8502 until cutover; 8501 after v1's web unit is disabled |

**Hyperliquid request budget.** Hyperliquid allows 1,200 weight a minute per IP. All
`cdash` processes share one token bucket in `locks/hl-budget.json` (guarded with `flock`),
capped at 800 a minute, leaving room for v1's hourly collector. Weights (phase 1 verifies
them):
- `clearinghouseState`: 2.
- Most other info requests: 20.
- Fills, funding and trades history: extra weight per 20 items returned.

Planned use at peak:

| Use | Weight per minute |
|---|---|
| Market snapshots: 12 calls × 20 every 5 min | about 48 |
| Positions: 100 wallets × about 2 venues × 2, every 5 min | about 80 |
| Event-driven fills: up to 20 wallets × about 25, every 5 min | about 100 |
| Hourly fills sweep of 100 wallets | about 45 |
| Daily scoring, paced | up to 400 |
| **Total** | **about 670** |

The first full scoring run (hundreds of candidates) takes several hours. After that each
wallet fetches only fills since its last fetch, so the daily run is short. The scoring
pre-screen reuses its 2,000-fill response when that already spans 30 days.

## 5. Front end

### 5.1 Shell and style

These are copied from the HUD:

- `base.html`, `app.css`, `charts.js`, `plotly-charts.js` and the Plotly vendor route.
- The 232px grouped sidebar, the neutral greys with one blue accent, tabular figures, and
  the phone layout.
- The tile rule: level, change over 1h, 24h and 7d, and a trust note (source, as-of time,
  stale or partial). No number appears without its time.

### 5.2 Pages

| Group | Page | Route | Contents |
|---|---|---|---|
| Now | Home | `/` | trust strip; daily brief; live setups; leverage map; biggest OI and funding moves (1h, 24h); cascade monitor |
| Markets | Crypto | `/crypto` | majors and the crypto universe: funding, OI change, premium, cross-venue basis, liquidations |
| Markets | Equity and macro perps | `/tradfi` | index, single-stock, pre-IPO and commodity perps: OI, funding vs baseline, premium to cash, off-hours move, followed-wallet consensus (Tradytics flow as a cross-check) |
| Markets | Market detail | `/m/<instrument>` | price, OI, funding and premium history, liquidations, followed wallets' net position and recent prints, setup history, cash overlay for non-crypto |
| Positioning | Leverage | `/leverage` | OI by asset class and venue over time; OI against price divergence; build and unwind leaderboard |
| Positioning | Liquidations | `/liquidations` | cascades, flush events and their after-effects (today's `analytics/flush.py`) |
| Wallets | Top wallets | `/wallets` | quality and Tradytics-rule rankings per segment, class, metrics, covered span, rank persistence |
| Wallets | Wallet profile | `/wallet/<address>` | equity curve, trips, open positions with liquidation prices, recent prints, markets traded, KK's label |
| Wallets | Flow | `/flow` | prints feed from followed wallets (filter by market, side, open or add) and per-market flow: value bought and sold, wallets behind it |
| Wallets | Consensus | `/consensus` | per market: followed wallets' net notional, long vs short counts, 1h and 24h change, average entry against mark |
| Context | Regime | `/regime` | today's composite regime score and options panel (DVOL, term structure, RR25), labelled as context |
| Research | Setups | `/setups` | each setup's definition, live state and full graded record |
| Research | Lab | `/lab` | today's Research page (bucket tables, with their limitations) |
| System | Data health | `/health` | per-source status, failing streaks, coverage, run times, generation in use |

### 5.3 Home page, top to bottom

1. Trust strip: one chip per source and the time of the last good snapshot.
2. Daily brief: bottom line, what changed overnight, live setups and what would invalidate
   them. It uses only supplied facts and states every input's age (today's prompt rules).
3. Live setups: cards with the trigger, the time it fired, horizon, past hit rate and
   sample size.
4. Leverage map: OI by asset class (crypto majors, alts, indices, single stocks, commodities,
   pre-IPO) with 24h and 7d change; funding heat by market.
5. Followed wallets: the largest changes in followed-wallet net positioning over 24h, and the
   newest opening prints from top-ranked wallets, per segment.
6. Cascade monitor: the last 24h of liquidations against OI and price.
7. Below the fold: biggest movers by OI and funding, the off-hours move board (when cash is
   closed), and regime context.

## 6. Making it useful for trading: setups and the track record

The September research suggested that labels drawn from daily z-scores do not separate
forward returns (archived numbers; re-tested in phase 5). v2 therefore treats every
signal as a hypothesis with a written test. A setup ships to the Home page only after it
passes its test on history, and it stays only while its live record holds.

**Pre-registration.** Before any test runs, `config/setups.yaml` fixes for each setup:
- one primary hypothesis (one direction, one horizon, one outcome)
- the exact trigger formula and thresholds
- the cost model
- the minimum number of independent events
- the pass rule
- the test period

Secondary horizons are reported but cannot make a setup pass. Any change after testing
gets a `CHANGELOG.md` entry and restarts the live record, as the HUD does for methodology.

**Status.**
- `incubating`: too little history; shown on `/setups` only.
- `passed`: shown on Home.
- `failed`: kept on `/setups` with its record.

HIP-3 OI history starts on 2026-12-07 (phase 0), so S2, S3 and S8 on HIP-3 markets, and S7,
start as `incubating` and are graded forward.

**Costs.** Outcomes are graded net of a per-asset-class cost in `config/costs.yaml`:
Hyperliquid taker fee plus half the typical spread, measured from `l2Book` samples in phase
5. Thin HIP-3 single stocks and pre-IPO markets carry larger costs.

**Benchmarks.** Each setup is compared with the unconditional move of the same market over
the same horizon, and with a random-direction baseline. A setup must beat both after
costs.

| # | Setup | Primary hypothesis | Horizon | Data |
|---|---|---|---|---|
| S1 | Cascade exhaustion | After an hourly liquidation z ≥ 3 with OI down ≥ the threshold in the yaml file, price retraces part of the move | 24h | liquidations, OI, candles (extends `flush.py`) |
| S2 | Funding squeeze | Funding in its top or bottom 5% for 6h or more, at least 3× the market's baseline rate away from baseline, with OI rising and price stalling (24h move under its median), precedes a move against the paying side | 24h | 5-minute snapshots, funding. The baseline filter stops HIP-3 markets pinned at the floor rate from triggering on noise |
| S3 | Quiet build | OI up ≥ the threshold with little price change predicts that forward 24h realized vol exceeds trailing 7-day realized vol. Markets listed under 30 days are excluded | 24h realized vol | snapshots, candles |
| S4 | Weekend gap | For HIP-3 single-stock perps, the move from Friday's cash close to the perp's price at Monday 09:00 New York predicts the direction of Monday's cash close-to-close return (follow). Indices and commodities are excluded: their futures trade Sunday evening | Monday session | perps; HUD daily closes |
| S5 | Premium stretch | During cash hours, a HIP-3 perp's premium (mark ÷ oracle − 1) beyond the 95th percentile of its own 30-day band narrows within the horizon | 1 day | snapshots. Phase 1 confirms how trade.xyz sets the oracle while cash is closed |
| S6 | Cross-venue carry | A Hyperliquid vs Binance funding gap, after two-venue round-trip fees, earns positive net carry over 72h | 72h | funding (extends `funding_basis.py`) |
| S7 | Follow the best wallets | A consensus event (in one 4h window, followed wallets open or add net notional ≥ the yaml threshold in one direction, from at least K wallets) is followed by a move in that direction | 24h | section 7.4 |
| S8 | OI cap | Markets at their open-interest cap (`at_oi_cap`) see a larger premium or funding distortion that fades once below the cap | 24h | snapshots (only if phase 1 confirms the cap endpoint) |

**Context panels** (shown, not graded):
- **Whale liquidation clusters:** followed and top wallets' liquidation prices, banded near
  the current price, on `/leverage` and `/m/<instrument>`.
- **Spot vs perp leadership:** Binance spot against perp basis, and Hyperliquid mark
  against oracle.
- **Regime and crowding:** the composite regime score and the crowding quadrant.

Rules:

- **Point in time:** test only with data available at the time. Universe membership is
  taken as of the trigger, with no later-revised values, and the HUD's "code that chooses
  data takes `now`" rule applies.
- **Events:** overlapping triggers in one market count as one event, and so do triggers
  across markets in the same hour.
- **Reporting:** report the hit rate and the base rate, the median and p25/p75 of the
  outcome, and the number of independent events.
- **Live record:** alerts are logged in `app.db` when they fire, by the hourly
  `cdash setups` run or the 5-minute tick's fast checks. They are graded automatically at
  the horizon, and `/setups` shows the live record next to the historical one.
- **Scope:** sizing and execution are out of scope. The dashboard informs: it reads public
  wallet data, but never trades or connects to a wallet of KK's.

## 7. Wallet intelligence: find the best wallets and follow them

Added 2026-12-07 at KK's request. The goal is to recreate Tradytics' stock-perp wallet
product (tradytics.com/perps) without the subscription, for crypto perps as well as equity
perps. Everything Tradytics shows is built from Hyperliquid's public data, and so is this.

### 7.1 What Tradytics does (from its docs)

- **Profitable trader:** positive 30-day stock-perp PnL after fees, at least 5 completed
  positions, under 60% resting (maker) fills, and market makers and high-frequency bots
  excluded. Ranked by 30-day realized PnL.
- **Print:** one order group (a sweep or a TWAP) of $5,000 or more ($1,000 for some
  traders), classed as opening or adding. Trims and closes show later as moves of the same
  trade.
- **Views:**
  - per-market session flow (value bought and sold, number of traders)
  - a prints feed
  - live positioning across profitable wallets (Pro)
  - a top-wallets ranking
  - a wallet profile with open positions and recent prints (Pro)

### 7.2 Hyperliquid data that makes it possible (checked live 2026-12-07)

| Need | Endpoint | Notes |
|---|---|---|
| Candidate wallets with PnL | `stats-data.hyperliquid.xyz/Mainnet/leaderboard` | 47,687 wallets, with account value and PnL, ROI and volume for day, week, month and all time. Current state only, so phase 0 now snapshots it daily |
| Who trades equity perps | websocket `trades` per HIP-3 market | every trade names buyer and seller (`users`); the leaderboard does not split equity from crypto PnL |
| A wallet's trades | `userFillsByTime` | coin (`xyz:` prefix for HIP-3), `dir` (Open/Close Long/Short), `startPosition`, `closedPnl`, `fee`, `crossed` (taker), `twapId`, `oid`. Only the newest 10,000 fills per wallet |
| Funding paid or received | `userFunding` | per coin |
| Open positions now | `clearinghouseState` with `dex` | per venue: size, entry, unrealized PnL, leverage, liquidation price |
| Rate limits | 1,200 weight per minute per IP | fills and funding cost 20 plus 1 per 20 rows; positions cost 2 |

### 7.3 Pipeline

1. **Discover** (`cdash-wallet-stream.service`, always on): trades on every HIP-3 market and
   the top 30 crypto markets. Every trade names buyer and seller; the stream records each
   address's notional and trade count per market and day (`wallet_activity`).
   - **The leaderboard is not a full list.** Of 2,491 wallets seen trading HIP-3 markets in
     25 minutes on Sunday 2026-12-07, only 435 (17%) were on it. Stream-discovered wallets
     are therefore screened directly; a wallet does not need a leaderboard row.
   - **Candidate pool:**
     - stream wallets with at least $25k notional in the last 7 days
     - the leaderboard's top 200 by 30-day PnL and top 50 by 30-day ROI (account value
       $10k or more)
     - KK's pinned wallets
2. **Screen** (daily, one request): the newest 2,000 fills, plus `clearinghouseState` for
   account value.
   - **mm_hft:** maker share 60% or more by notional, or 200 or more distinct orders a day.
     Orders are counted by `oid`, and a TWAP counts once (`twapId`), so a TWAP whale is not
     mistaken for a bot.
   - **Short-cut:** if those 2,000 fills already cover 30 days, they are kept and not
     fetched again.
3. **Score** (daily, per segment: crypto = main venue; equity and macro = HIP-3 venues),
   from the last 30 days:
   - **Fetching:** fills page with `startTime = last fill time` (not +1) and are deduped on
     `tid`, so fills sharing a millisecond are not lost.
   - **Mark to market:** total PnL = realized (closedPnl − fees) + funding + change in
     unrealized PnL of open positions (from `clearinghouseState`). A wallet whose
     unrealized loss exceeds 25% of its 30-day realized gain, or 10% of account value, is
     flagged `underwater` and cannot be followed. This blocks traders who bank small wins
     and sit on large losses.
   - **Daily series:** padded to all 30 days (zero on inactive days). Sharpe and share of
     profitable days require at least 10 active days.
   - **Trips:** flat-to-flat round trips (flips split). Trips already open at the window
     start (`partial`) are excluded from win rate, profit factor and holding time.
   - **Metrics:** win rate, profit factor, max drawdown (on the marked equity curve),
     best-trip share, maker share, TWAP share, median holding time, distinct orders a day,
     and beta (daily PnL against BTC for crypto, or against the SP500 perp for HIP-3).
     Market-adjusted PnL is PnL minus beta times the market's return on the wallet's
     average exposure.
4. **Classify** (rules in `config/wallets.yaml`):
   - `vault`: HLP and other vaults, identified with `userRole` or `vaultDetails` (phase 1
     verifies the endpoint), and kept in a list.
   - `mm_hft`: as in step 2.
   - `hedger`: holds positions in 5 or more markets, net direction the same in 80% or more
     of its notional, under 1 round trip a day, and its market-adjusted PnL within ±20% of
     zero. These look like inventory or basis hedges, not views.
   - `directional`: everything else.
5. **Rank,** with two lists side by side:
   - **Tradytics rule:** their exact filter, ranked by 30-day PnL, for comparability.
   - **Quality:** directional wallets, not underwater, with at least 10 closed trips and 10
     active days, and $5k of marked PnL. They are ranked by the average percentile of:
     - market-adjusted Sharpe
     - share of days profitable
     - profit factor (capped at 10)
     - log of marked PnL
     - "not one hit" (1 minus best-trip share)
     - drawdown against PnL
6. **Followed set:** the top 50 per segment by quality, with median holding time of 2 hours
   or more (shorter holds cannot be copied with a 5-minute lag), plus KK's pinned wallets.
   - **Control cohort:** 25 random directional wallets per segment from outside the
     followed set, re-drawn monthly and followed the same way, for S7 (7.4).
7. **Follow** (`cdash tick`, every 5 min, within the budget in 4.5):
   - **Positions:** `clearinghouseState` only for the venues where each wallet holds
     positions or traded in the last 7 days. An hourly sweep checks all venues.
   - **Fills:** fetched only for followed and control wallets the stream saw trading since
     the last tick. The hourly `collect` sweeps all of them to catch misses.
   - **Prints:** fills grouped by `twapId` or `oid` into prints, upserted with
     `first_seen_at` fixed the first time we see them. Labelled open, add, trim, close or
     flip from `startPosition`.
8. **Aggregate per market:**
   - followed-wallet net notional, and long vs short wallet counts
   - change over 1h and 24h
   - average entry against the current mark
   - liquidation-price bands near the current price

### 7.4 Does following them work? (setup S7, tested, not assumed)

Ranking on past PnL invites survivorship, luck and leveraged beta, so following gets a
pre-registered test (S7 in section 6):

- **Unit of test:** a consensus event per market (S7's trigger), not each print. Fifteen
  wallets buying NVDA into earnings count as one event.
- **Out of sample:** wallets are ranked on days t−30 to t; only events after t count.
- **Copy lag:** entry is the mark at the first 5-minute snapshot after `first_seen_at`, not
  the wallet's fill price. Exit is at the horizon's snapshot. Grading is net of costs
  (`config/costs.yaml`).
- **Comparisons:** each event's outcome is compared with the same market's unconditional
  move, a random-direction baseline, and the same trigger computed on the control cohort.
  S7 passes only if the followed set beats all three.
- **Persistence:** the share of the top 50 on day t still in the top 50 a week and a month
  later. If rank does not persist, `/wallets` says the ranking is noise.
- **One primary spec per segment** in `config/setups.yaml`. Other horizons and variants are
  reported, not used to pass.
- **Data honesty:** the record starts when collection starts. Fills reach back at most
  10,000 rows per wallet, and the page shows each wallet's covered span.

### 7.5 Pages and storage

- `/wallets`: the two rankings per segment, with class, metrics, covered span, underwater
  flag and rank persistence.
- `/wallet/<address>`: marked equity curve (`wallet_daily`), trips (`wallet_trips`), open
  positions with liquidation prices, recent prints, markets traded, and KK's label (edited
  here, stored in `app.db`).
- `/flow`: prints feed from followed wallets (filter by market, side, open or add) and
  per-market flow: value bought and sold, and the wallets behind it.
- `/consensus`: per market, followed wallets' net notional, long vs short counts, 1h and
  24h change, average entry against mark, and liquidation bands.
- Positioning panels on every market page.
- **Tables:** as listed in 4.4 (`leaderboard_daily`, `wallets`, `wallet_activity`,
  `wallet_fills`, `wallet_funding`, `wallet_trips`, `wallet_daily`, `wallet_scores`,
  `wallet_positions`, `prints`). Labels and pins are in `app.db`.
- **Privacy:** addresses are public on-chain data. Show them shortened, with no attempt to
  link them to people, and use KK's own labels only.

### 7.6 Prototype (built 2026-12-07, in the current repo)

- `research/wallets/discover.py` listens to the HIP-3 trade stream and records addresses.
- `research/wallets/scan.py` screens, scores, classifies and ranks candidates, and snapshots
  the top wallets' positions. It writes `data/wallets/scores-<date>.parquet`,
  `positions-<date>.parquet` and `report-<date>.md`.

It is research code, kept as a reference. The review found defects that phase 4 must not
carry over:
- inner join with the leaderboard (drops stream-only wallets; crashes without the join)
- realized-only PnL
- `cursor = last + 1` paging
- raw-fill counting for HFT
- Sharpe on unpadded days
- partial trips counted in win rate

Section 7.3 is the specification. No timer runs the prototype.

## 8. Briefs

- **Daily brief (08:00 SGT):** from the setup state, leverage map, cascades, off-hours board,
  regime context, and a wallets block: the biggest followed-wallet position changes, and
  new entries in the top rankings. Today's prompt rules carry over (supplied facts only, input ages
  stated, gaps stated). It runs on the machine's Claude login, as the weekly brief does today.
- **Weekly review (Sunday):** grades the week's alerts, shows how each setup's record moved
  (S7 included), reports wallet rank persistence and who entered or left the followed set,
  lists universe changes, and adds the regime narrative.
- **Storage:** briefs are kept in `app.db` and as markdown under the data root. They are no
  longer committed to git; the repo holds code only.

## 9. Migration and phases

Each phase has two kinds of gate:
- **Automated checks:** the executor runs and passes them before moving on. Tests, one-shot
  CLI runs and numeric parity.
- **Soak checkpoints:** need wall-clock time. The executor records start time and how to
  verify in `docs/V2-BUILD-LOG.md`, then continues. They are confirmed later, by the
  executor on a later run or by KK, and must all pass before phase 6.

v1 keeps running until phase 6.

| Phase | Work | Automated checks | Soak checkpoint |
|---|---|---|---|
| 0 (done 2026-12-07, v1 on `main`) | `collectors/hl_markets.py` in the hourly job: all Hyperliquid venues to `data/hl_snapshots/`, daily leaderboard to `data/hl_leaderboard/` | runs; tests green | files grow hourly and daily |
| 0b (v1 on `main`) | (1) `research/wallets/discover.py` → always-on, reconnecting `crypto-dashboard-wallet-stream.service`, flushing atomic batches every 60s to `data/wallets/activity/<date>/<batch>.parquet` (columns: `ts, address, instrument, side, notional_usd, trades`) and on SIGTERM; (2) `hl_markets` outcome written to `logs/hl-status.json` and shown as a warning on the v1 dashboard when the last success is over 3h old; (3) monthly v1 universe rebuild timer | unit tests for batch writing and status; one manual run each | stream service up 24h without gaps |
| 1 (v2 worktree) | worktree `/home/kk/code/crypto-dashboard-v2` on `v2`; HUD-style layout, uv, settings, DuckDB store and migrations, locks and the shared Hyperliquid budget, `config/instruments.yaml`; Hyperliquid source (all venues); `cdash tick` (market part) and publish; backup and compact; **API verification checklist** (rule 11) written to `docs/hl-api-facts.md` | offline tests; `cdash tick` and `cdash backup` one-shot runs succeed against the v2 root; restic includes the v2 root | `cdash-tick` (market part) runs for 24h |
| 2 | port v1 sources (ccxt Binance/Bybit, Coinalyze, Deribit) and analytics (z-scores, regime, flush, funding basis, options metrics, vol) to DuckDB; import all v1 parquet read-only with writer and provenance kept; import phase 0 and 0b files; HUD daily closes (contract in 10); Hyperliquid funding and candle backfills | **parity:** for every v1 analytic output on a fixed as-of date, the same rows, with floats equal within relative 1e-9 or absolute 1e-12, and counts exact; differences listed and explained in the build log | none |
| 3 | serving generations (4.3) and `serving/ARTIFACTS.md`; FastAPI shell and HUD styles; pages: Home, Crypto, Equity and macro perps, Market detail, Leverage, Liquidations, Regime, Lab, Health | every page returns 200 from a generation and from an empty data root; the duckdb-not-imported test passes; a publish-under-load test shows no mixed generations | `cdash-web` on :8502 up 24h |
| 4 | wallets: `cdash wallets stream / score`, tick and collect wallet parts, spool, all wallet tables, classes, prints, control cohort, the four wallet pages, Home panel. 4b (optional): Tradytics flow, only after capturing a real REST response as a test fixture | offline tests from recorded fixtures (fills, funding, positions, trades); one full scoring run produces both rankings; budget log shows peak under 800 a minute | 7 days of daily scoring, so rank persistence can be reported |
| 5 | setups: `config/setups.yaml` and `config/costs.yaml` written **before** any test is run; backtests; alert log; grading; `/setups`; re-run of the archived crowding and regime tests; `cdash brief` and the weekly review | each setup has a recorded test result and status; brief generates from a generation | 14 days of live alerts graded |
| 6 | cutover: side by side for 7 days (v1 on :8501, v2 on :8502), then KK approves: disable v1 timers and services, move v2 web to :8501, merge `v2` into `main`, archive v1 code | — | **KK's approval** |

Phase 0 matters most for time: every week without it is a week of HIP-3 OI history that
can never be recovered. The same is true of wallet activity: fills reach back at most
10,000 rows per wallet, and positions and leaderboard standings are current-state only.
That is why phase 0b runs in v1, before phase 1.

## 10. Risks and open questions

- **HIP-3 liquidations.** Hyperliquid's public API has no market-wide liquidation feed.
  Options: (a) infer from OI drops together with price spikes (approximate, label as
  such); (b) a third-party indexer (Hypurrscan, Hydromancer or others; check cost and
  terms); (c) run a non-validating Hyperliquid node (heavy). v2 does (a). (b) needs KK's
  approval (paid service).
- **Request budget.** See 4.5. If phase 1 finds weights higher than assumed, the followed
  set shrinks before any job breaks the shared cap.
- **Identity.** One person can run many wallets, and sub-accounts and vaults blur identity;
  a wallet is not a trader.
- **Following is not edge.** Past PnL ranks are prone to luck, beta and survivorship. The
  followed set is shown with its out-of-sample record, control cohort and rank
  persistence, and S7 leaves Home if it fails (7.4).
- **Equity-perp funding floor.** Many HIP-3 markets sit at a baseline rate; S2 filters on
  deviation from baseline, and S5 uses premium instead.
- **Cash reference data.** Contract for reading the HUD's daily closes, read-only:
  1. Open `/home/kk/data/market-drivers-hud/control/state.sqlite3` with
     `file:...?mode=ro`.
  2. Read the current generation id from its pointer table, using the HUD's
     `store/serving/resolve.py` logic as reference; do not import HUD code.
  3. Read `serving/generations/<id>/instrument_closes.parquet` (`symbol, date, close,
     source`).

  It covers only the HUD's instruments and only daily closes. S4 is therefore defined on
  daily closes, and unmapped underlyings have no cash overlay. Intraday cash data (opens,
  first hour) is out of scope unless KK adds a source.
- **Non-US and pre-IPO markets** (SK Hynix, Samsung, Kioxia; ANT, SPCX, OPENAI) have no
  cash reference. They get the crypto-style view only.
- **Disk.** 5-minute snapshots for about 650 markets are about 190k rows a day, roughly 2 to
  4 GB a year. Positions for about 150 wallets add less. There is 136 GB free. Monthly
  compaction reclaims space after retention.
- **Load during side by side.** v1 and v2 hit Coinalyze, Binance and Bybit from the same IP;
  v2's hourly job runs at :22, away from v1's :07.
- **Scope creep.** Execution, connecting KK's own wallet, and order entry are out of scope.

## 11. Decisions for KK

1. Phase 0: done on 2026-12-07 (hourly all-venue snapshots, daily leaderboard).
2. Repo: settled. Same repo, branch `v2`, built in the worktree
   `/home/kk/code/crypto-dashboard-v2` (rule 1); v1 code archived at cutover.
3. Phase 0b, wallet trade-stream discovery as an always-on service now: adopted (KK asked
   for the wallet pillar; it is light, one websocket, and its history cannot be fetched later).
4. Size of the followed set: 50 wallets per segment to start (crypto and equity/macro),
   within the request budget in 4.5.
5. Tradytics Pro: not needed. Section 7 rebuilds its wallet positioning from Hyperliquid
   data, for crypto as well. The free daily flow stays as a cross-check.
6. Should the HUD show equity-perp signals (for example the off-hours gap board) on its
   own pages? It could read v2's serving snapshot read-only, as it reads its own.
7. Alerts outside the dashboard (phone push), for example when a top wallet opens a large
   position, are not in this plan. Say if you want them.

## 12. Rules for the executor

These are binding for whoever builds this plan (a person or an agent).

1. **Where to work.** Phases 0b changes go to `main` in `/home/kk/code/crypto-dashboard` (they
   change the running v1). Phases 1 to 5 are built only in the worktree
   `/home/kk/code/crypto-dashboard-v2` on branch `v2` (`git worktree add`), with its own
   `.venv`. Never switch the branch of `/home/kk/code/crypto-dashboard`: v1's units and the
   Sunday briefing job (which commits and pushes `main`) run from it. Small commits, one
   plan step per commit, tests green before each commit; push `v2` after each phase. Merge
   to `main` only at phase 6 with KK's approval.
2. **Do not break v1.** v1's units (`crypto-dashboard-collect`, `-briefing`, `-web`, and
   0b's `-wallet-stream`), port 8501, the :07 minute, and `data/` in the v1 folder keep
   working. v2 reads v1's parquet read-only and writes only under
   `/home/kk/data/crypto-dashboard/`.
3. **Never fabricate data.** A failed source is a quality event and a visible hole; every
   fallback is named on screen.
4. **Tests are offline.** No network and no live LLM in tests (autouse fixture removes key
   variables; a socket guard fails any connection). Network behaviour is tested from
   recorded fixtures. Live checks are separate commands.
5. **Secrets.** Keys come from `~/.config/crypto-dashboard/secrets.env` (mode 600) or the
   process environment. Never print, log or commit a key value.
6. **Point in time.** Code that decides which data is used, or how a date is labelled,
   takes `now` as an argument. Setup and wallet tests use only data available at the time.
7. **Systemd.** Unit files live in `ops/systemd/`.
   - v1 units may be added or changed only in phase 0b.
   - v2 `cdash-*` units may be installed and enabled from phase 1 on, but only against the
     v2 worktree and data root, on port 8502, and away from :07.
   - Never stop, disable or replace a v1 unit before phase 6 approval.
   - Linger is already on.
8. **Request budget.** Every Hyperliquid call goes through the shared token bucket (4.5),
   capped at 800 weight a minute across all `cdash` processes. Back off on HTTP 429.
9. **Plain English** in code, docs and pages, and the HUD's UI rule: no number without its
   time and source.
10. **Stop and ask KK** before:
    - paid services (including Tradytics Pro or a liquidation indexer)
    - deleting any data outside the v2 data root
    - anything listed as KK's decision in section 11
    - phase 6 cutover
11. **Verify before relying.** In phase 1, check against the live API and record in
    `docs/hl-api-facts.md`:
    - request weights for each endpoint used
    - `userFunding` paging and HIP-3 coverage
    - websocket subscription limits
    - whether `clearinghouseState` account value is per venue
    - how trade.xyz sets `oraclePx` when cash is closed
    - `perpsAtOpenInterestCap`
    - `userRole` / `vaultDetails` for vault detection

    Where a fact differs from this plan, follow the fact, note it in the build log, and
    adjust (shrinking the followed set before exceeding the budget).
12. **Record progress** in `docs/V2-BUILD-LOG.md`: what was done, check results, soak
    checkpoints started and confirmed, open issues, and the next step, so any session can
    resume.
13. **Phase 0 leftovers** are part of 0b: the hl status file, the monthly universe timer,
    and the venue-inclusive dedupe key (already fixed on 2026-12-07).

## 13. Review record

The plan was reviewed on 2026-12-07 by Gemini 4 Neon (high), via the `agy` CLI, reading the
plan, v1 code and the HUD read-only. It returned 14 findings; Claude checked them against
the code and API evidence. All were adopted. Notes on each:

| # | Finding | Severity | Disposition |
|---|---|---|---|
| 1 | Building v2 on a branch in the v1 folder breaks v1 and the Sunday push | blocker | adopted: worktree (rule 1) |
| 2 | Request-budget arithmetic wrong; fills polled for every wallet every tick; no shared limiter | blocker | adopted: event-driven fills, venue-scoped positions, shared bucket, revised arithmetic (4.5). Note: the old design was about 400 a minute paced, not over the limit at once, but wasteful |
| 3 | One lock held across network fetches would starve 5-minute snapshots | blocker | adopted: short write lock, per-job run locks, wait rules (4.2) |
| 4 | Port 8501 collision blocks side by side | blocker | adopted: v2 on 8502 until cutover |
| 5 | HUD closes are daily only; no read contract; S4 and S5 unspecified | blocker | adopted: contract (10); S4 redefined on daily closes for single stocks; S5 uses mark ÷ oracle |
| 6 | Serving contradictions, write amplification, crash safety | major | adopted: 4.1 fixed; intraday vs history artifacts with hard links; fsync; ids; fallback (4.3) |
| 7 | Spool races and double-counting; leaderboard job missing; table contradictions | major | adopted: atomic batches, `spool_ingested`; leaderboard in daily job; tables reconciled; labels in `app.db` only |
| 8 | Wallet scoring bias and prototype bugs; undefined hedger and vault rules | major | adopted: mark-to-market and underwater flag, padded days, order-based HFT test, paging fix, no leaderboard join, rules in `config/wallets.yaml`; followed set requires a 2h median hold (the reviewer suggested 4h; 2h keeps more swing traders while staying copyable at a 5-minute lag) |
| 9 | S7 test lacks control, costs, clustering, beta, pre-registration | major | adopted: consensus events, control cohort, costs, benchmarks, one primary spec (7.4) |
| 10 | Daily-only setup runs; orphan pages; options and funding schema gaps; no instrument config | major | adopted: hourly `cdash setups` and tick fast checks; pages assigned to phase 3; `options_dvol` and `options_chain` kept; `kind` kept; `config/instruments.yaml` |
| 11 | Untestable gates; unspecified setups; Tradytics endpoint unspecified | major | adopted: automated checks vs soak checkpoints; pre-registration; Tradytics moved to optional 4b with a fixture |
| 12 | Setup weaknesses; missing OI-cap, liquidation-cluster and spot-vs-perp signals | major | adopted: S2, S3 and S6 filters and costs; S4 single hypothesis; S8 added; context panels added |
| 13 | :07 collision; no backup or compaction; silent phase 0 failures | major | adopted: :22; backup and compact jobs; hl status in 0b |
| 14 | Venue count; dedupe key; archived signals caveat; Python pin; CSS variables | minor | adopted: all fixed |

Verdict after revision: ready to execute.

