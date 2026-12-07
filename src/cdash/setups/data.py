"""Bounded research reads and the registered observation-availability assumption."""
from functools import lru_cache

import pandas as pd

from cdash.setups.config import load_costs
from cdash.store.market import identifier

LIMITATION = ('historical_availability_assumption: imported v1 ingested_at is unknown; '
              'publication lags are assumed, not verified ingestion times. Stored revisions '
              'and instrument metadata cannot reconstruct an earlier vintage.')


def utc(value):
    value = pd.Timestamp(value)
    return value.tz_localize('UTC') if value.tzinfo is None else value.tz_convert('UTC')


@lru_cache(maxsize=32768)
def cash_open(now):
    from cdash.serving.artifacts import cash_session
    return cash_session(utc(now))[0] is True


class Data:
    """Never queries observations beyond now. Trigger masks add per-row cutoffs.

    Availability is an index, not a backfilled feature: later observations cannot
    enter an earlier rolling window. Exact reindexing preserves holes.
    """
    def __init__(self, conn, now):
        self.conn, self.now = conn, utc(now)
        self.instruments = conn.execute('SELECT * FROM instruments').df().set_index('instrument_id')
        # The market schema uses crypto; the registered cost sampler splits it
        # into BTC/ETH majors and other crypto. Keep that exact classification.
        crypto = self.instruments.asset_class.eq('crypto')
        self.instruments.loc[crypto, 'asset_class'] = 'crypto_alt'
        self.instruments.loc[crypto & self.instruments.base.isin(['BTC', 'ETH']), 'asset_class'] = 'crypto_major'
        self.members = conn.execute('''SELECT * FROM universe_membership
            WHERE as_of <= ? AND (ingested_at IS NULL OR ingested_at <= ?)''',
                                    [self.now, self.now]).df()
        self.cache = {}
        self.eligible = {}

    def rows(self, table, instrument=None, *, allow_stale=False):
        key = table, instrument, allow_stale
        if key not in self.cache:
            where, params = 'ts <= ?', [self.now]
            if instrument is not None:
                where += ' AND instrument_id = ?'
                params.append(instrument)
            frame = self.conn.execute(f'SELECT * FROM {identifier(table)} WHERE {where} ORDER BY ts', params).df()
            if not frame.empty:
                # DuckDB may return Etc/UTC (or a session-local timezone). Use
                # one dtype for range endpoints and as-of joins with supplied now.
                for column in ('ts', 'ingested_at'):
                    frame[column] = pd.to_datetime(frame[column], utc=True).astype('datetime64[ns, UTC]')
                lag = pd.Series(pd.Timedelta(0), index=frame.index)
                if table in {'candles', 'liquidations'}:
                    lag = pd.to_timedelta(frame['interval'].str.replace('d', 'D', regex=False), errors='coerce')
                elif table == 'market_snapshots':
                    lag[:] = pd.Timedelta('1h')
                elif table == 'funding':
                    lag = pd.to_timedelta(frame.interval_h.where(frame.kind.ne('settled'), 0), unit='h')
                assumed = frame.ts + lag
                frame['available'] = frame.ingested_at.fillna(assumed)
                historical = pd.Series(False, index=frame.index)
                if table in {'candles', 'liquidations'}:
                    historical[:] = True
                elif table == 'funding':
                    historical = frame.kind.eq('settled')
                elif table == 'market_snapshots':
                    origin = frame.import_source.fillna('')
                    historical = (origin.str.contains('/open_interest/', regex=False)
                                  | origin.str.startswith('v1:open_interest/'))
                    historical &= frame.source.isin(['binance', 'coinalyze_agg'])
                frame.loc[historical, 'available'] = assumed.loc[historical]
                # An unfinished candle is never available, even with an early ingest stamp.
                if table in {'candles', 'liquidations'}:
                    frame['available'] = frame[['available']].assign(end=assumed).max(axis=1)
                frame = frame[(frame.available <= self.now) & (frame.ts <= frame.available)]
                # Late imports cannot masquerade as current prices or positioning.
                if table == 'market_snapshots':
                    max_age = pd.Series(pd.Timedelta('5min'), index=frame.index)
                    max_age.loc[frame.ingested_at.isna() | historical.reindex(frame.index)] = pd.Timedelta('1h')
                elif table in {'candles', 'liquidations'}:
                    max_age = pd.to_timedelta(frame['interval'].str.replace('d', 'D', regex=False), errors='coerce') * 2
                else:
                    max_age = pd.to_timedelta(frame.interval_h, unit='h')
                if not allow_stale:
                    frame = frame[(frame.available - frame.ts) <= max_age]
            self.cache[key] = frame
        return self.cache[key].copy()

    def listing_age(self, instrument, times):
        """Conservative age bound from observations available at each trigger."""
        listed = self.instruments.loc[instrument, 'listed_at']
        evidence = []
        for table in ('candles', 'market_snapshots', 'funding'):
            frame = self.rows(table, instrument, allow_stale=True)
            if not frame.empty:
                evidence.append(frame[['ts', 'available']])
        bound = pd.Series(pd.NaT, index=times, dtype='datetime64[ns, UTC]')
        if pd.notna(listed):
            bound[:] = utc(listed)
        if evidence:
            observations = pd.concat(evidence).sort_values('available')
            observations['first'] = observations.ts.cummin()
            matched = pd.merge_asof(
                pd.DataFrame({'available': pd.DatetimeIndex(times).as_unit('ns')}),
                observations[['available', 'first']], on='available', direction='backward')
            first = pd.Series(matched['first'].array, index=times)
            bound = pd.concat([bound, first], axis=1).min(axis=1)
        return pd.Series(times, index=times) - bound

    def member(self, instrument, times):
        """Latest complete membership snapshot for this venue; removal stays removal."""
        venue = self.instruments.loc[instrument, 'venue']
        ids = self.instruments.index[self.instruments.venue.eq(venue)]
        members = self.members[self.members.instrument_id.isin(ids)].copy()
        if members.empty:
            return pd.Series(False, index=times)
        members['effective'] = members.ingested_at.fillna(members.as_of)
        members['effective'] = members[['effective', 'as_of']].max(axis=1)
        snapshots = members.groupby('as_of').agg(effective=('effective', 'max'))
        snapshots = snapshots.sort_values('effective')
        mask = pd.Series(False, index=times)
        for as_of, row in snapshots.iterrows():
            mask.loc[times >= row.effective] = instrument in set(
                members.loc[members.as_of.eq(as_of), 'instrument_id'])
        return mask

    def series(self, table, instrument, column, *, frequency='1h', interval=None):
        frame = self.rows(table, instrument)
        if interval is not None and not frame.empty:
            frame = frame[frame['interval'].eq(interval)]
        if frame.empty:
            return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz='UTC'))
        frame = frame.sort_values(['available', 'ts'])
        return frame.set_index(frame.available.dt.ceil(frequency))[column].groupby(level=0).last()

    def price(self, instrument, forward=False):
        if forward:
            frame = self.rows('market_snapshots', instrument)
            if frame.empty:
                return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz='UTC'))
            # Execution prices retain their observation slot. Rounding availability
            # up would let the triggering snapshot masquerade as the next snapshot.
            return frame.set_index('ts').mark_px.sort_index()
        return self.series('candles', instrument, 'close', interval='1h')

    def funding(self, instrument, index):
        frame = self.rows('funding', instrument)
        if frame.empty:
            return pd.Series(float('nan'), index=index)
        frame = frame[frame.kind.eq('settled') & frame.interval_h.gt(0)].sort_values('available')
        target = pd.DataFrame({'available': pd.DatetimeIndex(index).tz_convert('UTC').as_unit('ns')})
        merged = pd.merge_asof(target, frame[['available', 'ts', 'rate', 'interval_h']],
                               on='available', direction='backward')
        rate = merged.rate / merged.interval_h
        rate = rate.where((merged.available - merged.ts) < pd.to_timedelta(merged.interval_h, unit='h'))
        return pd.Series(rate.to_numpy(), index=index)

    def cost(self, instrument):
        row = self.instruments.loc[instrument]
        return load_costs().for_backtest(row.asset_class, row.venue,
                                        hip3=row.venue == 'hl' and row.dex not in (None, '', 'main'))

    def oi(self, instrument):
        """Freeze at the first source with observations; Binance wins simultaneous starts."""
        base = self.instruments.loc[instrument, 'base']
        candidates = self.instruments[self.instruments.base.eq(base)]
        choices = []
        for iid, row in candidates.iterrows():
            if row.venue not in ('binance', 'coinalyze'):
                continue
            values = self.series('market_snapshots', iid, 'oi_usd').dropna()
            if len(values):
                choices.append((values.index.min(), row.venue != 'binance', iid, values))
        if not choices:
            return pd.Series(dtype=float, index=pd.DatetimeIndex([], tz='UTC')), 'unavailable'
        _, _, iid, values = min(choices, key=lambda item: item[:3])
        return values, iid + (' (Coinalyze aggregate fallback)' if 'coinalyze' in iid else '')
