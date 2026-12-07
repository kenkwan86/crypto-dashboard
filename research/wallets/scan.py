"""Find Hyperliquid wallets worth following, for crypto perps and for HIP-3 (equity, index,
commodity) perps separately. Prototype for the v2 plan's wallet section.

Candidates: the latest leaderboard snapshot (data/hl_leaderboard/) by 30-day PnL and ROI,
plus wallets seen trading HIP-3 markets (data/wallets/discovered.parquet, from discover.py).
For each candidate: 30 days of fills (userFillsByTime) and funding (userFunding), cached in
data/wallets/fills/<address>.parquet and data/wallets/funding/<address>.parquet.

Per wallet and segment (crypto = main venue, tradfi = HIP-3 venues) it computes realized
PnL net of fees and funding, round trips, win rate, profit factor, profitable-day share,
drawdown, best-trip share, maker share, TWAP share and trade frequency; classifies the wallet
(directional or mm_hft); and produces two rankings:

- tradytics_rule: Tradytics' published filter (positive 30-day PnL after fees, >= 5 closed
  positions, < 60% resting fills, no market makers or HFT), ranked by 30-day PnL.
- quality: directional wallets with enough trips and days, ranked by a composite that
  rewards consistency (Sharpe, profitable days, profit factor) and penalises one-hit PnL.

Run: python -m research.wallets.scan [--top 200] [--refresh-hours 12] [--positions 25]
Writes data/wallets/scores-<date>.parquet and data/wallets/report-<date>.md.
"""

from __future__ import annotations

import math
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import numpy as np
import pandas as pd

from collectors.common import DATA_DIR

INFO = "https://api.hyperliquid.xyz/info"
BASE = DATA_DIR / "wallets"
WINDOW_DAYS = 30
MAX_FILLS = 10_000          # Hyperliquid serves only the newest 10,000 fills per wallet
WEIGHT_PER_MIN = 900        # Hyperliquid allows 1,200 per minute per IP; keep headroom
SCREENED_PATH = DATA_DIR / "wallets" / "screened.parquet"
SCREENED: dict[str, str] = {}  # address -> reason (mm_hft pre-check)

def arg(name, default, cast=int):
    return cast(sys.argv[sys.argv.index(name) + 1]) if name in sys.argv else default


class Api:
    """Info endpoint client with a weight budget. Weights: clearinghouseState 2; fills
    and funding history 20 plus 1 per 20 items returned."""

    def __init__(self):
        self.client = httpx.Client(timeout=60)
        self.window: list[tuple[float, float]] = []

    def _spend(self, weight: float):
        now = time.monotonic()
        self.window = [(t, w) for t, w in self.window if now - t < 60]
        while sum(w for _, w in self.window) + weight > WEIGHT_PER_MIN:
            time.sleep(1)
            now = time.monotonic()
            self.window = [(t, w) for t, w in self.window if now - t < 60]
        self.window.append((now, weight))

    def post(self, body: dict, base_weight: float = 20, per_item: bool = True):
        self._spend(base_weight)
        for attempt in range(6):
            response = self.client.post(INFO, json=body)
            if response.status_code == 429:
                time.sleep(15 * (attempt + 1))
                continue
            response.raise_for_status()
            data = response.json()
            if per_item and isinstance(data, list):
                self._spend(len(data) / 20)
            return data
        raise RuntimeError("rate limited")


def paged(api: Api, kind: str, address: str, start_ms: int, cap: int) -> list[dict]:
    rows, cursor = [], start_ms
    while len(rows) < cap:
        page = api.post({"type": kind, "user": address, "startTime": cursor,
                         "aggregateByTime": False} if kind == "userFillsByTime"
                        else {"type": kind, "user": address, "startTime": cursor})
        if not page:
            break
        rows.extend(page)
        last = max(item["time"] for item in page)
        if len(page) < (2000 if kind == "userFillsByTime" else 500) or last + 1 <= cursor:
            break
        cursor = last + 1
    return rows


