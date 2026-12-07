"""Cooperating processes lock stable files, never their diagnostic sidecars."""

import fcntl
import json
import logging
import os
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

from cdash.paths import DataPaths, validate_job

_HELD: dict[tuple[int, int, Path], int] = {}


def _owner(path: Path) -> tuple[int, int, Path]:
    return os.getpid(), threading.get_ident(), path.resolve()


class LockBusy(TimeoutError):
    """The caller should record a quality event and skip this batch."""


class FileLock:
    def __init__(self, path: Path, shared: bool = False, *, job: str = "unknown", read_only: bool = False):
        self.path = Path(path)
        self.shared = shared
        self.job = job
        self.read_only = read_only
        self._fd = None
        self._owner = None

    def acquire(self, timeout_s: float = 300):
        if timeout_s < 0:
            raise ValueError("Lock timeout must be nonnegative")
        if self._fd is not None:
            raise RuntimeError("This lock is already held")
        if not self.read_only:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.path, os.O_RDONLY if self.read_only else os.O_RDWR | os.O_CREAT, 0o600)
        deadline = time.monotonic() + timeout_s
        try:
            while True:
                try:
                    mode = fcntl.LOCK_SH if self.shared else fcntl.LOCK_EX
                    fcntl.flock(fd, mode | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise LockBusy(f"Lock busy: {self.path.name}") from None
                    time.sleep(min(0.05, remaining))
        except BaseException:
            os.close(fd)
            raise
        self._fd = fd
        self._owner = _owner(self.path)
        if not self.shared:
            _HELD[self._owner] = _HELD.get(self._owner, 0) + 1
        if self.read_only:
            return self
        # Diagnostics are advisory and must never cause admission to fail.
        try:
            self.path.with_suffix(self.path.suffix + ".info.json").write_text(json.dumps({
                "pid": os.getpid(), "job": self.job, "shared": self.shared,
                "acquired_at": datetime.now(UTC).isoformat(),
            }), encoding="utf-8")
        except OSError:
            pass
        return self

    def release(self):
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        if not self.shared and self._owner in _HELD:
            del _HELD[self._owner]
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self):
        return self if self._fd is not None else self.acquire()

    def __exit__(self, *exc):
        self.release()


def require_db_lock(paths: DataPaths) -> None:
    if not _HELD.get(_owner(paths.db_lock)):
        raise RuntimeError("A write connection requires the exclusive database lock")


def db_lock(paths: DataPaths, wait_s: float = 300, *, job: str = "unknown") -> FileLock:
    return FileLock(paths.db_lock, job=job).acquire(wait_s)


@contextmanager
def run_lock(paths: DataPaths, job: str):
    """Exit with EX_TEMPFAIL (75) immediately when this job is already running."""
    validate_job(job)
    try:
        lock = FileLock(paths.job_lock(job), job=job).acquire(0)
    except LockBusy:
        logging.getLogger("cdash.locks").warning("Job %s is already running; skipping", job)
        raise SystemExit(75) from None
    with lock:
        yield lock
