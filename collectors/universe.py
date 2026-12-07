"""Build the top-50 perp universe, ranked by Binance USDT-perp 24h quote volume.

Run: python -m collectors.universe
Writes data/universe.parquet with one row per base asset and the ccxt symbol
for each exchange that lists it (NaN when not listed).
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pandas as pd
import ccxt

from collectors.common import load_environment, DATA_DIR

UNIVERSE_SIZE = 50
# Bases that are stablecoins or exchange-wrapped duplicates, not tradeable theses.
EXCLUDED_BASES = {"USDC", "FDUSD", "TUSD", "DAI", "USDP", "EURI", "USD1", "BFUSD"}


def build_universe() -> pd.DataFrame:
    binance = ccxt.binanceusdm()
    bybit = ccxt.bybit()
    # spot market parsing is broken in ccxt 4.x for hyperliquid; we only need swaps
    hyperliquid = ccxt.hyperliquid({"options": {"fetchMarkets": {"types": ["swap"]}}})

    binance_markets = binance.load_markets()
    tickers = binance.fetch_tickers()

    rows = []
    for symbol, market in binance_markets.items():
        if not market.get("swap") or market.get("quote") != "USDT" or not market.get("active"):
            continue
        info = market.get("info") or {}
        # Binance also lists tokenized stocks/commodities as perps; keep crypto only.
        if info.get("underlyingType") != "COIN":
            continue
        # Delisting perps go SETTLING/CLOSED and reject fetch_open_interest (-4108).
        if info.get("status") != "TRADING":
            continue
        base = market["base"]
        if base in EXCLUDED_BASES:
            continue
        ticker = tickers.get(symbol)
        if not ticker:
            continue
        rows.append({"base": base, "binance_symbol": symbol, "quote_volume": ticker.get("quoteVolume") or 0})

    df = pd.DataFrame(rows).sort_values("quote_volume", ascending=False)
    df = df.drop_duplicates(subset="base").head(UNIVERSE_SIZE).reset_index(drop=True)

    bybit_markets = bybit.load_markets()
    hl_markets = hyperliquid.load_markets()
    bybit_by_base = {m["base"]: s for s, m in bybit_markets.items() if m.get("swap") and m.get("quote") == "USDT" and m.get("active")}
    hl_by_base = {m["base"]: s for s, m in hl_markets.items() if m.get("swap") and m.get("active")}

    df["bybit_symbol"] = df["base"].map(bybit_by_base)
    df["hyperliquid_symbol"] = df["base"].map(hl_by_base)
    df["rank"] = df.index + 1
    return df


def record_universe(frame: pd.DataFrame, now: pd.Timestamp | None = None) -> None:
    """Record membership from when it is observed, never backdate a new universe."""
    now = pd.Timestamp.now(tz='UTC') if now is None else now
    directory = DATA_DIR / 'universe_history'
    directory.mkdir(parents=True, exist_ok=True)
    # Separate immutable observations; no modification of past membership.
    previous = sorted(directory.glob('*.parquet'))
    if previous:
        old = pd.read_parquet(previous[-1]).drop(columns=['effective_at'])
        fields = ['base','binance_symbol','bybit_symbol','hyperliquid_symbol']
        if old[fields].sort_values('base').reset_index(drop=True).equals(frame[fields].sort_values('base').reset_index(drop=True)):
            return
    path = directory / (now.strftime('%Y%m%dT%H%M%S%fZ') + '.parquet')
    temporary = path.with_suffix('.tmp')
    frame.assign(effective_at=now).to_parquet(temporary, index=False)
    temporary.replace(path)


REQUIRED_COLUMNS = {
    "rank", "base", "binance_symbol", "bybit_symbol", "hyperliquid_symbol", "quote_volume",
}


def save_status(path: Path, now: pd.Timestamp, *, ok: bool, rows=None,
                added=None, removed=None) -> None:
    """Publish the outcome without source payloads or exception messages."""
    try:
        last = json.loads(path.read_text(encoding="utf-8")).get("last_success_utc")
    except (OSError, ValueError, AttributeError):
        last = None
    stamp = now.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {"last_attempt_utc": stamp, "last_success_utc": stamp if ok else last,
            "ok": ok, "rows": rows, "added": added or [], "removed": removed or []}
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(body, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def rebuild(now: pd.Timestamp, status_path: Path = Path("logs/universe-status.json")) -> int:
    """Validate before replacing the current universe; retain the first backup per UTC day."""
    path = DATA_DIR / "universe.parquet"
    temporary = path.with_suffix(".tmp")
    rows = None
    added, removed = [], []
    ok = False
    try:
        df = build_universe()
        rows = len(df)
        if not REQUIRED_COLUMNS.issubset(df.columns):
            raise ValueError("Missing required universe columns")
        if rows < 40:
            raise ValueError("Universe has fewer than 40 rows")
        old_bases = set(pd.read_parquet(path)["base"]) if path.exists() else set()
        new_bases = set(df["base"])
        added = sorted(new_bases - old_bases)
        removed = sorted(old_bases - new_bases)
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        df.to_parquet(temporary, index=False)
        if path.exists():
            history = DATA_DIR / "universe-history"
            history.mkdir(parents=True, exist_ok=True)
            backup = history / (now.tz_convert("UTC").strftime("%Y-%m-%d") + ".parquet")
            if not backup.exists():
                backup_tmp = backup.with_suffix(".tmp")
                try:
                    shutil.copyfile(path, backup_tmp)
                    backup_tmp.replace(backup)
                finally:
                    backup_tmp.unlink(missing_ok=True)
        temporary.replace(path)
        record_universe(df, now)
        ok = True
        print(f"universe: {rows} bases -> {path}")
        print(f"  added: {', '.join(added) or '(none)'}")
        print(f"  removed: {', '.join(removed) or '(none)'}")
    except Exception as exc:
        # API exception text can contain credentials or response bodies.
        print(f"universe rebuild FAILED ({type(exc).__name__}); rows={rows}")
    finally:
        temporary.unlink(missing_ok=True)
        save_status(status_path, now, ok=ok, rows=rows,
                    added=added if ok else [], removed=removed if ok else [])
    return 0 if ok else 1


def main() -> int:
    now = pd.Timestamp.now(tz="UTC")
    try:
        load_environment()
    except Exception as exc:
        print(f"universe environment FAILED ({type(exc).__name__})")
        save_status(Path("logs/universe-status.json"), now, ok=False)
        return 1
    return rebuild(now)


if __name__ == "__main__":
    raise SystemExit(main())
