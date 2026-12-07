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

import json
import sys
from pathlib import Path
from datetime import datetime, timezone

import httpx
import pandas as pd

from collectors.common import DATA_DIR

INFO_URL = "https://api.hyperliquid.xyz/info"
LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
SNAPSHOT_DIR = DATA_DIR / "hl_snapshots"
LEADERBOARD_DIR = DATA_DIR / "hl_leaderboard"
HL_STATUS_PATH = Path(__file__).resolve().parents[1] / "logs" / "hl-status.json"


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


def collect_snapshots(client: httpx.Client, now: datetime, summary: dict) -> int:
    ts = pd.Timestamp(now).tz_convert("UTC").floor("h")
    rows, failed = [], []
    for dex in venues(client):
        try:
            rows.extend(snapshot_rows(client, dex, ts))
        except Exception as error:  # one venue failing must not lose the others
            failed.append(dex or "main")
            print(f"  hl venue failed: {dex or 'main'} ({type(error).__name__})")
    summary["venues_failed"] = failed
    if not rows:
        raise SystemExit("hl snapshots: no venue answered")
    frame = pd.DataFrame(rows)
    path = SNAPSHOT_DIR / f"{ts:%Y-%m}.parquet"
    if path.exists():
        existing = pd.read_parquet(path)
        frame = pd.concat([existing, frame], ignore_index=True)
        frame = frame.drop_duplicates(["venue", "instrument", "ts"], keep="last")
    _write_atomic(frame.sort_values(["ts", "venue", "instrument"]), path)
    current = pd.DataFrame(rows)
    summary.update(rows=len(current), venues=int(current["venue"].nunique()))
    print(f"  hl snapshots: {len(current)} markets on {current['venue'].nunique()} venues, "
          f"OI ${current['oi_usd'].sum() / 1e9:.2f}B")
    return len(current)


def collect_leaderboard(client: httpx.Client, now: datetime, force: bool = False) -> int:
    day = now.astimezone(timezone.utc).date()
    path = LEADERBOARD_DIR / f"{day:%Y-%m-%d}.parquet"
    if path.exists() and not force:
        return 0
    response = client.get(LEADERBOARD_URL, timeout=120)
    response.raise_for_status()
    rows = []
    observed = pd.Timestamp(now).tz_convert("UTC")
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


def run(client: httpx.Client, now: datetime, status_path=HL_STATUS_PATH,
        force: bool = False) -> None:
    """Record every outcome, including failures that still exit the collector."""
    path = Path(status_path)
    last_success = None
    try:
        previous = json.loads(path.read_text(encoding="utf-8"))
        last_success = previous.get("last_success_utc")
    except (OSError, ValueError, AttributeError):
        pass
    stamp = now.astimezone(timezone.utc).isoformat()
    status = {"last_attempt_utc": stamp, "last_success_utc": last_success,
              "ok": False, "snapshots": {"rows": 0, "venues": 0, "venues_failed": []},
              "leaderboard": {"status": "failed", "rows": 0}, "error": None}
    try:
        collect_snapshots(client, now, status["snapshots"])
        status.update(ok=True, last_success_utc=stamp)
        if status["snapshots"]["venues_failed"]:
            status["error"] = "Some snapshot venues failed"
        try:
            already_today = (LEADERBOARD_DIR / f"{now.astimezone(timezone.utc):%Y-%m-%d}.parquet").exists() and not force
            rows = collect_leaderboard(client, now, force=force)
            status["leaderboard"] = {
                "status": "already_today" if already_today else "written", "rows": rows}
        except Exception as error:
            reason = f"Leaderboard failed ({type(error).__name__})"
            status["error"] = reason
            print(f"  hl {reason}")
    except (Exception, SystemExit) as error:
        status["error"] = ("No snapshot venue answered" if isinstance(error, SystemExit)
                           else f"Snapshots failed ({type(error).__name__})")
        print(f"  hl {status['error']}")
        raise
    finally:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(status, indent=2), encoding="utf-8")
        temporary.replace(path)


def main() -> None:
    with httpx.Client(timeout=30, headers={"content-type": "application/json"}) as client:
        run(client, datetime.now(timezone.utc), force="--leaderboard" in sys.argv)


if __name__ == "__main__":
    main()