def fetch_wallet(api: Api, address: str, start_ms: int, refresh_hours: float) -> bool:
    fills_path = BASE / "fills" / f"{address}.parquet"
    funding_path = BASE / "funding" / f"{address}.parquet"
    if fills_path.exists() and time.time() - fills_path.stat().st_mtime < refresh_hours * 3600:
        return False
    # Cheap pre-check on the newest 2,000 fills: market makers and HFT bots are screened
    # out before paging their full history (they are the costliest wallets to fetch).
    newest = api.post({"type": "userFills", "user": address, "aggregateByTime": False})
    if newest:
        maker = sum(1 for x in newest if not x["crossed"]) / len(newest)
        span_days = (max(x["time"] for x in newest) - min(x["time"] for x in newest)) / 8.64e7
        per_day = len(newest) / max(span_days, 1 / 24)
        if maker >= 0.6 or (len(newest) >= 2000 and per_day >= 400):
            reason = f"maker {maker:.0%}" if maker >= 0.6 else f"{per_day:,.0f} fills/day"
            SCREENED[address] = reason
            return True
    fills = paged(api, "userFillsByTime", address, start_ms, MAX_FILLS)
    funding = paged(api, "userFunding", address, start_ms, 20_000)
    f = pd.DataFrame(fills)
    keep = ["time", "coin", "side", "px", "sz", "startPosition", "closedPnl", "fee", "crossed",
            "dir", "twapId", "oid", "tid"]
    f = f[[c for c in keep if c in f.columns]] if not f.empty else pd.DataFrame(columns=keep)
    g = pd.DataFrame([{"time": x["time"], "coin": x["delta"].get("coin"),
                       "usdc": float(x["delta"].get("usdc", 0))} for x in funding
                      if x.get("delta", {}).get("type") == "funding"])
    for path, frame in ((fills_path, f), (funding_path, g)):
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_parquet(path, index=False)
    return True


def segment_of(coin: str) -> str:
    return "tradfi" if ":" in coin else "crypto"


def round_trips(fills: pd.DataFrame) -> pd.DataFrame:
    """Group each coin's fills into trips from flat to flat (a flip closes one trip and
    opens the next). Trips already open at the window start are marked partial."""
    trips = []
    for coin, group in fills.sort_values(["time", "tid"]).groupby("coin"):
        current = None
        for row in group.itertuples(index=False):
            signed = row.sz if row.side == "B" else -row.sz
            after = row.startPosition + signed
            if current is None:
                current = {"coin": coin, "open_ms": row.time, "pnl": 0.0,
                           "partial": abs(row.startPosition) > 1e-12, "notional": 0.0}
            current["pnl"] += row.closedPnl - row.fee
            current["notional"] += row.px * row.sz
            flipped = row.startPosition * after < 0
            if abs(after) <= 1e-9 * max(1.0, abs(row.startPosition)) or flipped:
                current["close_ms"] = row.time
                trips.append(current)
                current = ({"coin": coin, "open_ms": row.time, "pnl": 0.0, "partial": False,
                            "notional": 0.0} if flipped else None)
        if current is not None:
            current["close_ms"] = None
            trips.append(current)
    return pd.DataFrame(trips)


