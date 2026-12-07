# Crypto Dashboard v2: rebuild plan

Date: 2026-12-07. Status: draft for KK's review. Nothing in this plan is built yet.

This plan rebuilds the crypto dashboard on the Market Drivers HUD's architecture and
re-aims it at how leveraged trading works at the end of 2026: perpetuals, mostly on
Hyperliquid, on crypto majors and increasingly on tokenized equities, indices and
commodities. Positioning, funding and liquidations stay at the centre.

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
  returns (`docs/signals.md`). v2 replaces "descriptive z-scores" with a small set of
  setups. Each setup has a stated hypothesis, horizon and falsifier. Every alert is logged
  and graded on a track-record page, as the HUD's `/track` does for narratives.
- **Urgent, before any rebuild:** Hyperliquid has no open-interest history endpoint. OI for
  the equity perps exists only from the day we start collecting it. Phase 0 (done
  2026-12-07) adds hourly snapshots of every Hyperliquid market on all 11 venues, and a
  daily leaderboard snapshot, to the current collector.
- **Wallet intelligence (section 6A):** rebuild Tradytics' stock-perp wallet product from
  Hyperliquid's public data, for crypto and equity perps. That means finding wallets that
  win consistently, separating them from market makers, bots and hedgers, following their
  positions and prints, and testing whether following them pays. A working prototype is
  in `research/wallets/`.

## 2. Evidence: what the market looks like now

Measured live from Hyperliquid's public API on 2026-12-07 at about 05:50 UTC
(`perpDexs`, `metaAndAssetCtxs` for every venue):

| Hyperliquid venue | Markets | Open interest | 24h volume |
|---|---|---|---|
| main (crypto) | 235 | $6.04B | $6.76B |
| xyz (trade.xyz, HIP-3) | 153 | $3.84B | $1.80B |
| io (EntropyIO, HIP-3) | 27 | $0.08B | $0.03B |
| 7 other HIP-3 venues | 15 to 41 each | about $0.01B combined | under $0.01B |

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
| Liquidations only as Coinalyze daily and hourly aggregates | Coinalyze does not cover HIP-3 equity perps | Coinalyze kept for crypto. HIP-3 liquidations are an open question (section 9) |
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
4. **What are the best-informed traders doing?** Profitable-wallet flow (Tradytics stock
   perps; Hyperliquid leaderboard wallets for crypto).
5. **Which setups are live, and how have they done before?** Every setup with its record.

## 4. Architecture (borrowed from the HUD)

### 4.1 Stack

| Layer | HUD | Crypto v2 |
|---|---|---|
| Language and packaging | Python 3.12, uv, `pyproject.toml`, `uv.lock` | Same (Python 3.13 is fine if all pins support it) |
| CLI | Typer (`mdhud collect`, `read`, `daily`, `serve`, `validate`) | `cdash collect`, `read`, `serve`, `backfill`, `import`, `validate`, `grade` |
| Store | `market.duckdb`, single writer, numbered SQL migrations | `market.duckdb`, same rules |
| App state | `app.db` (SQLite, WAL) | `app.db`: alerts, notes, briefs, track record |
| Serving | Immutable generations plus a pointer in a SQLite control store | Same, simplified (4.3) |
| Web | FastAPI, Jinja, HTMX, Plotly (served from the installed package), `charts.js`, `app.css` tokens | Same files copied with their licence headers; no Streamlit |
| LLM | `claude -p` / Anthropic SDK in the `read` job | `claude -p` with the machine login (works today) |
| Ops | systemd user units in `ops/systemd/`, one operation lock, health page | Same |
| Tests | pytest, offline, keys removed by an autouse fixture | Same; port the 64 current tests where the code survives |

### 4.2 Data flow

```
sources (Hyperliquid REST, Binance/Bybit via ccxt, Coinalyze, Deribit,
         Tradytics, cash-market closes)
   │  parse, validate, idempotent upsert (no raw archive: see below)
   ▼
/home/kk/data/crypto-dashboard/market.duckdb   ◄── collect (only writer)
   │     instruments, snapshots, funding, OI, candles, liquidations,
   │     options summaries, wallet flow, quality events
   ▼
serving/generations/<id>/   parquet + manifest.json, one pointer swap
   │
   ├──► read job: setups, brief (LLM), writes app.db
   ▼
web app (FastAPI): reads serving/ and app.db only. Never imports duckdb.
```

- **No raw archive.** The HUD keeps provider receipts for 30 days. KK's rule here is to keep
  only what the dashboard and briefing read, so v2 parses in memory. A parse failure is
  logged as a quality event with the response's size and hash, not its body.
