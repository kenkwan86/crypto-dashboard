import json
from datetime import UTC, datetime

import pytest

from cdash.ops.budget import Budget
from cdash.ops.locks import FileLock
from cdash.paths import data_paths


class Clock:
    def __init__(self):
        self.now = 0.0
        self.delays = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        # Verify sleeping does not hold the shared budget flock.
        with FileLock(data_paths().locks / "hl-budget.lock").acquire(0):
            pass
        self.delays.append(seconds)
        self.now += seconds


def test_shared_budget_rolling_cap_refill_and_logs():
    clock = Clock()
    paths = data_paths()
    first = Budget(paths, clock=clock, sleep=clock.sleep)
    second = Budget(paths, clock=clock, sleep=clock.sleep)
    assert first.take(800)
    clock.now = 30
    assert not second.take(1, wait=False)  # Refill alone would allow an unsafe burst.
    assert second.take(400)
    assert clock.now == 60
    assert first.take(400)
    assert not second.take(1, wait=False)
    clock.now = 120
    assert first.take(800)
    clock.now = 180
    assert second.peak_per_minute(datetime.fromtimestamp(0, UTC)) == 800
    rows = [json.loads(line) for line in (paths.logs / "hl-budget.log").read_text().splitlines()]
    assert [row["minute"] for row in rows] == [0, 60, 120]
    assert all(row["weight_used"] == row["peak"] == 800 for row in rows)
    second.peak_per_minute(0)
    assert len((paths.logs / "hl-budget.log").read_text().splitlines()) == 3
    state = json.loads(paths.hl_budget.read_text())
    assert state["tokens"] == 0
    clock.now = 240
    assert second.take(800, wait=False)


@pytest.mark.parametrize("weight", [801, 0, -1, float("nan"), float("inf")])
def test_invalid_weight(weight):
    with pytest.raises(ValueError):
        Budget(data_paths()).take(weight)


def test_refill_and_minute_boundary():
    clock = Clock()
    first = Budget(data_paths(), clock=clock, sleep=clock.sleep)
    second = Budget(data_paths(), clock=clock, sleep=clock.sleep)
    clock.now = 59
    first.take(800)
    clock.now = 60
    assert not second.take(800, wait=False)
    assert second.take(800)
    assert clock.now == 119
    assert second.peak_per_minute(0) == 800


def test_429_backoff_shared_and_recharged():
    clock = Clock()
    budget = Budget(data_paths(), clock=clock, sleep=clock.sleep)
    budget.take(20)
    other = Budget(data_paths(), clock=clock, sleep=clock.sleep)

    def sleep_with_competing_request(delay):
        assert not other.take(20, wait=False)
        clock.sleep(delay)

    budget.sleep = sleep_with_competing_request
    assert budget.backoff_429(attempt=2, retry_after=10) == 10
    assert clock.now == 10
    assert other.take(20)
    assert other.peak_per_minute(0) == 40


def test_bad_state_is_not_reset_and_capacity_must_match():
    paths = data_paths()
    clock = Clock()
    Budget(paths, capacity=100, clock=clock).take(50)
    with pytest.raises(ValueError, match="differs"):
        Budget(paths, clock=clock).take(20)
    paths.hl_budget.write_text("broken")
    with pytest.raises(ValueError):
        Budget(paths, clock=clock).take(20)


def test_clock_rollback_does_not_refill():
    clock = Clock()
    budget = Budget(data_paths(), clock=clock, sleep=clock.sleep)
    clock.now = 120
    budget.take(800)
    clock.now = 0
    assert not budget.take(1, wait=False)
