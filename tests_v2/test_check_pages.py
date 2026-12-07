"""The operational checker is tested with synthetic HTTP responses, never sockets."""

from io import BytesIO
from urllib.error import HTTPError, URLError

import pytest

from tools.check_pages import check


class Response(BytesIO):
    status = 200


def test_checker_discovers_sidebar_and_asset_classes(capsys):
    calls = []
    pages = {
        '/': '<nav><a href="/">Home</a><a href="/crypto">Crypto</a><a href="/tradfi">Macro</a></nav>',
        '/crypto': '<a href="/m/hl:BTC" data-asset-class="crypto">BTC</a>'
                   '<a href="/m/hl:ETH" data-asset-class="crypto">ETH</a>',
        '/tradfi': ''.join(f'<a href="/m/{kind}" data-asset-class="{kind}">Market</a>'
                          for kind in ('equity', 'index', 'commodity', 'fx', 'pre_ipo', 'unclassified')),
    }

    def fetch(url, timeout):
        assert timeout == 15
        route = url.removeprefix('http://testserver')
        calls.append(route)
        return Response(pages.get(route, '').encode())

    assert check('http://testserver', fetch=fetch) == 0
    assert len(calls) == 10
    assert '/m/hl:BTC' in calls and '/m/hl:ETH' not in calls
    assert '200' in capsys.readouterr().out


@pytest.mark.parametrize('error', [HTTPError('http://testserver', 503, 'Unavailable', {}, None),
                                   URLError('offline'), TimeoutError()])
def test_checker_fails_on_http_or_connection_error(error, capsys):
    def fetch(url, timeout):
        raise error
    assert check('http://testserver', fetch=fetch) == 1
    assert 'no sidebar routes' in capsys.readouterr().out


def test_checker_empty_data_reports_missing_markets(capsys):
    assert check('http://testserver', fetch=lambda *a, **kw: Response(
        b'<nav><a href="/">Home</a></nav>')) == 0
    assert 'market detail checks unavailable' in capsys.readouterr().out
