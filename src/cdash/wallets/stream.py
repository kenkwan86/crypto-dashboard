"""Public Hyperliquid wallet activity stream; no credentials or environment loading."""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import secrets
import signal
from collections import OrderedDict
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd
from websockets.asyncio.client import connect

from cdash.ops.budget import Budget
from cdash.ops.locks import run_lock
from cdash.paths import data_paths
from cdash.serving.reader import open_current
from cdash.sources.hyperliquid import Hyperliquid

WS_URL = "wss://api.hyperliquid.xyz/ws"
COLUMNS = ["ts", "address", "instrument_id", "side", "notional_usd", "trades"]
LOG = logging.getLogger(__name__)


def select_markets(perp_dexs_json, meta_ctxs_by_dex) -> list[str]:
    """Select all listed HIP-3 markets and the main venue's largest 30 by USD OI."""
    coins = set()
    ranked = []
    dexes = {""} | {item["name"] for item in perp_dexs_json if item}
    for dex in sorted(dexes):
        meta, contexts = meta_ctxs_by_dex[dex]
        if len(meta["universe"]) != len(contexts):
            raise ValueError("market/context length mismatch")
        for asset, ctx in zip(meta["universe"], contexts, strict=False):
            if asset.get("isDelisted"):
                continue
            if dex:
                coins.add(asset["name"])
            else:
                oi = float(ctx["openInterest"]) * float(ctx["markPx"])
                if not math.isfinite(oi) or oi < 0:
                    raise ValueError("invalid open interest")
                ranked.append((oi, asset["name"]))
    coins.update(name for _, name in sorted(ranked, key=lambda x: (-x[0], x[1]))[:30])
    return sorted(coins)


async def fetch_markets(client) -> list[str]:
    """Use the shared HTTP budget and its 429 backoff, off the event loop."""
    def fetch():
        dexes = client.request("perpDexs")
        snapshots = {}
        for dex in sorted({""} | {item["name"] for item in dexes if item}):
            snapshots[dex] = client.request("metaAndAssetCtxs", dex=dex)
        return select_markets(dexes, snapshots)
    return await asyncio.to_thread(fetch)


def snapshot_markets(snapshot, now):
    """The artifact contains only instruments listed as of its publication."""
    if pd.Timestamp(snapshot.as_of) > utc(now):
        raise ValueError("serving generation is in the future")
    frame = snapshot.table("latest_snapshots")
    if frame is None:
        raise ValueError("latest_snapshots artifact missing")
    if frame.empty:
        return []
    frame = frame[frame.instrument_id.str.startswith("hl:") & (frame.ts <= utc(now))]
    hip = frame[frame.dex != "main"]
    main = frame[frame.dex == "main"].dropna(subset=["oi_usd"])
    main = main.sort_values(["oi_usd", "instrument_id"], ascending=[False, True]).head(30)
    return sorted(set(pd.concat([hip, main]).instrument_id.str.removeprefix("hl:")))


def activity_frame(rows) -> pd.DataFrame:
    frame = pd.DataFrame(rows, columns=COLUMNS)
    frame["ts"] = pd.to_datetime(frame["ts"], utc=True)
    return frame.astype({"address": "str", "instrument_id": "str", "side": "str",
                         "notional_usd": "float64", "trades": "int64"})


def advance_mark(marks, coin, trade_time, tid):
    mark = marks.get(coin)
    if mark is None or trade_time > mark["time"]:
        marks[coin] = {"time": trade_time, "tids": {tid}}
    elif trade_time == mark["time"]:
        mark["tids"].add(tid)


def load_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text())
        if not isinstance(state, dict):
            raise ValueError("invalid state")
        for coin, mark in state.items():
            if (not coin or not isinstance(mark, dict)
                    or type(mark.get("time")) not in (int, float)
                    or not math.isfinite(mark["time"])
                    or not isinstance(mark.get("tids"), list)
                    or not mark["tids"]
                    or any(type(tid) not in (int, str) for tid in mark["tids"])):
                raise ValueError("invalid mark")
            mark["tids"] = set(mark["tids"])
        return state
    except (OSError, ValueError, OverflowError):
        LOG.warning("Wallet activity state missing or unreadable; starting without marks")
        return {}


