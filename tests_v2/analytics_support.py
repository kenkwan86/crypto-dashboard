"""Synthetic v1-shaped fixtures written directly to temporary v2 tables."""

import pandas as pd

from cdash.analytics import data_access as da
from cdash.paths import data_paths
from cdash.store import market


class AnalyticsStore:
    def setUp(self):
        self.paths = data_paths()
        self.root = self.paths.root
        self.paths.ensure()
        with market.write_session(self.paths, 'test') as conn:
            market.run_migrations(conn)

    def write(self, table, name, rows):
        frame = pd.DataFrame(rows)
        if frame.empty:
            return
        for field in da.SCHEMAS[table].split(', '):
            column, _ = field.split()
            if column not in frame:
                frame[column] = None
        frame['ts'] = pd.to_datetime(frame['ts'], utc=True)
        if 'ingested_at' not in frame:
            frame['ingested_at'] = None
        frame['import_source'] = name
        target = {'ohlcv': 'candles', 'open_interest': 'market_snapshots'}.get(table, table)
        with market.write_session(self.paths, 'test') as conn:
            if 'symbol' in frame:
                instruments = []
                ids = []
                for row in frame.itertuples():
                    venue = 'coinalyze' if table == 'liquidations' else {
                        'hyperliquid': 'hl', 'coinalyze_agg': 'coinalyze'}.get(row.exchange, row.exchange)
                    key = f'{venue}:{row.symbol}'
                    ids.append(key)
                    instruments.append(dict(instrument_id=key, venue=venue, dex='main',
                                            base=row.symbol, legacy_symbol=row.symbol))
                market.upsert(conn, 'instruments', pd.DataFrame(instruments).drop_duplicates('instrument_id'), ['instrument_id'])
                frame['instrument_id'] = ids
                frame = frame.drop(columns=['symbol', 'exchange'], errors='ignore')
                if table == 'ohlcv':
                    frame['interval'] = '1h'
            if table == 'options_chain':
                frame['legacy_expiry'] = frame.expiry
                frame['expiry'] = pd.to_datetime(frame.expiry, format='%d%b%y', utc=True)
            keys = {'candles': ['instrument_id', 'interval', 'ts'],
                    'funding': ['instrument_id', 'ts'],
                    'market_snapshots': ['instrument_id', 'ts'],
                    'liquidations': ['instrument_id', 'ts', 'interval'],
                    'options_dvol': ['currency', 'ts'], 'options_chain': ['instrument', 'ts']}[target]
            market.upsert(conn, target, frame, keys)

    def write_universe(self, frame, effective_at='2019-01-01T00:00Z'):
        instruments, members = [], []
        for rank, row in enumerate(frame.to_dict('records'), 1):
            for exchange in ('binance', 'bybit', 'hyperliquid'):
                symbol = row.get(exchange + '_symbol')
                if pd.isna(symbol):
                    continue
                venue = 'hl' if exchange == 'hyperliquid' else exchange
                key = f'{venue}:{row["base"]}'
                instruments.append(dict(instrument_id=key, venue=venue, dex='main', base=row['base'],
                                        legacy_symbol=row['base'], exchange_symbol=symbol))
                members.append(dict(as_of=pd.Timestamp(effective_at), instrument_id=key, rank=rank))
        with market.write_session(self.paths, 'test') as conn:
            market.upsert(conn, 'instruments', pd.DataFrame(instruments), ['instrument_id'])
            market.upsert(conn, 'universe_membership', pd.DataFrame(members), ['as_of', 'instrument_id'])
