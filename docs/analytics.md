# Analytics

Data flows from whole-observation parquet loaders in `analytics/data_access.py`
through daily panels and specialized metrics into `analytics/snapshot.py`.
Importing analytics no longer loads the local environment file.

## Observation reconciliation

Readers select one complete row per `collectors.common.TABLE_KEYS` key. For funding,
a `kind = 'settled'` row first wins over a `kind = 'live'` sample at the same key
(rows written before 2026-10-15 have no kind and rank between them). Then a newer
`ingested_at` wins; records without that metadata rank last. Remaining ties use
descending filename and file row number. This legacy rule is deterministic, not
proof that one source is correct. `_legacy`, `_source_file` and `_duplicate_count`
carry provenance. Duplicate counts include identical copies. Existing parquet
files are not migrated or rewritten by readers.

Daily funding (`load_daily_funding()`, used by `funding_zscores()`) is one venue
and one fixed set of sampling hours for all history: Binance rows at UTC hours
00, 08 and 16 only, each normalized with `rate * 8 / interval_h`, averaged per
`(symbol, UTC day)`; `observed_at` is the latest included row. Every Binance
funding schedule (1h, 2h, 4h, 8h) settles at those hours, so the filter does not
depend on historical `interval_h` labels. Other venues and Binance live samples
at other hours do not change the value. Before 2026-08-25 only Binance has
history, so this keeps the series on one definition across that date. Known
residuals: rows written before 2026-10-15 carry no `kind`, so an old live sample
that replaced a settled value at 00/08/16 UTC stays in history (new writes keep the
settled value); and the per-8h scaling uses the stored `interval_h`, so a wrong
historical label scales that row wrongly.
`load_funding()` (all venues averaged per timestamp) remains for other callers;
cross-venue work stays in `analytics/funding_basis.py`.
Missing/nonpositive intervals are excluded. OI is never summed
with the Coinalyze aggregate. Each coin's analytical OI source is fixed at the
first source to reach 90 observed daily values, preferring Binance on a tie;
values before selection remain unavailable. This avoids selecting past sources
using future depth. Historical corrections can still change selection.

## Daily panels and history

Panels exclude the current UTC day. Funding and OI fill at most three days;
price momentum and research returns do not fill missing closing prices. A daily
closing price needs the closed 23:00 candle; the `hours` field separately tracks
intraday coverage, so a missing earlier candle does not discard a known close.
Momentum uses 30-day returns; OI uses 7-day percentage changes. z30/z90/z365
require half their respective daily window and do not divide by zero variance.

The regime remains the mean of six available, clipped components: funding z90,
funding-level percentile, OI-change z90, momentum z90, breadth and BTC DVOL rank.
`n_components` is retained. `universe_recorded` flags days supported by an actual
membership snapshot. Membership before the first snapshot remains unknown;
legacy backfills have no historical availability timestamp. Neither issue is
represented as solved by the new signal calculations.

## Shared snapshot and health

`analytics/health.py` compares each expected coin/source pair with its latest
observation, distinguishing healthy, stale, missing, future timestamp and inactive.
Expectations come from the current universe, with BTC/ETH for options. Thresholds
are 3h for hourly tables and 30h for daily options collection.

`analytics/snapshot.py` joins actual completed-day input timestamps and source
coverage onto each coin. Current rankings require active membership, required
history, completed-day inputs, and healthy relevant feeds. A completed-day input
(funding, OI, price) is fresh when its observation falls inside the latest
completed UTC day (`observed_at >= now.floor('D') - 1 day`, not in the future);
otherwise the row is `stale`. It is no longer a fixed 24h age, which marked
every coin stale from 23:00 to 24:00 UTC. The `*_age_h` columns still show the
actual age. Funding provenance (`funding_observed_at`) is the latest included
Binance settlement row before the cutoff, and the funding feed check uses only
Binance `details` rows; the `partial venues` rule and the `funding_venues` /
`expected_funding_venues` columns were removed. Intraday inputs (DVOL, options
term structure) keep the 24h rule in `briefing_facts`. Excluded rows keep a reason. Daily 1d/7d changes
use exact calendar dates. A per-build query cache avoids repeated reads without
persisting results across data updates; Streamlit caches the snapshot for 900s.

Briefing facts are gated before model invocation. Historical charts remain
accessible even when the current assessment is unavailable. Legacy options with
unknown capture time are excluded from the current briefing.

## Options

New chain snapshots retain actual capture timestamps, with `snapshot_day` separate.
Deltas use Black-Scholes mark IV. RR25 interpolates call/put IV only when observed
deltas bracket +/-0.25; no silent endpoint extrapolation. Expiries under two days
are excluded. IV is percent; option OI is contracts. Legacy day-labelled snapshot
capture times cannot be reconstructed and remain explicitly marked.

