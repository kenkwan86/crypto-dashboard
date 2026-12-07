"""Thin wallet fetchers. Inject the shared budgeted Hyperliquid client.

Incomplete paging is explicit, so the job can record a quality event. A full
page consisting of one millisecond cannot be advanced safely by this API;
return paging_stalled rather than skipping that millisecond or looping forever.
"""

from dataclasses import dataclass

from cdash.sources.hyperliquid import Hyperliquid, timestamp
from cdash.wallets.common import milliseconds
from cdash.wallets.role import role


@dataclass
class PageResult:
    rows: list[dict]
    ceiling_hit: bool = False
    paging_stalled: bool = False
    spot_count: int = 0

    @property
    def complete(self):
        return not (self.ceiling_hit or self.paging_stalled)


class WalletFetcher:
    def __init__(self, client: Hyperliquid, *, now, role_cache=None):
        self.client = client
        self.now = timestamp(now)
        self.role_cache = {} if role_cache is None else role_cache

    def _pages(self, address, start_ms, *, funding=False, initial_page=None):
        limit = 500 if funding else 2000
        kind = 'userFunding' if funding else 'userFillsByTime'
        cursor, unique = int(start_ms), {}
        result = PageResult([])
        while cursor <= milliseconds(self.now):
            def parse(payload):
                if not isinstance(payload, list) or len(payload) > limit:
                    raise ValueError('Invalid wallet page')
                for row in payload:
                    int(row['time'])
                    if funding:
                        row['delta']['coin']
                    else:
                        row['tid']
                        row['coin']
                return payload

            params = dict(user=address.lower(), startTime=cursor,
                          endTime=milliseconds(self.now))
            if not funding:
                params['aggregateByTime'] = False
            if initial_page is not None:
                page, initial_page = parse(initial_page), None
            else:
                page = self.client.request(kind, parser=parse, **params)
            before = len(unique)
            for row in page:
                if not start_ms <= int(row['time']) <= milliseconds(self.now):
                    continue
                key = (int(row['time']), row['delta']['coin']) if funding else str(row['tid'])
                unique.setdefault(key, row)
                if not funding and len(unique) >= 10_000:
                    result.ceiling_hit = True
                    break
            if result.ceiling_hit or len(page) < limit:
                break
            last = max(int(row['time']) for row in page)
            if last < cursor or (last == cursor and len(unique) == before):
                result.paging_stalled = True
                break
            cursor = last  # Inclusive: the next page may contain more fills at this millisecond.
        rows = list(unique.values())
        if not funding:
            result.spot_count = sum(r['coin'].startswith('@') for r in rows)
            rows = [r for r in rows if not r['coin'].startswith('@')]
        result.rows = sorted(rows, key=lambda r: (int(r['time']),
                             r['delta']['coin'] if funding else int(r['tid'])))
        return result

    def fills_since(self, address, start_ms, *, initial_page=None):
        return self._pages(address, start_ms, initial_page=initial_page)

    def funding_since(self, address, start_ms):
        return self._pages(address, start_ms, funding=True)

    def positions(self, address, dex):
        """Return a venue account value even when that venue has no positions."""
        def parse(payload):
            rows = []
            for item in payload['assetPositions']:
                p = item['position']
                coin = p['coin']
                if (dex and not coin.startswith(dex + ':')) or (not dex and ':' in coin):
                    raise ValueError('Position does not match venue')
                size = float(p['szi'])
                rows.append(dict(ts=self.now, address=address.lower(), instrument='hl:' + coin,
                                 size=size, entry=None if p['entryPx'] is None else float(p['entryPx']),
                                 notional_usd=float(p['positionValue']) * (1 if size >= 0 else -1),
                                 unrealized_pnl=float(p['unrealizedPnl']),
                                 leverage=float(p['leverage']['value']),
                                 liquidation_price=None if p.get('liquidationPx') is None
                                 else float(p['liquidationPx'])))
            return dict(address=address.lower(), dex=dex, ts=self.now, positions=rows,
                        account_value=float(payload['marginSummary']['accountValue']))
        return self.client.request('clearinghouseState', user=address.lower(), dex=dex, parser=parse)

    def role(self, address):
        return role(self.client, address, now=self.now, cache=self.role_cache)