class Aggregator:
    def __init__(self, recent_limit=500_000, marks=None):
        if recent_limit < 1:
            raise ValueError("recent_limit must be positive")
        self.recent_limit = recent_limit
        self.recent = OrderedDict()
        self.rows = {}
        self.marks = marks if marks is not None else {}
        self.pending_marks = {}
        self.skipped_trades_total = 0
        self.last_skip_warning = None

    def add(self, trade_msg, now):
        timestamp = utc(now)
        if trade_msg.get("channel") != "trades":
            return
        for trade in trade_msg["data"]:
            identity = (trade["coin"], trade["tid"])
            if identity in self.recent:
                self.recent.move_to_end(identity)
                continue
            try:
                trade_time = trade["time"]
                if (isinstance(trade_time, bool)
                        or not isinstance(trade_time, int | float)):
                    raise ValueError("invalid trade time")
                mark = self.marks.get(trade["coin"])
                if mark is not None and (trade_time < mark["time"] or (
                        trade_time == mark["time"] and trade["tid"] in mark["tids"])):
                    self.remember(identity)
                    continue
                users = trade["users"]
                if (not isinstance(users, list | tuple) or len(users) != 2
                        or not all(isinstance(x, str) and x for x in users)):
                    raise ValueError("trade needs buyer and seller")
                price, size = float(trade["px"]), float(trade["sz"])
                notional = price * size
                if (not math.isfinite(notional) or price <= 0 or size < 0):
                    raise ValueError("invalid trade notional")
                ts = pd.Timestamp(trade_time, unit="ms", tz="UTC").floor("min")
                if pd.isna(ts):
                    raise ValueError("invalid trade time")
            except (KeyError, TypeError, ValueError, OverflowError):
                self.skipped_trades_total += 1
                if (self.last_skip_warning is None
                        or timestamp - self.last_skip_warning >= pd.Timedelta(minutes=1)):
                    LOG.warning("Skipping malformed trades; skipped_trades_total=%d",
                                self.skipped_trades_total)
                    self.last_skip_warning = timestamp
            else:
                for address, side in zip(users, ("buy", "sell"), strict=False):
                    key = (ts, address.lower(), "hl:" + trade["coin"], side)
                    total, count = self.rows.get(key, (0.0, 0))
                    self.rows[key] = (total + notional, count + 1)
                advance_mark(self.pending_marks, trade["coin"], trade_time, trade["tid"])
            # Remember invalid trades too, so reconnect replays cannot retry them.
            self.remember(identity)

    def remember(self, identity):
        self.recent[identity] = None
        if len(self.recent) > self.recent_limit:
            self.recent.popitem(last=False)

    def mark_written(self):
        for coin, mark in self.pending_marks.items():
            for tid in mark["tids"]:
                advance_mark(self.marks, coin, mark["time"], tid)

    def frame(self) -> pd.DataFrame:
        return activity_frame([(*key, *value) for key, value in self.rows.items()])

    def drain(self) -> pd.DataFrame:
        frame = self.frame()
        self.rows.clear()
        self.pending_marks.clear()
        return frame


def utc(now) -> pd.Timestamp:
    ts = pd.Timestamp(now)
    if ts.tzinfo is None:
        raise ValueError("now must be timezone aware")
    return ts.tz_convert("UTC")


def fsync_directory(path: Path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_batch(frame: pd.DataFrame, root: Path, now) -> Path | None:
    if frame.empty:
        return None
    timestamp = utc(now)
    folder = Path(root)
    folder.mkdir(parents=True, exist_ok=True)
    # Exclusive creation also protects against a random suffix collision.
    while True:
        path = folder / f"{timestamp:%Y%m%dT%H%M%S}-{secrets.token_hex(3)}.parquet"
        temp = path.with_suffix(".parquet.tmp")
        if path.exists():
            continue
        try:
            handle = temp.open("xb")
            break
        except FileExistsError:
            continue
    try:
        with handle:
            activity_frame(frame[COLUMNS].itertuples(index=False, name=None)).to_parquet(
                handle, index=False)
            handle.flush()
            os.fsync(handle.fileno())
        temp.rename(path)
        fsync_directory(folder)
    finally:
        temp.unlink(missing_ok=True)
    return path


def write_status(path: Path, status: dict):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".json.tmp")
    with temp.open("w") as handle:
        json.dump(status, handle)
        handle.flush()
        os.fsync(handle.fileno())
    temp.replace(path)
    fsync_directory(path.parent)


