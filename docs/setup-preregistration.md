# Setup pre-registration, 2026-12-07

This step registers hypotheses only. It does not run backtests, calculate forward
outcomes or assign passing status. The registration is amended before any backtest; it freezes at the reviewer commit.
`setups_hash()` fingerprints their validated canonical YAML together; future test
results and alerts must store it. A methodology change requires a changelog entry
and a fresh live record. Filling costs also changes the fingerprint.

## Live sampling (reviewer)

Run `.venv/bin/cdash costs sample --markets 5` against the intended v2 data root,
with fresh market snapshots already collected. `--markets` is the maximum per cost
asset class, ranked by the latest positive OI no older than 15 minutes at the supplied
run time. BTC and ETH are crypto majors; other crypto markets are alts. The sampler
uses only Hyperliquid books, including HIP-3 coin prefixes. It uses the existing shared
800-weight/minute budget (2 per book request) and its 429 backoff.

The book timestamp is stored. Books must be no older than five minutes at receipt.
Half-spread is `(best ask - best bid) / (2 * mid) * 10000`. Each walk consumes quote
notional separately on bids and asks, including a partial final level. Its cost is
`(buy VWAP - sell VWAP) / (2 * mid) * 10000`, including the spread. Insufficient depth
leaves the walk null and records a quality warning. A failed book leaves no sample
and records an error. Output reports current-run sample counts, times, medians and
linearly interpolated p75, with missing classes visible. Repeat sampling across
sessions; reruns of the same book timestamp do not duplicate the stored sample.

Fill `half_spread_bp`, `round_trip_bp` and `measured_from` in `config/costs.yaml`
from live measurements before any backtest. Record UTC span, source, count and
statistic; use the median quoted half-spread. Walks and p75 are diagnostics.
Binance and Bybit require their own named measurements: HL samples cannot stand in
for them. Verify the published fees. The base HL fee is 4.5 bp; HIP-3 conservatively
uses a 2x fee multiplier until deployer fees are verified. The stored round trip is
for the base fee; `for_backtest(..., hip3=True)` applies the multiplier to fees only.
Null costs block only the affected lookup through `Costs.for_backtest(asset_class, venue)`;
classes without a market on a venue may stay null. Update the changelog fingerprint
after filling measurements.

## Fixed choices and limitations

Threshold reasons are in the YAML; numeric thresholds are unchanged. Historical
periods have a data-derived start, not a 2026-12-07 cutoff. The future evaluator
computes and reports the first eligible evaluation time with its full available lookback in
stored data and ends at the run's supplied `now`. Forward periods start no earlier
than 2026-12-07, also requiring the full lookback. This step registers that contract;
it does not implement or run the evaluator. Top-level S2/S3 periods describe their
historical crypto spec; each primary spec has its own authoritative period.

| Setup | Primary test coverage |
|---|---|
| S1 | Historical crypto: hourly Coinalyze liquidations, Binance hourly OI (else explicitly named Coinalyze aggregate), Binance 1h candles. One OI source per coin through time. |
| S2 | Separate crypto historical and HIP-3 forward specs. Crypto uses hourly funding/OI and candles; HIP-3 uses 5-minute snapshots. Both require six hours of persistence and the baseline-distance filter. Crypto venue defaults: Binance 0.01%/8h, HL 0.00125%/h; both normalize to 0.0000125/hour. |
| S3 | Separate crypto historical hourly OI/candles and HIP-3 forward 5-minute snapshot specs, with unchanged lookback and listing-age rules. |
| S4 | Historical from each HIP-3 single stock's listing where HL backfilled hourly candles and HUD Friday/Monday daily closes exist. Require NYSE calendar and mapped cash reference. Use the latest candle available by Monday 09:00 New York. |
| S5 | Historical HIP-3 equity/index hourly `fundingHistory.premium` during NYSE cash hours. This is the venue's premium sample, not 5-minute mark/oracle. Grade the 5-minute mark/oracle version separately, forward. |
| S6 | Historical where settled HL and Binance funding exist for the same base. |
| S7 | Forward only, incubating; one primary spec each for crypto and equity_macro with control cohort comparison. |
| S8 | Forward only, incubating; cap flags cannot be reconstructed from history. |

All entries remain provisionally incubating until evidence is evaluated; this does
not prohibit historical testing. Historical eligibility is not a passing result.
No setup ships to Home until its registered test passes.

**Named limitation: historical_availability_assumption.** Include this name and
its meaning in every result. Non-revised venue-native history is assumed available
at observation timestamp plus one native interval (one hour for hourly rows, one
day for daily rows); settled funding and its premium are available at settlement
time. This covers Binance/Bybit/HL settled funding with premium, exchange candles,
Coinalyze hourly/daily aggregates, Binance OI history, Deribit DVOL and HUD daily
closes. v1 live snapshots without `ingested_at` are assumed available one hour
after `ts`. These are publication-lag assumptions, not verified ingestion times.
Use recorded availability otherwise. Still require data, universe membership and
wallet ranks available by trigger time, no later revisions, complete lookbacks and
no stale or missing observations. Do not carry this exception over to unknown
universe membership or wallet ranks. Settled funding may carry forward from its
settlement until the next settlement; never backdate it into its earning interval.
Report actual start, run `now`, sources, primary spec and version with each result.

S7 has one primary specification
per segment, self-contained thresholds and an identically treated control cohort.
S8 chooses positive premium as its one primary distortion; funding is secondary.
S3 grades volatility rather than a tradable price return and reports costs separately.
S4 grades the specified cash-direction prediction, not an executable Monday-entry
return. Cash-session comparisons require valid endpoints; missing data is ungradable,
not a substituted oracle, price or horizon. No primary test can pass on a secondary
horizon. Minimum sample size alone does not establish statistical power.
