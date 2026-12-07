# Hyperliquid API facts (verified 2026-12-07)

Checked live from kk-vps1 on 2026-12-07 between 08:25 and 08:40 UTC (a Monday; US cash
market closed), and against Hyperliquid's API docs page "Rate limits and user limits" the
same day. Plan rule 11 lists what must be verified before v2 relies on it. Recorded
responses used by the tests are in `tests_v2/fixtures/hl/`.

## Request weights (docs, 2026-12-07)

| Request | Weight |
|---|---|
| REST limit per IP | 1,200 per minute, all requests combined |
| `clearinghouseState`, `l2Book`, `allMids`, `orderStatus`, `spotClearinghouseState`, `exchangeStatus` | 2 |
| `userRole` | 60 |
| every other info request (`perpDexs`, `metaAndAssetCtxs`, `vaultDetails`, `perpsAtOpenInterestCap`, ...) | 20 |
| `userFills`, `userFillsByTime`, `userFunding`, `fundingHistory`, `recentTrades`, `historicalOrders`, `twapHistory`, `userTwapSliceFills(ByTime)` | 20 plus 1 per 20 items returned |
| `candleSnapshot` | 20 plus 1 per 60 items returned |

The plan's assumptions (2, 20, extra per 20 rows) hold. Two consequences for the budget:
- A full fills page (2,000 rows) costs 20 + 100 = 120, not 25. The event-driven tick fetch
  (a few new fills) stays near 21. After the step 4c cost follow-up, daily scoring rejects
  candidates using only this page: at most 120 per screen, with a seven-day cooldown.
  A survivor adds 2 per venue and 60 for an uncached role, plus any required fills pages.
  Stored hourly rates/positions normally replace userFunding paging; named missing-history
  fallbacks and followed/pinned wallets can still incur its per-page cost.
- `userRole` is 60, so vault and sub-account detection is cached per wallet (checked once,
  re-checked monthly), never called per tick.

The API does not return weight headers; the shared bucket counts weight from these rules,
including the per-row extra computed from the response length.

## Paging and coverage

- `userFillsByTime`: at most 2,000 fills per response, oldest first from `startTime`. Includes
  spot fills (coin `@107` and similar) and liquidation fills (a `liquidation` object, `dir`
  such as "Partial Borrow Liquidation"); perp scoring must drop spot coins (`@` prefix).
  Fields seen: coin, px, sz, side, time, startPosition, dir, closedPnl, hash, oid, crossed, fee,
  tid, cloid (optional), feeToken, twapId (null when not a TWAP). HIP-3 coins carry the dex
  prefix (`xyz:KORU`). Only the newest 10,000 fills per wallet are reachable (docs).
- `userFunding`: at most 500 rows per response, oldest first from `startTime`; page by the
  last `time`. One call covers every venue: the sample wallet's rows mixed `BTC`, `ETH` and
  `xyz:*` coins, so no `dex` parameter is needed. Row: time, hash, delta {type "funding",
  coin, usdc, szi, fundingRate, nSamples}.
- `fundingHistory` works for HIP-3 coins (`xyz:NVDA`: hourly rows with fundingRate and premium).
- `candleSnapshot` daily candles for `xyz:SP500` start 2026-03-18 (265 rows to date).

## Account value is per venue

`clearinghouseState` takes `dex` and returns that venue's margin summary only. Example: one
wallet showed account value 10,554 on the main venue (no positions) and 33,185 on `xyz`
(9 positions). A wallet's total account value is the sum over venues (plus spot, which v2
ignores). Positions must be read per venue: `dex: ""` for crypto, `dex: "xyz"` etc. for HIP-3.

## Websocket limits (docs)

- 10 connections per IP, 1,000 subscriptions, 10 unique users across user-specific
  subscriptions, 2,000 messages sent per minute.
- The trade stream needs about 280 `trades` subscriptions (every live HIP-3 market plus the
  top 30 crypto markets), well under 1,000, on one connection. User-specific subscriptions
  (`userFills`, `webData2`) are capped at 10 users, so following 100+ wallets must use REST
  polling, as the plan already does.
- Each trade names both wallets: `users` = [buyer, seller]; `side` is the aggressor side
  (B = buy). `recentTrades` returns the last 10 trades; a fresh `trades` subscription replays
  recent trades, so the stream dedupes on (coin, tid).

## How trade.xyz sets `oraclePx` when cash is closed

Not frozen at the cash close. Between 06:00 and 08:00 UTC on Monday 2026-12-07 (US cash
closed) the `xyz:NVDA` oracle moved 135.94 → 137.16 → 136.88, staying within about 0.07%
of the perp mark; `xyz:SP500` oracle tracked the mark within 0.01%. So off-hours the oracle
follows a live off-hours price (the perp or an external 24-hour feed), not Friday's close.
Consequences: premium (mark ÷ oracle − 1) is only meaningful as a cash-market premium
during US cash hours, which is how S5 is defined; the off-hours move must be measured
against the last cash close from the HUD (`cash_reference`), never against the oracle.

## Funding baseline on HIP-3

Many `xyz` markets report `funding` = 0.00000625 per hour exactly (0.000625%/h, about 5.5%
a year). That is the baseline. S2 and the funding panels treat it as "pinned at baseline".

## `perpsAtOpenInterestCap`

Works. With no `dex` it returns the main venue's capped coins (9 on 2026-12-07: CANTO, FTM,
JELLY, LOOM, RESOLV, RLB, SAGA, VINE, ZEREBRO). With `dex: "xyz"` it returns a list (empty
that day). `at_oi_cap` is therefore filled per venue each tick (weight 20 per venue), and S8
can proceed.

## Vault and sub-account detection

- `userRole` returns `{"role": "vault"}` for HLP, `{"role": "user"}` for an ordinary wallet,
  and `{"role": "subAccount", "data": {"master": "0x..."}}` for a sub-account. Weight 60.
- `vaultDetails` with `vaultAddress` returns name, leader, description and more for a vault.
- Rule: classify `vault` when `userRole` says vault; record the master of sub-accounts (an
  identity hint, shown on the profile; not merged).
