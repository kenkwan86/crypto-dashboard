"""Reviewed instrument identities; unknown HIP-3 markets stay visible as unclassified."""

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

AssetClass = Literal['crypto', 'index', 'equity', 'commodity', 'fx', 'pre_ipo', 'unclassified']
DEFAULT_CONFIG = Path(__file__).resolve().parents[2] / 'config/instruments.yaml'


class Classification(BaseModel):
    model_config = ConfigDict(extra='forbid')
    asset_class: AssetClass = 'unclassified'
    underlying: str | None = None
    session_calendar: str = 'none'
    note: str | None = None


class Normalization(BaseModel):
    model_config = ConfigDict(extra='forbid')
    prefix: str = Field(min_length=1)
    size_multiplier: float = Field(gt=0)


class InstrumentConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')
    venue_defaults: dict[str, Classification]
    base_normalization: list[Normalization]
    instruments: dict[str, Classification]

    def classify(self, instrument_id: str, dex: str) -> Classification:
        return self.instruments.get(instrument_id, self.venue_defaults.get(
            f'hl:{dex}', Classification()))

    def normalize(self, coin: str) -> tuple[str, float]:
        base = coin.rsplit(':', 1)[-1]
        for rule in self.base_normalization:
            if base.startswith(rule.prefix) and len(base) > len(rule.prefix):
                return base[len(rule.prefix):], rule.size_multiplier
        return base, 1.0


def load_instruments(path: Path = DEFAULT_CONFIG) -> InstrumentConfig:
    return InstrumentConfig.model_validate(yaml.safe_load(path.read_text(encoding='utf-8')))