- **Single writer.** Only `collect` (and `import`/`backfill` under the same lock) opens
  DuckDB for writing. This removes today's per-writer parquet files and the 360k duplicate
  rows they hold.

### 4.3 Serving snapshot, simplified

The HUD's generation protocol (fsync, SHA-256 manifest, SQLite catalogue, rollback) suits a
daily job with replays. v2 runs every 5 to 60 minutes, so it keeps the core and drops the
rest:

- Each publish writes `serving/generations/<utc-timestamp>/`, with the files and a
  `manifest.json` that lists row counts and the as-of time.
- `serving/current` is replaced atomically (write a new symlink or pointer file, then rename).
- The newest 48 generations are kept and older ones pruned. There is no catalogue database.
- The web app pins one generation per request, so a page never mixes two runs.

### 4.4 Data model (DuckDB)

| Table | Key | Notes |
|---|---|---|
| `instruments` | `instrument_id` (e.g. `hl:BTC`, `hl:xyz:NVDA`, `binance:BTCUSDT`) | venue, dex, base, asset_class (crypto, index, equity, commodity, fx, pre_ipo), underlying (e.g. `NVDA`), quote, listed_at, delisted_at, session calendar (24/7 or exchange) |
| `universe_membership` | `(as_of, instrument_id)` | rank, OI, volume and the rule that admitted it; point-in-time research uses this |
| `market_snapshots` | `(instrument_id, ts)` | 5-minute: mark, oracle, mid, OI (contracts and USD), funding, premium, 24h volume, OI cap |
| `funding` | `(instrument_id, ts)` | settled funding at the venue's interval, interval_h, premium |
| `candles` | `(instrument_id, interval, ts)` | 1h and 1d |
| `liquidations` | `(scope, instrument, ts, interval)` | Coinalyze aggregates for crypto; venue-native where available |
| `options_summary` | `(currency, ts, expiry)` | ATM IV, 25-delta RR, DVOL (from today's chain metrics) |
| `wallet_flow` | `(source, date, instrument)` | Tradytics stock-perp session flow; leaderboard wallet net exposure |
| `cash_reference` | `(underlying, ts)` | cash closes and session times for equity, index and commodity underlyings |
| `quality_events` | `(run_id, source, ...)` | every failed or partial fetch; shown on the health page |
| `runs` | `run_id` | timings, row counts, status per stage |

Funding is stored at the venue's native interval and never averaged across venues (as
today). OI uses one source per instrument through time (as today).

### 4.5 Jobs and timing (systemd user units, like `mdhud-*`)

| Unit | When | Does |
|---|---|---|
| `cdash-snapshot.timer` | every 5 min | Hyperliquid `metaAndAssetCtxs` for every venue (about 11 calls), then publish |
| `cdash-collect.timer` | hourly at :07 | everything else: Binance/Bybit funding and OI, Coinalyze, candles, catch-up sweeps, then publish |
| `cdash-daily.timer` | 00:20 UTC | Deribit options, Tradytics flow (previous NY session), universe check, daily aggregates |
| `cdash-read.timer` | 08:00 SGT daily | setups, grading, daily brief (`claude -p`) |
| `cdash-weekly.timer` | Sunday 14:30 SGT | weekly review: setup record, universe rebuild, regime context |
| `cdash-web.service` | always | `cdash serve` on 100.91.17.94:8501 (the same address as today) |

