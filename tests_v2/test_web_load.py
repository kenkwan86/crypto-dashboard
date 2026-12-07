"""Exercise real HTTP rendering while immutable generations publish and expire."""

import importlib
import json
from datetime import timedelta
from threading import Event, Thread
from types import SimpleNamespace

import pandas as pd

from cdash.ops.locks import db_lock
from cdash.paths import data_paths
from cdash.serving.publish import Artifact, publish
from cdash.serving.reader import open_current
from cdash.web.app import NAV_GROUPS, create_app
from tests_v2.test_serving import NOW
from tests_v2.test_web import client_for
from tests_v2.test_web_pages import populated

CLASSES = ('crypto', 'equity', 'index', 'commodity', 'fx', 'pre_ipo', 'unclassified')


def test_publish_under_load(monkeypatch):
    paths = data_paths()
    populated()
    seed = open_current(paths)
    artifacts = {name: Artifact(entry['kind'], seed.table(name))
                 for name, entry in seed.manifest['artifacts'].items()}
    artifacts['wallet_profiles'] = Artifact('intraday', pd.DataFrame([dict(
        address='example', daily='[]', trips='[]', positions='[]', prints='[]', markets='[]',
        source='synthetic', as_of=NOW)]))
    latest = artifacts['latest_snapshots'].content
    rows = []
    for asset_class in CLASSES:
        row = latest.iloc[0].to_dict()
        row.update(instrument_id=f'hl:test:{asset_class}', asset_class=asset_class,
                   bucket='crypto majors' if asset_class == 'crypto' else asset_class)
        rows.append(row)
    artifacts['latest_snapshots'] = Artifact('intraday', pd.DataFrame(rows))
    # Deterministic publisher suffix lets every fixture row contain the actual id.
    monkeypatch.setattr(importlib.import_module('cdash.serving.publish'), 'uuid4',
                        lambda: SimpleNamespace(hex='abcdef'))
    published, errors = [], []
    finished = Event()
    readers_ready = [Event(), Event()]

    def write(n):
        now = NOW + timedelta(seconds=n)
        gid = f'{now:%Y%m%dT%H%M%S.%f}-abcdef'
        marked = {name: Artifact(artifact.kind, artifact.content.assign(generation_id=gid))
                  for name, artifact in artifacts.items()}
        marked['health'] = Artifact('intraday', {'generation_id': gid})
        with db_lock(paths, job='load-test'):
            assert publish(paths, marked, now) == gid
        published.append(gid)

    write(1)

    def writer():
        try:
            for ready in readers_ready:
                ready.wait()
            for n in range(2, 61):
                write(n)
        except BaseException as error:
            errors.append(error)
        finally:
            finished.set()

    thread = Thread(target=writer, daemon=True)
    seen = set()

    def consistent(report):
        gid = report['generation_id']
        assert gid is not None
        seen.add(gid)
        assert report['artifacts']
        for name, reads in report['artifacts'].items():
            for ids in reads:
                if name in artifacts or name == 'health':
                    assert ids == [gid], (name, ids, gid)

    routes = [route for _, pages in NAV_GROUPS for _, route in pages]
    routes += [f'/m/hl:test:{asset_class}' for asset_class in CLASSES] + ['/wallet/example']

    def read(ready):
        try:
            with client_for(create_app(debug=True)) as client:
                def check_generation():
                    response = client.get('/_debug/generation')
                    assert response.status_code == 200
                    report = response.json()
                    assert set(report['artifacts']) == {*artifacts, 'health'}
                    consistent(report)

                # Both readers observe the seed before the publisher starts.
                check_generation()
                ready.set()
                while True:
                    for route in routes:
                        response = client.get(route)
                        assert response.status_code == 200, route
                        consistent(json.loads(response.headers['X-CDash-Generation']))
                        check_generation()
                    if finished.is_set():
                        break
                # Observe the final generation even if publication finished mid-request.
                check_generation()
        except BaseException as error:
            errors.append(error)
        finally:
            ready.set()

    readers = [Thread(target=read, args=(ready,), daemon=True) for ready in readers_ready]
    for reader in readers:
        reader.start()
    thread.start()
    thread.join()
    for reader in readers:
        reader.join()
    assert all(not reader.is_alive() for reader in readers)
    assert not thread.is_alive()
    assert not errors
    assert len(published) == 60
    assert len(published) > 48, 'Exercise retention as well as pointer swaps'
    assert len(seen) > 1
    assert len(list(paths.generations.iterdir())) == 48


def test_debug_is_opt_in_and_empty():
    for debug in (False, True):
        with client_for(create_app(debug=debug)) as client:
            response = client.get('/_debug/generation')
            assert response.status_code == (200 if debug else 404)
            if debug:
                assert response.json() == {'generation_id': None, 'artifacts': {}}
            else:
                assert 'X-CDash-Generation' not in client.get('/').headers
