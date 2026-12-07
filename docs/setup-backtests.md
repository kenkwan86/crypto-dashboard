# Setup backtests

`cdash setups backtest` reads `market.duckdb` in one read-only transaction and
appends S1–S8 plus the two archived diagnostics to `app.db.setup_results`.
`--setup S1` selects one setup; `archive_crowding` and `archive_regime` select the
archived diagnostics. A failed hypothesis is a successful command (exit 0).
Set `CDASH_DATA` to the intended data root before running. Testing uses only
scratch roots; the command never migrates or writes the market database.

The frozen YAML defines thresholds, periods, horizons and costs. Every saved run
includes the combined `setups_hash()` and a separate canonical costs hash. The
summary contains separate primary specifications, independent-event statistics,
benchmark p-values, source/entry details and secondary horizons. At least 30
independent events, every required one-sided comparison below 0.05, and a hit
rate above the unconditional base rate are needed to pass. Multiple primary
specifications are graded separately; aggregate status passes only when all pass.

Overlapping triggers in a market and triggers in the same UTC hour are joined
transitively. Market averages receive equal weight within each event. Random
comparison uses 1,000 seeded event-level direction draws; the paired sign-flip
test enumerates up to 16 events and otherwise uses 100,000 seeded draws.
Unconditional benchmarks include all complete same-market horizon windows in
the eligible period, with identical costs and membership restrictions.

Missing observations and exact exit endpoints stay missing. Historical native
series use the registered publication-lag assumption; imported v1 ingestion
availability is unknown, explicitly recorded in every result. Current metadata
and overwritten revisions cannot reconstruct historical vintages. Membership
is never inferred before the first recorded snapshot. No interpolation or
future-depth OI source selection is used.

S3 uses `listed_at` or the earliest stored candle, snapshot or funding observation
available at the trigger as a lower bound on listing age. A bound of exactly 30 days
is eligible; a shorter or unknown bound is excluded. It remains a volatility test
with fees reported separately, as registered. S4 excludes ETFs and unknown listing dates and measures
cash direction, not executable Monday entry PnL. S6 uses actual settlements on
both legs and reports price-basis PnL separately. S5 keeps hourly historical
premium and forward five-minute mark/oracle results separate. S8 retains
non-release misses. S7 needs recorded rank availability, followed/control flags,
30-day coverage and first-seen prints; absent wallet tables yield an explicit
insufficient-data result. Mutable accumulated prints are excluded unless their
fills were already observed at first sight; flips require opened residual
notional. Exact 7/30-day top-50 rank overlaps and wallet coverage are reported;
missing ranking days do not become zero retention.

Archive rows have status `descriptive`: they have no preregistered pass
rule. Crowding repeats the seven-day quadrant comparison. Regime repeats the
archive's whole-history quintiles (distinct from today's prior-only display).
Both print archived numbers beside results under the 2026-10-15 Binance funding
definition. Computed conclusions compare absolute crowding label/base gaps in median
7-day return and win rate with the archive’s across-label spreads, and compare
regime BTC 30-day median spreads across all five buckets. These are descriptive
comparisons, not significance or pass tests. Empty setup rows print scoped input
counts, instruments and timestamp ranges, plus absent inputs and trigger/endpoint
limitations; these diagnostics are saved in the result summary. Legacy universe bias and overlapping observations remain limitations.

Offline checks:

```sh
mkdir -p .scratch/5b
.venv/bin/python -m pytest -q --basetemp .scratch/5b/pytest
.venv/bin/ruff check .
```

Remove `.scratch/5b` after verification. Real historical coverage is checked on a
copy of the data, never by changing a deployed database or the frozen YAML.

## Frozen-copy verification, 2026-12-07

The read-only v1 snapshot `parity/v1-frozen-20261207` was imported into an isolated
scratch root. The latest stored results covered all eight setups and both archive
rows, with matching configuration hashes; the market database's SHA-256 was
unchanged. S1 had 26 independent events, S2 had 10 and S6 had 7; the other setups
had no complete eligible events. At that run all were recorded as incubating; archive rows now use descriptive status. This snapshot lacks
the live premium backfill and phase-4 wallet scores, and has unknown listing dates (now bounded for S3 by stored observations).

Crowding seven-day returns below use that frozen snapshot as of
2026-12-07 15:25 UTC and the current Binance funding definition; archive numbers
come from `docs/signals.md`, dated 2026-09-05. Counts are overlapping coin-days,
not independent trading events.

| Quadrant | Archive n | Current n | Archive median % | Current median % |
|---|---:|---:|---:|---:|
| Crowded long | 3,230 | 3,743 | -0.56 | -0.3699 |
| Short-squeeze fuel | 1,571 | 1,680 | -0.71 | -0.8026 |
| Capitulation | 2,857 | 3,413 | 0.36 | -0.0709 |
| Apathy | 43,441 | 42,380 | -0.83 | -1.1096 |
| All coin-days | 65,859 | 70,094 | -0.58 | -0.7999 |

For the same source/as-of, whole-history regime quintiles 1–5 had BTC 30-day
median returns of -1.3821%, 1.6630%, 2.0097%, -2.4009%, 1.8220%, versus archived
-0.95%, 2.09%, 1.81%, -2.36%, 1.81%. These remain descriptive comparisons.
The scratch databases were removed after verification; the reviewer can reproduce
these diagnostics with `cdash setups backtest` against an isolated imported copy.
