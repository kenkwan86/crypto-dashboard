#!/usr/bin/env python3
"""Check sidebar routes and one published market per asset class; no local data reads."""

import argparse
from html.parser import HTMLParser
from time import perf_counter
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import urlopen


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_nav = False
        self.routes = []
        self.markets = {}

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == 'nav':
            self.in_nav = True
        if tag == 'a':
            href = attrs.get('href', '')
            if self.in_nav and href.startswith('/') and not href.startswith('//'):
                self.routes.append(href)
            asset_class = attrs.get('data-asset-class')
            if href.startswith('/m/') and asset_class and asset_class != 'nan':
                self.markets.setdefault(asset_class, href)

    def handle_endtag(self, tag):
        if tag == 'nav':
            self.in_nav = False


def check(base_url, *, timeout=15, fetch=urlopen):
    links = Links()
    failed = False

    def get(route):
        nonlocal failed
        start = perf_counter()
        try:
            with fetch(urljoin(base_url.rstrip('/') + '/', route), timeout=timeout) as response:
                status = response.status
                body = response.read().decode('utf-8')
        except HTTPError as error:
            status, body = error.code, ''
            error.close()
        except (URLError, TimeoutError, OSError) as error:
            status, body = type(error).__name__, ''
        print(f'{str(status):>5} {(perf_counter() - start) * 1000:9.1f} ms  {route}')
        failed |= status != 200
        if status == 200:
            links.feed(body)

    get('/')
    routes = list(dict.fromkeys(links.routes))
    if not routes:
        print('FAIL: no sidebar routes found')
        failed = True
    for route in routes:
        if route != '/':
            get(route)
    for asset_class, route in sorted(links.markets.copy().items()):
        print(f'Asset class: {asset_class}')
        get(route)
    if not links.markets:
        print('No published market links; market detail checks unavailable.')
    return int(failed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('base_url')
    parser.add_argument('--timeout', type=float, default=15)
    args = parser.parse_args()
    return check(args.base_url, timeout=args.timeout)


if __name__ == '__main__':
    raise SystemExit(main())
