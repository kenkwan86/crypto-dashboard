"""Failed publication is rolled back and diagnosed in a local job log."""
import json

import pandas as pd

from cdash.paths import data_paths
from cdash.pipeline import jobs
from cdash.sources.result import Result
from cdash.store import market


def test_collect_write_traceback_and_short_status(monkeypatch):
    def fail(*args, **kwargs):
        raise AttributeError('synthetic publication failure')

    monkeypatch.setattr(jobs, 'publish', fail)
    paths = data_paths()
    assert jobs.execute(paths, 'collect', pd.Timestamp('2026-12-07T16:00Z'),
                        lambda: [('fixture', Result())]) == 1
    log = (paths.logs / 'collect.log').read_text()
    assert 'Traceback (most recent call last)' in log
    assert 'AttributeError: synthetic publication failure' in log
    status = json.loads((paths.status / 'collect.json').read_text())
    assert status['errors'][-1]['message'] == 'Job failed (AttributeError)'
    with market.connect(paths) as conn:
        assert conn.execute('SELECT count(*) FROM runs').fetchone()[0] == 0
