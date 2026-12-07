"""Validated pre-registration and reproducible fingerprints for later results/alerts."""

import hashlib
import math
from datetime import date
from pathlib import Path
from typing import Annotated, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

CONFIG = Path(__file__).resolve().parents[3] / 'config'
ASSET_CLASSES = {'crypto_major', 'crypto_alt', 'index', 'equity', 'commodity',
                 'fx', 'pre_ipo', 'unclassified'}
VENUES = {'hl', 'binance', 'bybit'}
Text = Annotated[str, Field(min_length=1)]
Positive = Annotated[float, Field(gt=0, allow_inf_nan=False)]
Nonnegative = Annotated[float, Field(ge=0, allow_inf_nan=False)]


class Model(BaseModel):
    model_config = ConfigDict(extra='forbid')


class Fee(Model):
    taker_fee_bp: Nonnegative
    source: Text
    hip3_fee_multiplier: Positive = 1
    note: Text


class Cost(Model):
    half_spread_bp: Nonnegative | None
    round_trip_bp: Nonnegative | None
    measured_from: Text


class Costs(Model):
    version: Literal[1]
    venues: dict[str, Fee]
    asset_classes: dict[str, dict[str, Cost]]
    method: Text

    @model_validator(mode='after')
    def validate_grid(self):
        if set(self.venues) != VENUES or set(self.asset_classes) != ASSET_CLASSES:
            raise ValueError('Require every cost asset class and venue')
        for costs in self.asset_classes.values():
            if set(costs) != VENUES:
                raise ValueError('Each asset class needs all venues')
            for venue, cost in costs.items():
                if (cost.half_spread_bp is None) != (cost.round_trip_bp is None):
                    raise ValueError('Spread and round-trip placeholders must both be null')
                if cost.half_spread_bp is not None and not math.isclose(
                    cost.round_trip_bp, 2 * (self.venues[venue].taker_fee_bp + cost.half_spread_bp),
                    rel_tol=1e-12, abs_tol=1e-12,
                ):
                    raise ValueError('Round trip must equal twice fee plus half spread')
        return self

    def for_backtest(self, asset_class: str, venue: str, *, hip3: bool = False) -> float:
        cost = self.asset_classes[asset_class][venue]
        if cost.half_spread_bp is None:
            raise ValueError(f'Unmeasured costs: {asset_class}/{venue}; {cost.measured_from}')
        fee = self.venues[venue]
        multiplier = fee.hip3_fee_multiplier if hip3 else 1
        return 2 * (fee.taker_fee_bp * multiplier + cost.half_spread_bp)


class Threshold(Model):
    value: float = Field(allow_inf_nan=False)
    unit: Text
    why: Text


class Trigger(Model):
    formula: Text
    thresholds: dict[str, Threshold] = Field(min_length=1)
    history: Text


class Universe(Model):
    asset_classes: list[Text] = Field(min_length=1)
    venues: list[Text] = Field(min_length=1)
    exclusions: list[Text] = Field(min_length=1)

    @model_validator(mode='after')
    def known(self):
        if not set(self.asset_classes) <= ASSET_CLASSES or not set(self.venues) <= VENUES:
            raise ValueError('Unknown setup asset class or venue')
        return self


class PassRule(Model):
    comparisons: list[Text] = Field(min_length=2)
    test: Text
    alternative: Literal['greater']
    alpha: Literal[0.05]
    independent_events_only: Literal[True]
    hit_rate_above_base_rate: Literal[True]
    after_costs: Literal[True]
    secondary_horizons_reported_only: Literal[True]


class Period(Model):
    mode: Literal['historical', 'forward']
    start: date | None
    end: Literal['now']
    availability_rule: Text

    @model_validator(mode='after')
    def start_matches_mode(self):
        if (self.mode == 'historical') != (self.start is None):
            raise ValueError('Historical start is data-derived; forward start requires a date')
        return self


class PrimarySpec(Model):
    name: Literal['crypto', 'hip3']
    test_period: Period
    status: Literal['incubating']
    data_sources: Text
    why: Text