One operation lock covers every writer. The 5-minute job skips, without failing, when the
hourly job holds the lock.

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
| Markets | Equity and macro perps | `/tradfi` | index, single-stock, pre-IPO and commodity perps: OI, funding vs baseline, premium to cash, off-hours move, Tradytics flow |
| Markets | Market detail | `/m/<instrument>` | price, OI, funding and premium history, liquidations, wallet flow, setup history, cash overlay for non-crypto |
| Positioning | Leverage | `/leverage` | OI by asset class and venue over time; OI against price divergence; build and unwind leaderboard |
| Positioning | Liquidations | `/liquidations` | cascades, flush events and their after-effects (today's `analytics/flush.py`) |
| Positioning | Wallets | `/wallets` | profitable-wallet flow (Tradytics); leaderboard wallets' net exposure (crypto) |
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
5. Cascade monitor: the last 24h of liquidations against OI and price.
6. Below the fold: biggest movers by OI and funding, the off-hours move board (when cash is
   closed), and regime context.

## 6. Making it useful for trading: setups and the track record

The September research showed that labels drawn from daily z-scores do not separate
forward returns. v2 therefore treats every signal as a hypothesis with a written test. A
setup ships to the Home page only after it passes its test on history, and it stays only
while its live record holds.

For each setup the plan fixes, before testing: trigger, horizon, the outcome measured,
falsifier, minimum sample, and the test period. These go in `config/setups.yaml`, which is
versioned; any change gets a `CHANGELOG.md` entry, as the HUD does for methodology.

| # | Setup | Hypothesis | Horizon | Data |
|---|---|---|---|---|
| S1 | Cascade exhaustion | After a liquidation flush (hourly liquidation z >= 3) with OI down >= X%, price mean-reverts | 4h, 24h | liquidations, OI, candles (extends `flush.py`, which has a falsifier) |
| S2 | Funding squeeze risk | Hourly funding in its top or bottom 5% for 6h or more, with OI rising, precedes a move against the paying side | 8h, 24h | 5-min snapshots, funding |
| S3 | Quiet build | OI up a lot with little price change predicts higher realised volatility, not direction | 24h realised vol | snapshots, candles |
| S4 | Off-hours gap | An equity or index perp's move while cash is closed predicts the cash open (gap follow or fade) | next cash open, first hour | equity perps, cash reference |
| S5 | Premium stretch | An equity perp's premium to cash beyond its normal band closes, by perp or by cash | 1 to 3 sessions | premium, cash reference |
| S6 | Cross-venue basis | Hyperliquid vs Binance funding or price dislocation persists long enough to carry | 24h, 72h | funding, snapshots (extends `funding_basis.py`) |
| S7 | Informed flow | Net buying by profitable stock-perp wallets predicts next-session return | 1 session | Tradytics flow |

Rules:

- Test with point-in-time data only: universe membership as of the trigger, no
  later-revised values, and the HUD's "code that chooses data takes `now`" rule.
- Report the base rate beside the setup's hit rate, the median and p25/p75 of the outcome,
  and the sample size. Overlapping windows are counted as one event.
- Alerts are logged in `app.db` when they fire and graded automatically at the horizon. The
  `/setups` page shows the live record next to the historical one.
- The existing crowding quadrant and regime score stay as context panels, labelled
  descriptive, until a setup built on them passes.
- Sizing and execution are out of scope. The dashboard informs; it does not trade or
  connect to wallets.

## 6A. Wallet intelligence: find the best wallets and follow them

Added 2026-12-07 at KK's request. The goal is to recreate Tradytics' stock-perp wallet
product (tradytics.com/perps) without the subscription, for crypto perps as well as equity
perps. Everything Tradytics shows is built from Hyperliquid's public data, and so is this.

### 6A.1 What Tradytics does (from its docs)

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

### 6A.2 Hyperliquid data that makes it possible (checked live 2026-12-07)

| Need | Endpoint | Notes |
|---|---|---|
| Candidate wallets with PnL | `stats-data.hyperliquid.xyz/Mainnet/leaderboard` | 47,687 wallets, with account value and PnL, ROI and volume for day, week, month and all time. Current state only, so phase 0 now snapshots it daily |
| Who trades equity perps | websocket `trades` per HIP-3 market | every trade names buyer and seller (`users`); the leaderboard does not split equity from crypto PnL |
| A wallet's trades | `userFillsByTime` | coin (`xyz:` prefix for HIP-3), `dir` (Open/Close Long/Short), `startPosition`, `closedPnl`, `fee`, `crossed` (taker), `twapId`, `oid`. Only the newest 10,000 fills per wallet |
| Funding paid or received | `userFunding` | per coin |
| Open positions now | `clearinghouseState` with `dex` | per venue: size, entry, unrealized PnL, leverage, liquidation price |
| Rate limits | 1,200 weight per minute per IP | fills and funding cost 20 plus 1 per 20 rows; positions cost 2 |

### 6A.3 Pipeline

1. **Discover** (always on, `cdash-wallet-stream.service`): websocket trades on every HIP-3
   market and the top crypto markets. Record every address with its traded notional per
   market and day. Add the daily leaderboard snapshot.
   The leaderboard is not a full list. Of 2,491 wallets seen trading HIP-3 markets in 25
   minutes on Sunday 2026-12-07, only 435 (17%) were on it. So equity-perp candidates come
   mainly from the trade stream (ranked by notional traded), not from the leaderboard.
2. **Screen** (daily): one request (newest 2,000 fills) per new or stale candidate. Market
   makers (60% or more resting fills) and HFT (400 or more fills a day) are marked and not
   fetched in full. In the prototype this cut fetch time by two thirds.
3. **Score** (daily): 30 days of fills and funding per remaining wallet, split by segment
   (crypto = main venue; equity and macro = HIP-3 venues). Metrics:
   - realized PnL net of fees and funding
   - closed round trips (flat to flat, flips split)
   - win rate and profit factor
   - share of days profitable
   - max drawdown and a daily Sharpe
   - best-trip share (how much of the PnL came from one trade)
   - maker share, TWAP share and median holding time
4. **Classify:**
   - `directional`: candidates to follow.
   - `mm_hft`.
   - `hedger`: in v2, a wallet net short across most markets with low turnover, like the
     $71M trade.xyz account seen on 2026-12-07 that was short NVDA, TSLA, gold and
     Nasdaq at once.
   - `vault`: HLP and other vaults, by address.
5. **Rank,** with two lists side by side:
   - **Tradytics rule:** their exact filter, ranked by 30-day PnL, for comparability.
   - **Quality:** directional wallets with at least 10 closed trips, 5 active days and
     $5k PnL. They are ranked by the average percentile of Sharpe, share of profitable
     days, profit factor (capped), log PnL, "not one hit" (1 minus best-trip share) and
     drawdown against PnL. This favours wallets that win steadily over one lucky trade.
6. **Follow** (every 5 to 15 min): the top wallets per segment (start with 50 each).
   - **Position snapshots:** `clearinghouseState` per venue, about 100 wallets × 2 weight.
   - **Prints:** new fills grouped by `oid`, or by `twapId` for TWAPs, into prints of $5k or
     more. Each print is labelled open, add, trim, close or flip from `startPosition`.
7. **Aggregate per market:**
   - followed-wallet net notional, and long vs short wallet counts
   - change over 1h and 24h
   - average entry against the current mark
   - liquidation prices of followed positions

### 6A.4 Does following them work? (setup S7, tested, not assumed)

Ranking on past PnL invites survivorship and luck, so the follow signal gets the same test
as the other setups:

- **Out of sample:** score wallets on days t−30 to t. Then measure what their new prints
  after t did over the next 4h, 24h and 7d. Compare with the market's own move and with
  prints from non-followed wallets.
- **Persistence:** what share of the top 50 on day t are still in the top 50 a week and a
  month later. If rank does not persist, the ranking is noise and the page says so.
- **Copy lag:** grade from the time the print was seen, at the next 5-minute snapshot's
  price, not from the wallet's own fill.
- **Data honesty:** the record only starts when collection starts. Fills give at most
  10,000 rows of history per wallet, so active wallets have shorter histories; the page
  shows each wallet's covered span.

### 6A.5 Pages and storage

- `/wallets`: the two rankings per segment, with class, metrics, covered span and the
  persistence statistic.
- `/wallet/<address>`: equity curve, trips, open positions with liquidation prices, recent
  prints, and the markets it trades.
- `/flow`: prints feed (filter by market, side, open or add), plus per-market session flow
  (value bought and sold, number of followed wallets). This is Tradytics' main table, for
  crypto and equity perps.
- Positioning panels on every market page: what the followed wallets hold, and how that
  changed.
- **Tables:**
  - `wallets` (address, class, first seen, label)
  - `wallet_scores` (date, segment, metrics, ranks)
  - `wallet_fills` (followed wallets only, kept 180 days)
  - `wallet_positions` (snapshots; thinned to hourly after 30 days)
  - `prints`
  - `leaderboard_daily`
- **Privacy:** addresses are public on-chain data. Show them shortened, with no attempt to
  link them to people, and use KK's own labels only.

### 6A.6 Prototype (built 2026-12-07, in the current repo)

- `research/wallets/discover.py` listens to the HIP-3 trade stream and records addresses.
- `research/wallets/scan.py` screens, scores, classifies and ranks candidates (leaderboard
  plus discovered), and snapshots the top wallets' positions. It writes
  `data/wallets/scores-<date>.parquet`, `positions-<date>.parquet` and
  `report-<date>.md`. v2 ports it to the pipeline above. It is research code: no timer
  runs it yet.

## 7. Briefs

- **Daily brief (08:00 SGT):** from the setup state, leverage map, cascades, off-hours board
  and regime context. Today's prompt rules carry over (supplied facts only, input ages
  stated, gaps stated). It runs on the machine's Claude login, as the weekly brief does today.