## Validation

Run `python -m unittest discover -s tests -v`. Tests use synthetic parquet and
mocked services, never production writes or local secret files. CI runs the same
suite. Real data can be inspected through analytics without credentials.

## v2 DuckDB port (step 2c)

`src/cdash/analytics/` keeps the v1 formulas and context labels. Migration 0005
adds six `v1_*` views with the v1 schema and separate private provenance views.
0003 and 0004 were already used by the importer. Main-venue Hyperliquid OI uses
only observations whose UTC minute is zero; funding comes only from `funding`.
Migration 0007 limits HL rows to v1's own OI/funding imports (including merged
contributors), or native rows whose instrument has any recorded universe membership.
Phase-0-only imports remain available in the native store, outside these views.
Migration 0008 records reconciled options input order and restores it on reads:
the unchanged ATM formula can choose different IVs for equal-distance call/put ties
if a keyed write or join rearranges rows. Reimport populates order on existing imports.
HIP-3 is excluded. Symbols retain `legacy_symbol`, falling back to `base`.
The loaders report `import_source` (or `cdash`), unknown legacy ingestion times,
and zero duplicate counts: the keyed store has already reconciled writer rows.

`read_session(paths, now=...)` binds one read-only UTC transaction and query cache.
`run(paths, now)` returns the output frames and snapshot facts for parity and
publication; the CLI prints their row counts with source and as-of time:

```sh
CDASH_DATA=/tmp/cdash-review .venv/bin/cdash validate
CDASH_DATA=/tmp/cdash-review .venv/bin/cdash import v1 --source /path/to/frozen-v1
CDASH_DATA=/tmp/cdash-review .venv/bin/cdash analytics run --as-of 2026-12-07T09:51:00Z
.venv/bin/python -m pytest -q
.venv/bin/ruff check .
```

The as-of clock is bound at the storage-session boundary; the existing freshness
parameters remain available. Observation timestamps are cut off at that time;
this does not reconstruct unavailable historical ingestion times. Current
membership comes from the latest recorded universe at or before that time.
Daily membership uses recorded effective times, excluding the importer's
`universe-history` backup observations (v1 read only `universe_history`). No
membership record means an empty current universe and unknown historical
membership, not an inferred universe from every instrument ever observed.
The standalone regime cache was dropped: no consumer reads it.

Test disposition (original assertions retained in the ported cases):

- `test_funding_daily`: all seven cases; `test_staleness`: all five cases.
- `test_minor_fixes`: all six funding-kind cases and the whole-row volatility
  case. Writer fixtures now insert keyed v2 rows; the collector-call case was
  already ported in step 2a.
- `test_liquidation_fill`: both quiet-market health/daily-total cases, using
  synthetic stored hourly rows. Its six source-parser cases belong to step 2a.
- `test_contracts`: five loader/health/empty-store cases and nine signal cases.
  Membership/no-backdating is adapted separately to keyed membership writes;
  duplicate-file count assertions do not apply to DuckDB.
- Not recopied from `test_contracts`: complete-row duplicate counts, legacy
  writer-file ordering, and parquet writer provenance/idempotence are importer
  and writer contracts covered in steps 2a/2b. Catch-up, actual options capture,
  collector import-without-secrets and collection outcome are source contracts
  covered in 2a. Briefing file writing/comparison remains for the briefing phase.
- Added view-schema/read-only checks, HL hourly/source/HIP-3 checks, connection
  reuse/cache/cutoff checks, empty CLI/date validation, and a populated synthetic
  run through every requested output. All fixtures write only temporary roots.

The frozen v1 import and analytics CLI completed in a temporary root at as-of
2026-12-07 09:51 UTC. Numerical v1/v2 parity remains step 2d's gate.

### Frozen parity (step 2d)

`cdash parity v1 --v1-data /path/to/frozen-copy --as-of 2026-12-07T09:00:00Z
--report /tmp/report.md` imports into a fresh temporary root and compares every
output in `compute_outputs`, including nested snapshot facts. It rejects the live
v1 data path and aliases. No source files or live stores are written.
The frozen copy supplies all latest-data inputs on both sides; as-of binds clocks
and date labels. Normal analytics runs still filter observations at as-of.
Migration 0006 preserves the undated current v1 universe separately from membership
history, until superseded by a newer native universe observation.
Floats use relative 1e-9 or absolute 1e-12 tolerance, counts are exact, and NaNs match.
The exact scalar exceptions in `config/parity_known_differences.yaml` retain known
results in the report: keyed v2 storage cannot reproduce counts of superseded copies
in v1 writer files. Any other mismatch makes the command exit nonzero.
