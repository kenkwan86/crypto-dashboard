"""Pre-registration checks only: never evaluate trigger outcomes."""

from copy import deepcopy

import pytest
import yaml
from pydantic import ValidationError

from cdash.setups.config import CONFIG, Costs, Setups, load_costs, load_setups, setups_hash


def test_registration():
    config = load_setups()
    assert [s.id for s in config.setups] == [f'S{i}' for i in range(1, 9)]
    assert all(s.status == 'incubating' for s in config.setups)
    assert len(config.setups[6].segments) == 2
    assert all(s.trigger.thresholds for s in config.setups)


@pytest.mark.parametrize('setup_id,mode', [
    ('S1', 'historical'), ('S2', 'historical'), ('S3', 'historical'),
    ('S4', 'historical'), ('S5', 'historical'), ('S6', 'historical'),
    ('S7', 'forward'), ('S8', 'forward'),
])
def test_registered_periods(setup_id, mode):
    setup = next(s for s in load_setups().setups if s.id == setup_id)
    assert setup.test_period.mode == mode
    assert setup.test_period.end == 'now'
    assert setup.test_period.start is None if mode == 'historical' else (
        setup.test_period.start.isoformat() == '2026-12-07')
    if setup_id in {'S2', 'S3'}:
        assert [(s.name, s.test_period.mode) for s in setup.primary_specs] == [
            ('crypto', 'historical'), ('hip3', 'forward')]
        assert setup.primary_specs[1].test_period.start.isoformat() == '2026-12-07'
    if setup_id == 'S7':
        assert all(s.test_period.mode == 'forward' for s in setup.segments)
        assert 'control_cohort' in setup.pass_rule.comparisons


@pytest.mark.parametrize('mutation', ['historical_cutoff', 'forward_without_start',
                                     'wrong_mode', 'missing_spec', 'duplicate_spec',
                                     'hip3_history', 'wallet_history'])
def test_invalid_periods(mutation):
    doc = load_setups().model_dump(mode='json')
    setups = doc['setups']
    if mutation == 'historical_cutoff':
        setups[0]['test_period']['start'] = '2026-12-07'
    elif mutation == 'forward_without_start':
        setups[7]['test_period']['start'] = None
    elif mutation == 'wrong_mode':
        setups[0]['test_period'] = setups[7]['test_period']
    elif mutation == 'missing_spec':
        setups[1]['primary_specs'].pop()
    elif mutation == 'duplicate_spec':
        setups[2]['primary_specs'][1] = setups[2]['primary_specs'][0]
    elif mutation == 'hip3_history':
        setups[1]['primary_specs'][1]['test_period'] = setups[0]['test_period']
    else:
        setups[6]['segments'][0]['test_period'] = setups[0]['test_period']
    with pytest.raises(ValidationError):
        Setups.model_validate(doc)


def test_availability_and_source_limitations():
    config = load_setups()
    assert 'historical_availability_assumption' in config.point_in_time
    assert 'historical_availability_assumption limitation in every result' in config.reporting
    assert 'settlement time' in config.point_in_time
    assert 'one hour after ts' in config.point_in_time
    s1, s2, _, s4, s5, s6, _, _ = config.setups
    assert 'one OI source per coin through time' in s1.data_sources
    assert 'Binance 0.01%/8h; HL 0.00125%/h' in s2.trigger.history
    assert 'NYSE calendar' in s4.data_sources
    assert 'fundingHistory premium' in s5.data_sources
    assert 'forward' in s5.forward_version
    assert 'same normalized base' in s6.data_sources


@pytest.mark.parametrize('mutation', ['missing_setup', 'duplicate', 'secondary', 'pass_rule', 'control', 'segment'])
def test_invalid_registration(mutation):
    doc = load_setups().model_dump(mode='json')
    if mutation == 'missing_setup':
        doc['setups'].pop()
    elif mutation == 'duplicate':
        doc['setups'][1] = deepcopy(doc['setups'][0])
    elif mutation == 'secondary':
        doc['setups'][0]['secondary_horizons'].append('24h')
    elif mutation == 'pass_rule':
        del doc['setups'][0]['pass_rule']['alpha']
    elif mutation == 'control':
        doc['setups'][6]['pass_rule']['comparisons'].remove('control_cohort')
    else:
        doc['setups'][6]['segments'].append(doc['setups'][6]['segments'][0])
    with pytest.raises(ValidationError):
        Setups.model_validate(doc)


def test_hash_changes_for_threshold_and_cost_not_format(tmp_path):
    setups, costs = tmp_path / 'setups.yaml', tmp_path / 'costs.yaml'
    doc = yaml.safe_load((CONFIG / 'setups.yaml').read_text())
    costdoc = yaml.safe_load((CONFIG / 'costs.yaml').read_text())
    setups.write_text(yaml.safe_dump(doc, sort_keys=True))
    costs.write_text(yaml.safe_dump(costdoc))
    original = setups_hash(setups, costs)
    assert original == setups_hash()
    doc['setups'][0]['trigger']['thresholds']['oi_drop_pct']['value'] += 1
    setups.write_text(yaml.safe_dump(doc))
    assert setups_hash(setups, costs) != original
    threshold_hash = setups_hash(setups, costs)
    cell = costdoc['asset_classes']['crypto_major']['hl']
    cell['half_spread_bp'] += 1
    cell['round_trip_bp'] += 2
    costs.write_text(yaml.safe_dump(costdoc))
    assert setups_hash(setups, costs) != threshold_hash


def test_cost_placeholders_and_formula():
    costs = load_costs()
    fee = costs.venues['hl']
    for asset_class, hip3 in [('crypto_major', False), ('equity', True)]:
        cell = costs.asset_classes[asset_class]['hl']
        multiplier = fee.hip3_fee_multiplier if hip3 else 1
        assert costs.for_backtest(asset_class, 'hl', hip3=hip3) == (
            2 * (fee.taker_fee_bp * multiplier + cell.half_spread_bp))
    with pytest.raises(ValueError, match='Unmeasured'):
        costs.for_backtest('equity', 'binance')
    doc = costs.model_dump()
    doc['asset_classes']['equity']['hl']['round_trip_bp'] = 0
    with pytest.raises(ValidationError):
        Costs.model_validate(doc)


def test_cost_grid_required():
    doc = load_costs().model_dump()
    del doc['asset_classes']['fx']['bybit']
    with pytest.raises(ValidationError):
        Costs.model_validate(doc)
