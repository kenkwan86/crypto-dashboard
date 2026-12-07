"""Human-readable formatting and provider summaries are deterministic and escaped."""
import pandas as pd
import pytest
from jinja2 import Environment

from cdash.web.formatting import FILTERS, cell, funding_bp, missing, number, percent, timestamp, usd
from cdash.web.health import PROVIDERS, summaries

NOW = pd.Timestamp('2026-12-07T13:05Z')


@pytest.mark.parametrize('value,expected', [(20e9, '$20.0B'), (591e6, '$591M'), (12300, '$12.3k'), (12.34, '$12.34')])
def test_usd(value, expected):
    assert usd(value) == expected


def test_filters_units_dates_and_missing():
    assert percent(.1234) == '+12.34%'
    assert percent(-.001) == '-0.10%'
    assert funding_bp(.00000625) == '+0.06 bp'
    assert timestamp(NOW, NOW) == '13:05 UTC'
    assert timestamp('2026-08-26T08:00Z', NOW) == '26 Aug 08:00 UTC'
    assert 'e-' not in number(.0000001)
    assert cell(.0876, 'funding_annualised', NOW) == '+8.76%'
    for value in [None, float('nan'), float('inf')]:
        assert 'title="not available:' in usd(value)
    assert '&lt;script&gt;' in missing('<script>')
    env = Environment(autoescape=True)
    env.filters.update(FILTERS)
    assert env.from_string('{{ value|usd }}').render(value=20e9) == '$20.0B'


def test_one_chip_per_provider_worst_current_status_no_backfill():
    sources = [dict(source='hl:main', status='ok', last_good_at=NOW),
               dict(source='hl:xyz', status='warning', last_good_at=NOW),
               dict(source='backfill-hl:BTC', status='failed'),
               dict(source='binance', status='ok', last_good_at=NOW-pd.Timedelta(hours=3))]
    chips, groups = summaries(sources, NOW)
    assert [c['source'] for c in chips] == list(PROVIDERS)
    assert chips[0]['status'] == 'warning'
    assert chips[0]['last_good_at'] == NOW
    assert chips[1]['status'] == 'stale'
    assert len(groups['Hyperliquid']) == 2
