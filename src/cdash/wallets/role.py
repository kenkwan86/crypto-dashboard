"""Monthly role cache records, ready for the scorer to persist on wallets.

The caller owns the cache mapping (address -> record), loaded from wallets.role.
This module never opens storage or holds a database lock during a request.
"""

import pandas as pd

from cdash.sources.hyperliquid import timestamp


def role(client, address, *, now, cache):
    now = timestamp(now)
    address = address.lower()
    previous = cache.get(address)
    if previous is not None:
        checked = timestamp(previous['checked_at'])
        if checked <= now < checked + pd.Timedelta(days=30):
            return dict(previous)

    def parse(payload):
        value = payload['role']
        if value not in {'user', 'vault', 'subAccount', 'agent', 'missing'}:
            raise ValueError('Unknown wallet role')
        return dict(role=value, master=payload.get('data', {}).get('master'), checked_at=now)

    record = client.request('userRole', user=address, parser=parse)
    cache[address] = record
    return dict(record)
