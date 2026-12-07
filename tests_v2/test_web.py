"""Offline web shell checks against immutable synthetic generations."""

import asyncio
import json
import re
import selectors
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from cdash.cli import app as cli
from cdash.paths import data_paths
from cdash.serving import reader
from cdash.serving.publish import Artifact
from cdash.web.app import NAV_GROUPS, create_app
from cdash.web.plots import signed_bars, time_series
from tests_v2.test_serving import NOW, write


class PollingSelector(selectors.DefaultSelector):
    """Keep TestClient moving when the sandbox denies socketpair wake-up writes.

    This does not enable networking; the autouse socket guard remains active.
    """

    def select(self, timeout=None):
        return super().select(0.01 if timeout is None else min(timeout, 0.01))


def client_for(app):
    return TestClient(app, backend_options={
        'loop_factory': lambda: asyncio.SelectorEventLoop(selector=PollingSelector()),
    })


def generation(n=0):
    return write(data_paths(), n,
                 health=Artifact('intraday', {
                     'as_of': (NOW + timedelta(seconds=n)).isoformat(), 'run_id': f'run-{n}',
                     'per_source_status': {'hl:main': {'status': 'failed', 'rows': 0}},
                     'quality_events': [{'source': 'hl:main', 'ts': NOW.isoformat(),
                                         'severity': 'error', 'stage': 'fetch',
                                         'message': '<script>failed</script>'}],
                     'unclassified_instrument_count': 1,
                 }), latest_snapshots=Artifact('intraday', pd.DataFrame([
                     {'instrument_id': 'hl:UNKNOWN', 'asset_class': 'unclassified'}])),
                 snapshots_48h=Artifact('intraday', pd.DataFrame({'ts': [NOW]})))


@pytest.mark.parametrize('populated', [False, True])
def test_pages(populated):
    gid = generation() if populated else None
    with client_for(create_app()) as client:
        for route in [p for _, pages in NAV_GROUPS for _, p in pages] + ['/wallet/abc']:
            response = client.get(route)
            assert response.status_code == 200
            assert 'Source freshness' in response.text
            if populated:
                assert gid in response.text
            else:
                assert 'No data yet. Run <code>cdash tick</code>.' in response.text
        health = client.get('/health').text
        if populated:
            assert 'hl:UNKNOWN' in health and 'failed' in health
            assert '&lt;script&gt;failed&lt;/script&gt;' in health
            assert 'Run timings: <span title="not available:' in health
        assert 'Arrives in phase 4' in client.get('/wallets').text
        assert 'Arrives in phase 5' in client.get('/setups').text
    assert not data_paths().db_path.exists()
    assert not data_paths().app_db.exists()


@pytest.mark.parametrize('host', ['100.91.17.94:8502', 'localhost', '127.0.0.1', 'testserver', 'kk-vps1', 'kk-vps1.tail.example'])
def test_allowed_hosts(host):
    with client_for(create_app()) as client:
        assert client.get('/', headers={'host': host}).status_code == 200


@pytest.mark.parametrize('host', ['example.com', '100.91.17.95', 'evil-kk-vps1', 'localhost.evil'])
def test_host_rejected(host):
    with client_for(create_app()) as client:
        assert client.get('/', headers={'host': host}).status_code == 400


def test_one_snapshot_and_stale_banner(monkeypatch):
    first = generation()
    second = generation(1)
    (data_paths().generations / second / 'health.json').unlink()
    original = reader.open_current
    calls = []

    def capture(paths):
        snapshot = original(paths)
        calls.append(snapshot)
        generation(2)  # swap current after this request has captured its generation
        return snapshot

    monkeypatch.setattr(reader, 'open_current', capture)
    with client_for(create_app()) as client:
        text = client.get('/health').text
    assert len(calls) == 1
    assert first in text and 'Stale data:' in text and 'run-0' in text
    assert 'run-2' not in text


def test_missing_artifacts():
    write(data_paths())
    with client_for(create_app()) as client:
        text = client.get('/health').text
        assert 'Source status not available.' in text
        assert 'List not available.' in text


def test_assets_and_theme():
    with client_for(create_app()) as client:
        response = client.get('/vendor/plotly.min.js')
        assert response.status_code == 200
        assert 'plotly.js' in response.text[:1000]
        css = client.get('/static/app.css').text + client.get('/static/cdash.css').text
        js = client.get('/static/plotly-charts.js').text
        variables = set(re.findall(r'var\(--([\w-]+)\)', js)) - {'name'}
        variables.update(re.findall(r'v\("([\w-]+)"\)', js))
        assert {'line', 'line-2', 'dim', 'mut', 'mono', 'panel-2', 'fg'} <= variables
        assert variables <= set(re.findall(r'--([\w-]+)\s*:', css))
        assert 'MIT, Leonxlnx' in css
        for name in ['charts.js', 'htmx.min.js']:
            assert client.get('/static/' + name).status_code == 200


def test_no_duckdb_in_subprocess():
    result = subprocess.run([sys.executable, '-c', '''
import socket
socket.socket.connect = lambda *args: (_ for _ in ()).throw(AssertionError('network'))
import sys
from cdash.web.app import create_app
create_app()
assert 'duckdb' not in sys.modules
'''], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert not data_paths().root.exists()


def test_serve(monkeypatch):
    calls = []
    monkeypatch.setattr('uvicorn.run', lambda app, **kwargs: calls.append((app, kwargs)))
    result = CliRunner().invoke(cli, ['serve'])
    assert result.exit_code == 0, result.output
    assert calls[0][1] == {'host': '100.91.17.94', 'port': 8502}
    assert calls[0][0].state.paths == data_paths()


def test_plot_holes_and_provenance():
    figure = time_series({'OI': [('2026-12-07', 1), ('2026-12-08', float('nan'))]},
                         title='OI', unit='USD', source='hl', as_of=NOW.isoformat())
    assert figure['data'][0]['y'] == [1, None]
    assert figure['data'][0]['connectgaps'] is False
    assert figure['layout']['meta']['source'] == 'hl'
    json.dumps(figure, allow_nan=False)
    bars = signed_bars(['a', 'b'], [1, -1], title='Change', unit='USD', source='hl',
                       as_of=NOW.isoformat())
    assert bars['data'][0]['marker']['color'] == ['#44a282', '#e5566f']


def test_tile_contract():
    from jinja2 import Environment, FileSystemLoader

    env = Environment(loader=FileSystemLoader(Path('src/cdash/web/templates')), autoescape=True)
    from cdash.web.formatting import FILTERS
    env.filters.update(FILTERS)
    tile = env.get_template('_macros.html').module.tile
    text = tile('OI', 10, {'1h': 0}, 'hl', NOW.isoformat(), 'partial')
    assert all(value in text for value in ['1h: 0', 'title="not available: no published observation"', '—',
                                          'hl', NOW.isoformat(), 'partial'])