- **Weekly review (Sunday):** grades the week's alerts, shows how each setup's record moved,
  lists universe changes, and adds the regime narrative.
- **Storage:** briefs are kept in `app.db` and as markdown under the data root. They are no
  longer committed to git; the repo holds code only.

## 8. Migration and phases

Each phase ends with tests green and a working app. The current app keeps running until
phase 5.

| Phase | Work | Done when |
|---|---|---|
| 0 (done 2026-12-07, in the current app) | `collectors/hl_markets.py`, run by the hourly job: every market on all Hyperliquid venues into `data/hl_snapshots/<YYYY-MM>.parquet`, and the daily leaderboard into `data/hl_leaderboard/<date>.parquet`. Wallet prototype in `research/wallets/`. Still to add: the monthly universe rebuild timer. | Hourly OI and funding for every HIP-3 market, and daily leaderboard history, accumulate on the VPS |
| 1 | New repo layout (HUD style), `pyproject`/uv, settings, DuckDB store and migrations, instrument registry, Hyperliquid source (all venues), venue survey (2.1) | `cdash collect` fills DuckDB; tests offline |
| 2 | Port the existing sources (Binance/Bybit via ccxt, Coinalyze, Deribit) and analytics (z-scores, regime, flush, funding basis, options metrics) onto DuckDB. Import all current parquet history once, keeping each row's writer and provenance. Add Tradytics flow, cash reference and backfills (HL funding and candles). | Parity: today's analytics give the same numbers from DuckDB as from parquet (within stated tolerances) |
| 3 | Serving generations, FastAPI shell, HUD styles, pages in the order Home, Crypto, Equity and macro perps, Market detail, Liquidations, Health | Every page renders from a generation; the `duckdb`-not-imported test passes |
| 4 | Setups: config, backtests, alert log, grading, `/setups`; the daily brief and weekly review | Each setup has a written test result; failed setups stay off Home |
| 5 | Cutover: run v1 and v2 side by side for 7 days, then disable the Streamlit service and v1 timers, archive v1 code | KK signs off on the side-by-side |

