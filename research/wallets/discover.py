"""Collect wallet addresses that trade Hyperliquid HIP-3 (equity, index, commodity) perps
by listening to the public trade stream of every HIP-3 market for a while.

Run: python -m research.wallets.discover --minutes 20
Writes data/wallets/discovered.parquet (address, trades, notional_usd, markets, last_seen).
"""
import asyncio, json, sys, time
from collections import defaultdict

import httpx
import pandas as pd
import websockets

from collectors.common import DATA_DIR

INFO = "https://api.hyperliquid.xyz/info"
WS = "wss://api.hyperliquid.xyz/ws"
OUT = DATA_DIR / "wallets" / "discovered.parquet"


def hip3_markets() -> list[str]:
    with httpx.Client(timeout=30) as c:
        dexes = [d["name"] for d in c.post(INFO, json={"type": "perpDexs"}).json() if d]
        coins = []
        for dex in dexes:
            meta, ctxs = c.post(INFO, json={"type": "metaAndAssetCtxs", "dex": dex}).json()
            coins += [a["name"] for a, x in zip(meta["universe"], ctxs)
                      if not a.get("isDelisted") and float(x.get("dayNtlVlm") or 0) > 0]
        return coins


async def listen(coins: list[str], seconds: float) -> dict:
    seen = defaultdict(lambda: {"trades": 0, "notional_usd": 0.0, "markets": set(), "last_seen": 0})
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            async with websockets.connect(WS, ping_interval=20, max_size=2**23) as ws:
                for coin in coins:
                    await ws.send(json.dumps({"method": "subscribe",
                                              "subscription": {"type": "trades", "coin": coin}}))
                while time.monotonic() < deadline:
                    try:
                        msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=30))
                    except asyncio.TimeoutError:
                        continue
                    if msg.get("channel") != "trades":
                        continue
                    for t in msg["data"]:
                        notional = float(t["px"]) * float(t["sz"])
                        for user in t.get("users", []):
                            s = seen[user.lower()]
                            s["trades"] += 1; s["notional_usd"] += notional
                            s["markets"].add(t["coin"]); s["last_seen"] = max(s["last_seen"], t["time"])
        except Exception as error:
            print("ws reconnect:", str(error)[:120], flush=True)
            await asyncio.sleep(5)
    return seen


def main():
    minutes = float(sys.argv[sys.argv.index("--minutes") + 1]) if "--minutes" in sys.argv else 20
    coins = hip3_markets()
    print(f"listening to {len(coins)} HIP-3 markets for {minutes:.0f} min", flush=True)
    seen = asyncio.run(listen(coins, minutes * 60))
    rows = [{"address": a, "trades": s["trades"], "notional_usd": s["notional_usd"],
             "markets": ",".join(sorted(s["markets"])),
             "last_seen": pd.Timestamp(s["last_seen"], unit="ms", tz="UTC")} for a, s in seen.items()]
    new = pd.DataFrame(rows)
    if OUT.exists():  # accumulate across runs
        old = pd.read_parquet(OUT)
        new = (pd.concat([old, new]).groupby("address", as_index=False)
               .agg(trades=("trades", "sum"), notional_usd=("notional_usd", "sum"),
                    markets=("markets", lambda x: ",".join(sorted(set(",".join(x).split(","))))),
                    last_seen=("last_seen", "max")))
    OUT.parent.mkdir(parents=True, exist_ok=True)
    new.to_parquet(OUT, index=False)
    print(f"discovered {len(rows)} addresses this run, {len(new)} total", flush=True)


if __name__ == "__main__":
    main()
