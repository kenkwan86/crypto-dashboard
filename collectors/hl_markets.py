"""Hyperliquid snapshots that cannot be backfilled later (v2 plan, phase 0).

1. Every market on every Hyperliquid perp venue (the main venue and the HIP-3 venues such
   as trade.xyz): mark, oracle, open interest, funding, premium, 24h volume. Hyperliquid
   has no open-interest history endpoint, so OI history exists only from collection.
   Written to data/hl_snapshots/<YYYY-MM>.parquet, one row per (instrument, ts).
2. Once a day (first run after 00:00 UTC), the public leaderboard: every wallet's account
   value and day/week/month/all-time PnL, ROI and volume. Only the current state is
   published, so its history also exists only from collection.
   Written to data/hl_leaderboard/<YYYY-MM-DD>.parquet.

Run: python -m collectors.hl_markets [--leaderboard]
"""

from __future__ import annotations

import sys
from datetime import datetime, timezone

import httpx
import pandas as pd

from collectors.common import DATA_DIR

INFO_URL = "https://api.hyperliquid.xyz/info"
LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
SNAPSHOT_DIR = DATA_DIR / "hl_snapshots"
LEADERBOARD_DIR = DATA_DIR / "hl_leaderboard"


def _float(value):
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _write_atomic(frame: pd.DataFrame, path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".parquet.tmp")
    frame.to_parquet(temp, index=False)
    temp.replace(path)


def venues(client: httpx.Client) -> list[str]:
    """'' is the main venue; the rest are HIP-3 venue names."""
    response = client.post(INFO_URL, json={"type": "perpDexs"})
    response.raise_for_status()
    return ["" if item is None else item["name"] for item in response.json()]


def snapshot_rows(client: httpx.Client, dex: str, ts: pd.Timestamp) -> list[dict]:
    response = client.post(INFO_URL, json={"type": "metaAndAssetCtxs", "dex": dex})
    response.raise_for_status()
    meta, contexts = response.json()
    rows = []
    for asset, ctx in zip(meta["universe"], contexts):
        mark = _float(ctx.get("markPx"))
        oi = _float(ctx.get("openInterest"))
        rows.append({
            "ts": ts, "venue": dex or "main", "instrument": asset["name"],
            "delisted": bool(asset.get("isDelisted", False)),
            "max_leverage": asset.get("maxLeverage"),
            "mark_px": mark, "oracle_px": _float(ctx.get("oraclePx")),
            "mid_px": _float(ctx.get("midPx")), "prev_day_px": _float(ctx.get("prevDayPx")),
            "open_interest": oi,
            "oi_usd": oi * mark if oi is not None and mark is not None else None,
            "funding_1h": _float(ctx.get("funding")), "premium": _float(ctx.get("premium")),
            "day_ntl_vlm": _float(ctx.get("dayNtlVlm")),
        })
    return rows


def collect_snapshots(client: httpx.Client) -> int:
    ts = pd.Timestamp.now(tz="UTC").floor("h")
    rows, failed = [], []
    for dex in venues(client):
        try:
            rows.extend(snapshot_rows(client, dex, ts))
        except Exception as error:  # one venue failing must not lose the others
            failed.append(f"{dex or 'main'}: {str(error)[:80]}")
    for item in failed:
        print(f"  hl venue failed: {item}")
    if not rows:
        raise SystemExit("hl snapshots: no venue answered")
    frame = pd.DataFrame(rows)
    path = SNAPSHOT_DIR / f"{ts:%Y-%m}.parquet"
    if path.exists():
        existing = pd.read_parquet(path)
        frame = pd.concat([existing, frame], ignore_index=True)
        frame = frame.drop_duplicates(["venue", "instrument", "ts"], keep="last")
    _write_atomic(frame.sort_values(["ts", "venue", "instrument"]), path)
    current = frame[frame["ts"] == ts]
    print(f"  hl snapshots: {len(current)} markets on {current['venue'].nunique()} venues, "
          f"OI ${current['oi_usd'].sum() / 1e9:.2f}B")
    return len(current)


def collect_leaderboard(client: httpx.Client, force: bool = False) -> int:
    day = datetime.now(timezone.utc).date()
    path = LEADERBOARD_DIR / f"{day:%Y-%m-%d}.parquet"
    if path.exists() and not force:
        return 0
    response = client.get(LEADERBOARD_URL, timeout=120)
    response.raise_for_status()
    rows = []
    observed = pd.Timestamp.now(tz="UTC")
    for item in response.json()["leaderboardRows"]:
        row = {"observed_at": observed, "address": item["ethAddress"].lower(),
               "account_value": _float(item.get("accountValue")),
               "display_name": item.get("displayName")}
        for window, perf in item.get("windowPerformances", []):
            for field in ("pnl", "roi", "vlm"):
                row[f"{window}_{field}"] = _float(perf.get(field))
        rows.append(row)
    _write_atomic(pd.DataFrame(rows), path)
    print(f"  hl leaderboard: {len(rows)} wallets")
    return len(rows)


def main() -> None:
    with httpx.Client(timeout=30, headers={"content-type": "application/json"}) as client:
        collect_snapshots(client)
        try:
            collect_leaderboard(client, force="--leaderboard" in sys.argv)
        except Exception as error:
            print(f"  hl leaderboard failed: {str(error)[:160]}")


if __name__ == "__main__":
    main()
