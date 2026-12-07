"""All runtime locations derive from one data root."""

import re
from dataclasses import dataclass
from pathlib import Path


def validate_job(job: str) -> str:
    """Keep job filenames inside their designated directory."""
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", job):
        raise ValueError("Job names must contain only letters, digits, underscores or hyphens")
    return job


@dataclass(frozen=True)
class DataPaths:
    root: Path

    def __post_init__(self) -> None:
        object.__setattr__(self, "root", Path(self.root).expanduser().resolve())

    @property
    def db_path(self) -> Path:
        return self.root / "market.duckdb"

    @property
    def app_db(self) -> Path:
        return self.root / "app.db"

    @property
    def serving(self) -> Path:
        return self.root / "serving"

    @property
    def generations(self) -> Path:
        return self.serving / "generations"

    @property
    def current(self) -> Path:
        return self.serving / "current"

    @property
    def spool(self) -> Path:
        return self.root / "spool"

    @property
    def wallet_trades(self) -> Path:
        return self.spool / "wallet_trades"

    @property
    def locks(self) -> Path:
        return self.root / "locks"

    @property
    def db_lock(self) -> Path:
        return self.locks / "db.lock"

    @property
    def hl_budget(self) -> Path:
        return self.locks / "hl-budget.json"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def status(self) -> Path:
        return self.root / "status"

    @property
    def backups(self) -> Path:
        return self.root / "backups"

    @property
    def briefs(self) -> Path:
        return self.root / "briefs"

    def job_lock(self, job: str) -> Path:
        return self.locks / f"{validate_job(job)}.lock"

    def ensure(self) -> None:
        """Create directories only; current is reserved for the publication symlink."""
        for directory in (
            self.generations, self.wallet_trades, self.locks, self.logs,
            self.status, self.backups, self.briefs,
        ):
            directory.mkdir(parents=True, exist_ok=True)


def data_paths() -> DataPaths:
    from cdash.settings import get_settings

    return DataPaths(get_settings().data)