Phase 0 matters most for time: every week without it is a week of HIP-3 OI history that
can never be recovered.

## 9. Risks and open questions

- **HIP-3 liquidations.** Hyperliquid's public API has no market-wide liquidation feed.
  Options: (a) infer from OI drops together with price spikes (approximate, label as
  such); (b) a third-party indexer (Hypurrscan, Hydromancer or others; check cost and
  terms); (c) run a non-validating Hyperliquid node (heavy). Proposal: (a) in v2, review
  (b) in phase 4.
- **Wallet data.** Built from Hyperliquid directly (section 6A). Rate limits cap how many
  wallets can be scored daily (a few hundred) and followed live (about 100 at 5-minute
  intervals). One person can run many wallets, and sub-accounts and vaults blur identity;
  a wallet is not a trader.
- **Equity-perp funding floor.** If many markets sit at the baseline rate, funding signals
  carry little information there; premium to cash becomes the better crowding measure. S5
  tests this.
- **Cash reference data.** Equity and index closes need a source. The HUD already fetches
  US equity data through KK's Polygon proxy. Prefer reading the HUD's published closes over
  a second subscription. Korean and Japanese names (SK Hynix, Samsung, Kioxia) need another
  source or are shown without a cash overlay.
- **Pre-IPO markets** (ANT, SPCX, OPENAI) have no cash reference at all. They get the
  crypto-style view only.
- **Rate limits.** About 11 Hyperliquid calls per 5 minutes is far below the published
  weight limits. Backfills are throttled and resumable.
- **Disk.** Five-minute snapshots for about 650 markets come to about 190k rows a day,
  roughly 2 to 4 GB a year in DuckDB. There is 136 GB free. Snapshots older than 90 days
  can be thinned to hourly if needed.
- **Scope creep.** Execution, wallets and order entry are explicitly out of scope.

## 10. Decisions for KK

1. Approve phase 0 now (small change to the current collector, no UI).
2. Repo: rebuild inside `crypto-dashboard` on a `v2` branch (keeps the history), or start
   a new repo as the HUD did? Recommendation: same repo, `v2` branch, old code archived at
   cutover.
3. Tradytics Pro: not needed. Section 6A rebuilds its wallet positioning from Hyperliquid
   data, for crypto as well. The free daily flow stays as a cross-check.
4. Should the HUD show equity-perp signals (for example the off-hours gap board) on its
   own pages? It could read v2's serving snapshot read-only, as it reads its own.
5. Alerts outside the dashboard (phone push) are not in this plan. Say if you want them.