class WalletStream:
    def __init__(self, root=None,
                 status_path=None,
                 clock=lambda: datetime.now(UTC)):
        self.paths = data_paths()
        self.root = Path(root) if root is not None else self.paths.wallet_trades
        self.status_path = Path(status_path) if status_path is not None else self.paths.status / "wallet-stream.json"
        self.clock = clock
        self.state_path = self.root / "_state.json"
        self.aggregator = Aggregator(marks=load_state(self.state_path))
        self.markets = set()
        self.status = dict(last_flush_utc=None, last_batch_rows=0, connected=False,
                           markets=0, reconnects_total=0, skipped_trades_total=0,
                           last_error=None)

    def error(self, context, error):
        reason = f"{context}: {type(error).__name__}"
        self.status["last_error"] = reason
        LOG.warning(reason)
        try:
            write_status(self.status_path, self.status)
        except OSError:
            LOG.warning("Could not write wallet stream error status")

    def flush(self, now):
        self.status["skipped_trades_total"] = self.aggregator.skipped_trades_total
        frame = self.aggregator.frame()
        path = write_batch(frame, self.root, now)
        # No await between snapshot and clear; failed writes retain the batch.
        if path is not None:
            self.aggregator.mark_written()
        self.aggregator.drain()
        # Retry state persistence even on empty flushes, without rewriting a batch.
        write_status(self.state_path, {
            coin: {"time": mark["time"], "tids": sorted(mark["tids"], key=str)}
            for coin, mark in self.aggregator.marks.items()
        })
        self.status.update(last_flush_utc=utc(now).isoformat(), last_batch_rows=len(frame))
        write_status(self.status_path, self.status)
        return path

    async def refresh(self, client):
        while True:
            try:
                snapshot = open_current(self.paths)
                if snapshot.kind == "empty":
                    self.status["market_source"] = "http fallback: no serving generation"
                    self.markets = set(await fetch_markets(client))
                else:
                    self.status["market_source"] = "serving:" + snapshot.generation_id
                    self.status["market_note"] = snapshot.stale_note
                    self.markets = set(snapshot_markets(snapshot, self.clock()))
                await asyncio.sleep(3600)
            except Exception as error:
                self.error("market refresh", error)
                await asyncio.sleep(120)

    async def subscriptions(self, ws, subscribed):
        desired = self.markets.copy()
        for method, coins in (("unsubscribe", subscribed - desired),
                              ("subscribe", desired - subscribed)):
            for coin in sorted(coins):
                await ws.send(json.dumps({"method": method,
                                          "subscription": {"type": "trades", "coin": coin}}))
        subscribed.clear()
        subscribed.update(desired)
        self.status["markets"] = len(subscribed)

    async def listen(self):
        delay = 5
        while True:
            if not self.markets:
                await asyncio.sleep(1)
                continue
            started = asyncio.get_running_loop().time()
            try:
                async with connect(WS_URL, ping_interval=20, ping_timeout=20,
                                   close_timeout=5, max_size=2**23) as ws:
                    self.status["connected"] = True
                    subscribed = set()
                    while True:
                        await self.subscriptions(ws, subscribed)
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1)
                        except TimeoutError:
                            continue
                        msg = json.loads(raw)
                        if msg.get("channel") == "error":
                            raise ValueError("websocket subscription rejected")
                        self.aggregator.add(msg, self.clock())
                        self.status["skipped_trades_total"] = self.aggregator.skipped_trades_total
            except Exception as error:
                self.status["connected"] = False
                self.status["markets"] = 0
                self.status["reconnects_total"] += 1
                self.error("websocket reconnect", error)
                if asyncio.get_running_loop().time() - started >= 60:
                    delay = 5
                await asyncio.sleep(delay)
                delay = min(delay * 2, 120)
            finally:
                self.status["connected"] = False

    async def flush_loop(self):
        while True:
            await asyncio.sleep(60)
            try:
                self.flush(self.clock())
            except OSError as error:
                self.error("periodic flush", error)

    async def run(self, stop: asyncio.Event):
        with stream_client(self.paths) as client:
            tasks = [asyncio.create_task(self.refresh(client)),
                     asyncio.create_task(self.listen()),
                     asyncio.create_task(self.flush_loop())]
            stopped = asyncio.create_task(stop.wait())
            try:
                done, _ = await asyncio.wait([*tasks, stopped],
                                             return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                for task in [*tasks, stopped]:
                    task.cancel()
                await asyncio.gather(*tasks, stopped, return_exceptions=True)
                self.status["connected"] = False
                self.flush(self.clock())




@contextmanager
def stream_client(paths):
    client = Hyperliquid(Budget(paths))
    try:
        yield client
    finally:
        client.close()


async def serve():
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    try:
        paths = data_paths()
        paths.ensure()
        with run_lock(paths, "wallet-stream"):
            await WalletStream().run(stop)
    finally:
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.remove_signal_handler(sig)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(serve())
