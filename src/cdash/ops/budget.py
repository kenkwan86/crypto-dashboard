"""Shared Hyperliquid token bucket with a strict rolling 60-second ceiling.

A token bucket alone permits a double burst within a minute. The recent admissions
also enforce the plan's hard cap. All sleeps, including HTTP 429 backoff, occur
outside flock. Invalid persisted state fails closed rather than resetting usage.
"""

import json
import math
import os
import time
from datetime import UTC, datetime

from cdash.ops.locks import FileLock
from cdash.paths import DataPaths
from cdash.settings import get_settings


class Budget:
    def __init__(self, paths: DataPaths, capacity: int | None = None, *,
                 clock=time.time, sleep=time.sleep, priority="realtime", part="unspecified"):
        if priority not in {"realtime", "hourly", "bulk"}:
            raise ValueError("Unknown budget priority")
        self.priority, self.part = priority, part
        self.total_weight = 0
        self.deadline = None
        self.paths = paths
        self.capacity = get_settings().hl_budget_per_minute if capacity is None else capacity
        if not 0 < self.capacity <= 800:
            raise ValueError("Capacity must be positive and at most 800")
        self.clock, self.sleep = clock, sleep
        self.lock_path = paths.locks / "hl-budget.lock"
        self.log_path = paths.logs / "hl-budget.log"

    def _read(self, now):
        try:
            state = json.loads(self.paths.hl_budget.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"capacity": self.capacity, "tokens": self.capacity, "updated": now,
                    "events": [], "minute": int(now // 60) * 60, "weight_used": 0,
                    "peak": 0, "blocked_until": 0}
        if state["capacity"] != self.capacity:
            raise ValueError("Shared budget capacity differs from settings")
        return state

    def _save(self, state):
        temporary = self.paths.hl_budget.with_suffix(".tmp")
        with temporary.open("w", encoding="utf-8") as output:
            json.dump(state, output, allow_nan=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, self.paths.hl_budget)

    def _roll_minute(self, state, now):
        minute = int(now // 60) * 60
        if minute <= state["minute"]:
            return
        state.setdefault("parts", {})
        if state["weight_used"]:
            self.paths.logs.mkdir(parents=True, exist_ok=True)
            # Logging precedes atomic state replacement. Avoid duplicate lines if
            # interrupted between those writes and retried by another process.
            last_minute = None
            if self.log_path.exists():
                with self.log_path.open(encoding="utf-8") as stream:
                    for line in stream:
                        last_minute = json.loads(line)["minute"]
            if last_minute != state["minute"]:
                with self.log_path.open("a", encoding="utf-8") as output:
                    output.write(json.dumps({k: state[k] for k in
                                            ("minute", "weight_used", "peak", "parts")}) + "\n")
                    output.flush()
                    os.fsync(output.fileno())
        state.update(minute=minute, weight_used=0, peak=0, parts={})

    def take(self, weight: float, wait: bool = True) -> bool:
        """Reserve weight before a request. Return False if nonblocking admission fails."""
        if not math.isfinite(weight) or not 0 < weight <= self.capacity:
            raise ValueError("Request weight must be positive and no greater than capacity")
        reserve = {"realtime": 0, "hourly": 150, "bulk": 300}[self.priority]
        ceiling = min(self.capacity, 500) if self.priority == "bulk" else self.capacity
        if weight > min(ceiling, self.capacity-reserve):
            raise ValueError("Request exceeds priority ceiling")
        while True:
            if self.deadline is not None and time.monotonic() >= self.deadline:
                raise TimeoutError("Tick time box exhausted")
            with FileLock(self.lock_path, job="hl-budget"):
                now = self.clock()
                state = self._read(now)
                # A backwards wall clock must not refill tokens or expire reservations.
                now = max(now, state["updated"])
                self._roll_minute(state, now)
                tokens = min(self.capacity, state["tokens"] +
                             (now - state["updated"]) * self.capacity / 60)
                events = [event for event in state["events"] if event[0] > now - 60]
                used = sum(event[1] for event in events)
                delay = max(0, (weight + reserve - tokens) * 60 / self.capacity,
                            state["blocked_until"] - now)
                remaining = used
                for timestamp, amount in events:
                    if remaining + weight <= ceiling:
                        break
                    delay = max(delay, timestamp + 60 - now)
                    remaining -= amount
                state.update(tokens=tokens, updated=now, events=events)
                if delay <= 0:
                    state["tokens"] -= weight
                    state["events"].append([now, weight])
                    state["weight_used"] += weight
                    state["peak"] = max(state["peak"], used + weight)
                    parts = state.setdefault("parts", {})
                    parts[self.part] = parts.get(self.part, 0) + weight
                    self.total_weight += weight
                    self._save(state)
                    return True
                self._save(state)
            if not wait:
                return False
            if self.deadline is not None and time.monotonic() + delay >= self.deadline:
                raise TimeoutError("Tick budget wait would exceed time box")
            self.sleep(max(delay, 0.001))

    def backoff_429(self, attempt: int = 0, retry_after: float | None = None) -> float:
        """Share the cooldown with every process; honor Retry-After seconds if given.

        Callers retry through take(), charging each attempt. No HTTP request is
        made here. Exponential backoff defaults to 1, 2, 4, ... up to 60 seconds.
        """
        if attempt < 0 or (retry_after is not None and
                           (not math.isfinite(retry_after) or retry_after < 0)):
            raise ValueError("Backoff arguments must be nonnegative and finite")
        delay = max(2 ** min(attempt, 6), retry_after or 0)
        if retry_after is None:
            delay = min(delay, 60)
        with FileLock(self.lock_path, job="hl-budget"):
            now = self.clock()
            state = self._read(now)
            state["blocked_until"] = max(state["blocked_until"], now + delay)
            self._save(state)
        if self.deadline is not None and time.monotonic() + delay >= self.deadline:
            raise TimeoutError("Tick backoff would exceed time box")
        self.sleep(delay)
        return delay

    def peak_per_minute(self, since: datetime | float) -> float:
        """Largest rolling-minute peak since the containing UTC minute.

        Completed active minutes are appended once to the JSON-lines log; the
        current minute lives in shared state and is included in this result.
        Calling this also flushes a completed minute even if no requests follow.
        """
        if isinstance(since, datetime):
            if since.tzinfo is None:
                raise ValueError("since must include a timezone")
            since = since.astimezone(UTC).timestamp()
        start = int(since // 60) * 60
        with FileLock(self.lock_path, job="hl-budget"):
            now = self.clock()
            state = self._read(now)
            self._roll_minute(state, max(now, state["updated"]))
            self._save(state)
            peak = state["peak"] if state["minute"] >= start else 0
            if self.log_path.exists():
                with self.log_path.open(encoding="utf-8") as stream:
                    for line in stream:
                        row = json.loads(line)
                        if row["minute"] >= start:
                            peak = max(peak, row["peak"])
            return peak

    def report(self, since):
        """Flush completed minutes and include the current partial minute."""
        peak = self.peak_per_minute(since)
        start = int(since.timestamp() // 60) * 60
        with FileLock(self.lock_path, job="hl-budget"):
            rows = ([json.loads(line) for line in self.log_path.read_text().splitlines()]
                    if self.log_path.exists() else [])
            rows.append(self._read(self.clock()))
        parts = {}
        for row in rows:
            if row['minute'] >= start:
                for part, weight in row.get('parts', {}).items():
                    parts[part] = parts.get(part, 0) + weight
        return dict(peak_per_minute=peak, parts=parts, source='logs/hl-budget.log',
                    since=since.isoformat())