class Segment(Model):
    name: Literal['crypto', 'equity_macro']
    primary_horizon: Text
    threshold_usd: Positive
    k_wallets: int = Field(ge=2)
    why: Text
    test_period: Period


class Setup(Model):
    id: Literal['S1', 'S2', 'S3', 'S4', 'S5', 'S6', 'S7', 'S8']
    name: Text
    hypothesis: Text
    universe: Universe
    trigger: Trigger
    primary_horizon: Text
    outcome: Text
    entry_rule: Text
    event_clustering: Text
    benchmarks: list[Text] = Field(min_length=2)
    minimum_independent_events: int = Field(ge=30)
    pass_rule: PassRule
    test_period: Period
    status: Literal['incubating']
    secondary_horizons: list[Text]
    cost_model: Text
    why: Text
    segments: list[Segment] = Field(default_factory=list)
    control_cohort: str | None = None
    primary_specs: list[PrimarySpec] = Field(default_factory=list)
    data_sources: Text | None = None
    forward_version: Text | None = None

    @model_validator(mode='after')
    def primary_and_benchmarks(self):
        expected_mode = 'forward' if self.id in {'S7', 'S8'} else 'historical'
        if self.test_period.mode != expected_mode:
            raise ValueError('Setup test period must match its registered history coverage')
        if self.id in {'S2', 'S3'}:
            modes = {s.name: s.test_period.mode for s in self.primary_specs}
            if len(self.primary_specs) != 2 or modes != {'crypto': 'historical', 'hip3': 'forward'}:
                raise ValueError('S2/S3 require crypto historical and HIP-3 forward primary specs')
        elif self.primary_specs:
            raise ValueError('Only S2/S3 split crypto and HIP-3 primary specs')
        if self.primary_horizon in self.secondary_horizons:
            raise ValueError('Primary horizon cannot be a secondary horizon')
        required = {'same_market_unconditional', 'random_direction'}
        if self.id == 'S7':
            required.add('control_cohort')
            if {s.name for s in self.segments} != {'crypto', 'equity_macro'} or len(self.segments) != 2:
                raise ValueError('S7 requires exactly one primary spec per segment')
            if not self.control_cohort or any(s.primary_horizon != self.primary_horizon
                                              for s in self.segments):
                raise ValueError('S7 needs its control and a single primary horizon')
            if any(s.test_period.mode != 'forward' for s in self.segments):
                raise ValueError('Wallet segments require forward collection')
        if not required <= set(self.benchmarks) or set(self.pass_rule.comparisons) != set(self.benchmarks):
            raise ValueError('Pass rule must beat all required benchmarks')
        return self


class Setups(Model):
    version: Literal[1]
    registered_on: date
    point_in_time: Text
    reporting: list[Text] = Field(min_length=1)
    change_policy: Text
    setups: list[Setup]

    @model_validator(mode='after')
    def complete(self):
        if len(self.setups) != 8 or {s.id for s in self.setups} != {f'S{i}' for i in range(1, 9)}:
            raise ValueError('Exactly one entry for every S1-S8 is required')
        return self


def load_setups(path: Path = CONFIG / 'setups.yaml') -> Setups:
    return Setups.model_validate(yaml.safe_load(Path(path).read_text()))


def load_costs(path: Path = CONFIG / 'costs.yaml') -> Costs:
    return Costs.model_validate(yaml.safe_load(Path(path).read_text()))


def setups_hash(setups_path: Path = CONFIG / 'setups.yaml',
                costs_path: Path = CONFIG / 'costs.yaml') -> str:
    """Hash canonical validated YAML of BOTH files, including pending cost measurements.

    Later test results and alerts must persist this fingerprint. Formatting and key
    ordering are ignored; thresholds, fees and measurement provenance are not.
    """
    document = {'setups': load_setups(setups_path).model_dump(mode='json'),
                'costs': load_costs(costs_path).model_dump(mode='json')}
    canonical = yaml.safe_dump(document, sort_keys=True, allow_unicode=True)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()
