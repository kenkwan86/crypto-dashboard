"""Environment settings; importing this module never reads a secrets file."""

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

KEY_VARIABLES = (
    "COINALYZE_API_KEY", "TRADYTICS_API_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
    "OPENROUTER_API_KEY", "FRED_API_KEY", "POLYGON_PROXY_KEY", "NASDAQ_DATA_LINK_API_KEY",
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CDASH_", env_file=None)

    data: Path = Path("/home/kk/data/crypto-dashboard")
    host: str = "100.91.17.94"
    port: int = Field(default=8501, ge=1, le=65535)
    hl_budget_per_minute: int = Field(default=800, ge=1, le=800)
    brief_model: str = "sonnet"

    @field_validator("data")
    @classmethod
    def resolve_data(cls, value: Path) -> Path:
        return value.expanduser().resolve()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def load_secrets(path: Path | None = None) -> None:
    """Explicit entry-point opt-in. Process values win; no shell expansion is performed.

    Accept KEY=VALUE lines, blank lines, comments and paired quotes. Unknown keys
    are ignored. Missing files are allowed for environment-only deployments.
    """
    source = path if path is not None else Path.home() / ".config/crypto-dashboard/secrets.env"
    try:
        contents = source.read_text(encoding="utf-8")
    except FileNotFoundError:
        return
    for line in contents.splitlines():
        key, separator, value = line.strip().partition("=")
        key = key.strip()
        if not separator or key not in KEY_VARIABLES:
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)