def metrics(fills: pd.DataFrame, funding: pd.DataFrame, start: pd.Timestamp,
            truncated: bool) -> dict:
    out = {"fills": len(fills), "truncated": truncated}
    if fills.empty:
        return out
    notional = fills.px * fills.sz
    days = max((fills.time.max() - max(fills.time.min(), start.value // 10**6)) / 8.64e7, 1)
    out |= {
        "notional_usd": notional.sum(),
        "maker_share": float((~fills.crossed).mean()),
        "twap_share": float(fills.twapId.notna().mean()) if "twapId" in fills else 0.0,
        "fills_per_day": len(fills) / days,
        "fee_usd": fills.fee.sum(),
        "funding_usd": funding.usdc.sum() if not funding.empty else 0.0,
    }
    out["pnl_usd"] = fills.closedPnl.sum() - out["fee_usd"] + out["funding_usd"]
    trips = round_trips(fills)
    closed = trips[trips.close_ms.notna()] if not trips.empty else trips
    wins = closed[closed.pnl > 0].pnl.sum() if len(closed) else 0.0
    losses = -closed[closed.pnl < 0].pnl.sum() if len(closed) else 0.0
    out |= {
        "trips_closed": len(closed),
        "win_rate": float((closed.pnl > 0).mean()) if len(closed) else np.nan,
        "profit_factor": wins / losses if losses > 0 else (np.inf if wins > 0 else np.nan),
        "median_hold_h": float(((closed.close_ms - closed.open_ms) / 3.6e6).median())
        if len(closed) else np.nan,
        "best_trip_share": float(closed.pnl.max() / wins) if wins > 0 else np.nan,
        "open_trips": int(trips.close_ms.isna().sum()) if not trips.empty else 0,
    }
    daily = (fills.assign(day=pd.to_datetime(fills.time, unit="ms").dt.floor("D"),
                          net=fills.closedPnl - fills.fee).groupby("day").net.sum())
    if not funding.empty:
        daily = daily.add(funding.assign(day=pd.to_datetime(funding.time, unit="ms").dt.floor("D"))
                          .groupby("day").usdc.sum(), fill_value=0)
    full = daily.reindex(pd.date_range(daily.index.min(), daily.index.max(), freq="D"), fill_value=0)
    equity = full.cumsum()
    out |= {
        "days_active": int((daily != 0).sum()),
        "profitable_day_share": float((daily > 0).mean()),
        "max_drawdown_usd": float((equity.cummax() - equity).max()),
        "sharpe": float(full.mean() / full.std() * math.sqrt(365)) if full.std() > 0 else np.nan,
    }
    return out


def classify(m: dict) -> str:
    if m.get("fills", 0) == 0:
        return "inactive"
    if m["truncated"] or m["maker_share"] >= 0.6 or m["fills_per_day"] >= 400:
        return "mm_hft"
    return "directional"


def positions(api: Api, address: str, venues: list[str]) -> list[dict]:
    rows = []
    for dex in venues:
        state = api.post({"type": "clearinghouseState", "user": address, "dex": dex},
                         base_weight=2, per_item=False)
        for item in state.get("assetPositions", []):
            p = item["position"]
            rows.append({"address": address, "coin": p["coin"], "size": float(p["szi"]),
                         "notional_usd": float(p["positionValue"]) * np.sign(float(p["szi"])),
                         "entry_px": float(p["entryPx"]), "upnl_usd": float(p["unrealizedPnl"]),
                         "leverage": p["leverage"]["value"],
                         "liq_px": float(p["liquidationPx"]) if p.get("liquidationPx") else None})
    return rows


def main() -> None:
    top = arg("--top", 200)
    refresh_hours = arg("--refresh-hours", 12.0, float)
    show_positions = arg("--positions", 25)
    now = pd.Timestamp.now(tz="UTC")
    start = now - pd.Timedelta(days=WINDOW_DAYS)
    start_ms = start.value // 10**6

    board = pd.read_parquet(sorted((DATA_DIR / "hl_leaderboard").glob("*.parquet"))[-1])
    eligible = board[(board.account_value >= 10_000) & (board.month_pnl > 0)]
    by_pnl = eligible.nlargest(top, "month_pnl")
    by_roi = eligible[eligible.month_pnl >= 25_000].nlargest(top // 4, "month_roi")
    candidates = set(by_pnl.address) | set(by_roi.address)
    discovered_path = BASE / "discovered.parquet"
    if discovered_path.exists():
        seen = pd.read_parquet(discovered_path)
        seen = seen[seen.notional_usd >= 25_000].merge(eligible, on="address")
        candidates |= set(seen.nlargest(top, "month_pnl").address)
    candidates = sorted(candidates)
    print(f"{len(candidates)} candidates", flush=True)

    if SCREENED_PATH.exists():
        old = pd.read_parquet(SCREENED_PATH)
        fresh = old[old.screened_at > now - pd.Timedelta(hours=refresh_hours)]
        SCREENED.update(dict(zip(fresh.address, fresh.reason)))
    api = Api()
    for i, address in enumerate(candidates, 1):
        if address in SCREENED:
            continue
        try:
            fetched = fetch_wallet(api, address, start_ms, refresh_hours)
        except Exception as error:
            print(f"  {address}: fetch failed {str(error)[:80]}", flush=True)
            continue
        if fetched and i % 10 == 0:
            print(f"  fetched {i}/{len(candidates)}", flush=True)

    pd.DataFrame([{"address": a, "reason": r, "screened_at": now} for a, r in SCREENED.items()]
                 ).to_parquet(SCREENED_PATH, index=False)
    rows = []
    for address in candidates:
        if address in SCREENED:
            continue
        fills_path = BASE / "fills" / f"{address}.parquet"
        if not fills_path.exists():
            continue
        fills = pd.read_parquet(fills_path)
        funding = pd.read_parquet(BASE / "funding" / f"{address}.parquet")
        for col in ("px", "sz", "startPosition", "closedPnl", "fee"):
            fills[col] = fills[col].astype(float) if len(fills) else fills[col]
        truncated = len(fills) >= MAX_FILLS and fills.time.min() > start_ms + 3.6e6
        all_m = metrics(fills, funding, start, truncated)
        wallet_class = classify(all_m)
        lb = board[board.address == address].iloc[0]
        for segment in ("crypto", "tradfi"):
            seg_f = fills[fills.coin.map(segment_of) == segment] if len(fills) else fills
            seg_g = funding[funding.coin.map(segment_of) == segment] if len(funding) else funding
            m = metrics(seg_f, seg_g, start, truncated)
            if m["fills"] == 0:
                continue
            rows.append({"address": address, "segment": segment, "wallet_class": wallet_class,
                         "account_value": lb.account_value, "lb_month_pnl": lb.month_pnl,
                         "lb_alltime_pnl": lb.allTime_pnl, "display_name": lb.display_name, **m})
    scores = pd.DataFrame(rows)
    scores["tradytics_rule"] = ((scores.pnl_usd > 0) & (scores.trips_closed >= 5)
                                & (scores.maker_share < 0.6) & (scores.wallet_class == "directional"))
    q = scores[(scores.wallet_class == "directional") & (scores.trips_closed >= 10)
               & (scores.days_active >= 5) & (scores.pnl_usd >= 5_000)].copy()
    parts = {
        "sharpe": q.sharpe, "profitable_day_share": q.profitable_day_share,
        "profit_factor": q.profit_factor.clip(upper=10), "log_pnl": np.log10(q.pnl_usd),
        "not_one_hit": 1 - q.best_trip_share.fillna(1),
        "dd_ratio": -(q.max_drawdown_usd / q.pnl_usd),
    }
    q["quality"] = sum(v.groupby(q.segment).rank(pct=True) for v in parts.values()) / len(parts)
    scores = scores.merge(q[["address", "segment", "quality"]], on=["address", "segment"],
                          how="left")

    day = now.strftime("%Y-%m-%d")
    scores.to_parquet(BASE / f"scores-{day}.parquet", index=False)

    lines = [f"# Hyperliquid wallets worth following, {day}",
             "",
             f"Window: last {WINDOW_DAYS} days to {now:%Y-%m-%d %H:%M} UTC. "
             f"{len(candidates)} candidates, {scores.address.nunique()} with fills. "
             "PnL is realized, net of fees and funding. Prototype: see research/wallets/scan.py.",
             f"Screened out as market maker or HFT before full fetch: {sum(a in SCREENED for a in candidates)}.",
             "", "Wallet classes among fully scored: " + ", ".join(f"{k} {v}" for k, v in
                                                scores.drop_duplicates('address').wallet_class
                                                .value_counts().items()), ""]
    position_rows = []
    for segment, title in (("crypto", "Crypto perps (main venue)"),
                           ("tradfi", "Equity, index and commodity perps (HIP-3)")):
        seg = scores[scores.segment == segment]
        best = seg.dropna(subset=["quality"]).nlargest(15, "quality")
        lines += [f"## {title}: quality ranking", "",
                  "| # | wallet | PnL 30d | trips | win % | PF | profit days % | Sharpe | best-trip share | maker % | hold h | acct value |",
                  "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        for n, r in enumerate(best.itertuples(), 1):
            lines.append(f"| {n} | `{r.address}` | ${r.pnl_usd:,.0f} | {r.trips_closed} | "
                         f"{r.win_rate:.0%} | {'inf' if r.profit_factor == np.inf else f'{r.profit_factor:.1f}'} | "
                         f"{r.profitable_day_share:.0%} | {r.sharpe:.1f} | {r.best_trip_share:.0%} | "
                         f"{r.maker_share:.0%} | {r.median_hold_h:.1f} | ${r.account_value:,.0f} |")
        trad = seg[seg.tradytics_rule].nlargest(10, "pnl_usd")
        lines += ["", f"Tradytics rule, top 10 by 30-day PnL: " + ", ".join(
            f"`{a[:10]}…` ${p:,.0f}" for a, p in zip(trad.address, trad.pnl_usd)), ""]
        for address in best.address.head(show_positions):
            venues = [""] if segment == "crypto" else sorted(
                {c.split(":")[0] for c in pd.read_parquet(BASE / "fills" / f"{address}.parquet").coin
                 if ":" in c})
            try:
                position_rows += [p | {"segment": segment} for p in positions(api, address, venues)]
            except Exception as error:
                print(f"  positions {address}: {str(error)[:80]}", flush=True)
    pos = pd.DataFrame(position_rows)
    if not pos.empty:
        pos.to_parquet(BASE / f"positions-{day}.parquet", index=False)
        lines += ["## What the top wallets hold now (net notional, top 15 markets per segment)", ""]
        for segment in ("crypto", "tradfi"):
            p = pos[pos.segment == segment]
            if p.empty:
                continue
            agg = (p.groupby("coin").agg(net_usd=("notional_usd", "sum"),
                                         long_wallets=("size", lambda s: int((s > 0).sum())),
                                         short_wallets=("size", lambda s: int((s < 0).sum())))
                   .assign(gross=lambda d: d.net_usd.abs()).nlargest(15, "gross"))
            lines += [f"**{segment}**", "", "| market | net notional | long wallets | short wallets |",
                      "|---|---|---|---|"]
            lines += [f"| {c} | ${r.net_usd:,.0f} | {r.long_wallets} | {r.short_wallets} |"
                      for c, r in agg.iterrows()] + [""]
    (BASE / f"report-{day}.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"wrote {BASE / f'report-{day}.md'}", flush=True)


if __name__ == "__main__":
    main()
