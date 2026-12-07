"""Serving builders: queries on the caller's locked connection, no source calls."""
import json
import shutil
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from cdash.analytics import (
    crowding,
    flush,
    funding_basis,
    liquidations,
    options_metrics,
    regime,
    regime_returns,
    vol,
    zscores,
)
from cdash.analytics import data_access as da
from cdash.serving.publish import Artifact

LIMITATIONS = ('Descriptive only, not a sizing rule. Prior-history quintiles need 365 days. '
               'Historical universe membership and legacy availability times are unknown; '
               'source revisions, survivorship and overlapping returns limit interpretation. '
               'Daily return endpoints require complete candles.')
BUCKET = """CASE WHEN asset_class = 'crypto' THEN
    CASE WHEN base IN ('BTC','ETH','SOL','HYPE') THEN 'crypto majors' ELSE 'crypto alts' END
    ELSE coalesce(asset_class, 'unclassified') END"""
HISTORY = ('crypto_cross_section', 'regime', 'regime_returns', 'liquidations_daily',
           'flush_events', 'top_flush_now', 'oi_history_hourly', 'funding_history_hourly',
           'options_metrics', 'lab_regime_buckets', 'market_detail_series')

COLUMNS = {
    'crypto_cross_section': ['symbol', 'funding_rate', 'funding_z90', 'oi_usd', 'oi_z90', 'oi_src', 'crowding', 'binance_hyperliquid_apr_%'],
    'regime': ['ts', 'regime', 'funding_z', 'funding_pct', 'oi_z', 'momentum_z', 'breadth', 'dvol_pct', 'n_components'],
    'regime_returns': ['bucket', 'n_days', 'avg_coins', 'limitations'],
    'lab_regime_buckets': ['bucket', 'n_days', 'avg_coins', 'limitations'],
    'liquidations_daily': ['symbol', 'day', 'long_usd', 'short_usd'],
    'flush_events': ['symbol', 'ts', 'side', 'usd', 'ratio', 'z'],
    'top_flush_now': ['symbol', 'ts', 'window', 'usd', 'ratio', 'z', 'oi_usd', 'oi_src'],
    'options_metrics': ['component', 'currency', 'ts', 'expiry', 'atm_iv', 'rr25'],
}


def data_root_bytes(root):
    """Count allocated bytes once per inode, including hard-linked generations."""
    seen, total = set(), 0
    for path in root.rglob('*'):
        if path.is_symlink() or not path.is_file():
            continue
        stat = path.stat()
        key = (stat.st_dev, stat.st_ino)
        if key not in seen:
            total += stat.st_blocks * 512
            seen.add(key)
    return total


@lru_cache(maxsize=1)
def calendars():
    return yaml.safe_load((Path(__file__).resolve().parents[3] / 'config/calendars.yaml').read_text())


def cash_session(now):
    """NYSE session status and last completed close, with an explicit fallback."""
    now = pd.Timestamp(now).tz_convert('UTC')
    try:
        import pandas_market_calendars as mcal
    except ImportError:
        local = now.tz_convert('America/New_York')
        config = calendars()['NYSE']
        if local.year not in (2026, 2027):
            return None, None, 'NYSE fallback calendar unavailable outside 2026–2027'
        holidays = set(config['holidays'])
        day = local.normalize()
        def bounds(day):
            close = config.get('early_closes', {}).get(day.strftime('%Y-%m-%d'), '16:00')
            h, m = map(int, close.split(':'))
            # Localize wall times separately to avoid DST arithmetic across sessions.
            date = day.strftime('%Y-%m-%d')
            return (pd.Timestamp(date + ' 09:30', tz='America/New_York'),
                    pd.Timestamp(f'{date} {h:02}:{m:02}', tz='America/New_York'))
        def valid(d):
            return d.weekday() < 5 and d.strftime('%Y-%m-%d') not in holidays
        opening, closing = bounds(day)
        is_open = valid(day) and opening <= local < closing
        while not valid(day) or bounds(day)[1] > local:
            day = day - pd.DateOffset(days=1)
        return bool(is_open), bounds(day)[1].tz_convert('UTC'), 'NYSE configured regular-hours fallback'
    schedule = mcal.get_calendar('NYSE').schedule(
        start_date=(now - pd.Timedelta(days=15)).date(), end_date=now.date())
    opened = ((schedule.market_open <= now) & (now < schedule.market_close)).any()
    closed = schedule.loc[schedule.market_close <= now, 'market_close']
    return bool(opened), closed.iloc[-1] if len(closed) else None, 'pandas-market-calendars NYSE'


def _frame(frame, now, source):
    frame = frame.copy()
    if not isinstance(frame.index, pd.RangeIndex):
        if isinstance(frame.index, pd.DatetimeIndex) and frame.index.name is None:
            frame.index.name = 'ts'
        frame = frame.reset_index()
    if 'as_of' not in frame:
        frame['as_of'] = now
    if 'source' not in frame:
        frame['source'] = source
    return frame


def _health(conn, paths, now, run_id, stages, latest):
    events = conn.execute('SELECT * FROM quality_events WHERE ts <= ? ORDER BY ts, source', [now]).df()
    runs = conn.execute('SELECT * FROM runs WHERE started_at <= ? ORDER BY started_at, run_id', [now]).df()
    states = {}
    records = []
    for row in runs.itertuples():
        records.append((row.run_id, row.started_at, json.loads(row.stages or '{}')))
    if run_id not in set(runs.run_id):
        records.append((run_id, now, stages))
    for rid, ts, stage_map in records:
        failures = events[events.run_id.eq(rid)]
        for source in set(stage_map) | set(failures.source):
            if source in {'ingest', 'publish'}:
                continue
            state = states.setdefault(source, dict(last_good_at=None, failing_streak=0))
            entry = stage_map.get(source, {})
            problems = failures[failures.source.eq(source) | failures.source.str.startswith(source + ':')]
            failed = entry.get('status') in {'failed', 'degraded', 'busy'} or problems.severity.eq('error').any()
            status = 'failed' if failed else 'warning' if len(problems) else entry.get('status', 'warning')
            if failed:
                state['failing_streak'] += 1
            elif entry.get('status') == 'ok':
                state['last_good_at'] = ts.isoformat()
                state['failing_streak'] = 0
            state.update(status=status, rows=entry.get('rows'), as_of=ts.isoformat(), source=source)
    # Events without a run record still remain visible.
    for source, group in events.groupby('source'):
        if source not in states:
            states[source] = dict(source=source, status='failed', last_good_at=None,
                                  failing_streak=int(group.run_id.nunique()), as_of=group.ts.max().isoformat())
    coverage = latest.groupby('source').size().to_dict()
    for source, state in states.items():
        state['coverage'] = coverage.get(source, 0)
    disk = shutil.disk_usage(paths.root)
    return dict(run_id=run_id, as_of=now.isoformat(), source='runs / quality_events / market_snapshots / filesystem',
                per_source_status=states,
                quality_events=json.loads(events[events.run_id.eq(run_id)].to_json(orient='records', date_format='iso')),
                coverage=coverage,
                run_times=json.loads(runs[['job', 'started_at', 'finished_at', 'status']].tail(20).to_json(orient='records', date_format='iso')),
                data_root_bytes=data_root_bytes(paths.root),
                unclassified_instrument_count=conn.execute(
                    "SELECT count(*) FROM instruments WHERE asset_class='unclassified' AND first_seen_at <= ? AND (delisted_at IS NULL OR delisted_at > ?)", [now, now]).fetchone()[0],
                disk=dict(total_bytes=disk.total, used_bytes=disk.used, free_bytes=disk.free,
                          as_of=now.isoformat(), source='filesystem containing CDASH_DATA'))


def build(conn, paths, now, run_id, stages, *, history=False):
    """Return artifact payloads and missing-input notes. Caller retains its transaction."""
    now = da.analytics_now(now)
    conn.execute("SET timezone = 'UTC'")
    artifacts, notes = {}, {}
    def add(name, frame, kind='intraday', source='market_snapshots'):
        frame = _frame(frame, now, source)
        for column in COLUMNS.get(name, []):
            if column not in frame:
                frame[column] = pd.Series(index=frame.index, dtype=object)
        if frame.empty:
            notes[name] = 'No usable inputs at or before as_of.'
        artifacts[name] = Artifact(kind, frame)
        return frame
    latest = conn.execute(f"""
        SELECT s.*, i.* EXCLUDE (instrument_id), {BUCKET} AS bucket
        FROM market_snapshots s LEFT JOIN instruments i USING (instrument_id)
        WHERE ts <= ? AND (first_seen_at IS NULL OR first_seen_at <= ?)
        AND (delisted_at IS NULL OR delisted_at > ?)
        QUALIFY row_number() OVER (PARTITION BY instrument_id ORDER BY ts DESC)=1
        ORDER BY instrument_id
    """, [now, now, now]).df()
    latest['funding_per_hour'] = latest.funding_rate / latest.funding_interval_h.where(latest.funding_interval_h > 0)
    latest['mark_oracle_premium'] = latest.mark_px / latest.oracle_px.where(latest.oracle_px > 0) - 1
    latest['funding_annualised'] = latest.funding_per_hour * 24 * 365
    latest['funding_baseline'] = latest.venue.eq('hl') & ~latest.dex.fillna('main').isin(['', 'main']) & np.isclose(latest.funding_per_hour, 0.00000625, rtol=0, atol=1e-12)
    for label, hours in [('1h', 1), ('24h', 24), ('7d', 168)]:
        prior = conn.execute('''SELECT instrument_id, source, oi_usd, funding_rate / nullif(funding_interval_h, 0) AS funding
            FROM market_snapshots WHERE ts <= ? AND ts > ?
            QUALIFY row_number() OVER (PARTITION BY instrument_id, source ORDER BY ts DESC)=1''',
            [now - pd.Timedelta(hours=hours), now - pd.Timedelta(hours=hours+1)]).df()
        aligned = latest[['instrument_id', 'source']].merge(prior, how='left', on=['instrument_id', 'source'])
        latest[f'oi_change_{label}'] = latest.oi_usd / aligned.oi_usd.where(aligned.oi_usd > 0) - 1
        latest[f'oi_delta_{label}'] = latest.oi_usd - aligned.oi_usd
        latest[f'funding_change_{label}'] = latest.funding_per_hour - aligned.funding
    add('latest_snapshots', latest)
    series = conn.execute('''SELECT s.ts, s.instrument_id, s.mark_px, s.oracle_px, s.oi_usd,
        s.funding_rate, s.premium, s.source FROM market_snapshots s
        JOIN instruments i USING (instrument_id)
        WHERE s.ts >= ? AND s.ts <= ? AND s.oi_usd > 1000000
        AND (i.first_seen_at IS NULL OR i.first_seen_at <= ?)
        AND (i.delisted_at IS NULL OR i.delisted_at > ?)
        QUALIFY row_number() OVER (PARTITION BY instrument_id, time_bucket(INTERVAL '5 minutes', ts)
                                  ORDER BY ts DESC)=1 ORDER BY instrument_id, ts''',
        [now - pd.Timedelta(hours=48), now, now, now]).df()
    add('snapshots_48h', series)
    leverage = []
    for bucket, group in latest[latest.oi_usd.gt(0) & latest.venue.ne('coinalyze')].groupby('bucket'):
        row = dict(bucket=bucket, oi_usd=group.oi_usd.sum(), markets=len(group),
                   source=', '.join(sorted(group.source.dropna().unique())), observed_at=group.ts.min())
        for label in ('24h', '7d'):
            # A complete matched cohort is necessary for a bucket change.
            delta = group[f'oi_delta_{label}']
            row[f'oi_change_{label}'] = delta.sum() / (group.oi_usd.sum() - delta.sum()) if delta.notna().all() and group.oi_usd.sum() != delta.sum() else np.nan
        leverage.append(row)
    add('leverage_map', pd.DataFrame(leverage, columns=['bucket', 'oi_usd', 'markets', 'source', 'observed_at', 'oi_change_24h', 'oi_change_7d']))
    movers = []
    for metric in ('oi', 'funding'):
        for period in ('1h', '24h'):
            column = f'{metric}_change_{period}'
            valid = latest.dropna(subset=[column])
            for direction, selected in [('up', valid[valid[column] > 0].nlargest(10, column)),
                                        ('down', valid[valid[column] < 0].nsmallest(10, column))]:
                movers.extend(dict(instrument_id=r.instrument_id, metric=metric, period=period,
                                   direction=direction, change=getattr(r, column), observed_at=r.ts, source=r.source)
                              for r in selected.itertuples())
    add('movers', pd.DataFrame(movers, columns=['instrument_id', 'metric', 'period', 'direction', 'change', 'observed_at', 'source']))
    opened, close_at, calendar_source = cash_session(now)
    offhours = latest[latest.asset_class.isin(['equity', 'index']) & latest.session_calendar.eq('NYSE')].copy()
    cash = conn.execute('SELECT * FROM cash_reference WHERE date <= ?',
                        [close_at.date() if close_at is not None else now.date() - pd.Timedelta(days=1)]).df()
    cash = cash.sort_values('date').drop_duplicates('underlying', keep='last')
    cash = cash.rename(columns={'source': 'cash_source', 'date': 'cash_date', 'close': 'cash_close'})
    offhours = offhours.merge(cash[['underlying', 'cash_date', 'cash_close', 'cash_source']], how='left', on='underlying')
    offhours['cash_session_open'] = opened
    offhours['calendar_source'] = calendar_source
    offhours['last_session_close'] = close_at
    offhours['move_since_cash_close'] = offhours.mark_px / offhours.cash_close.where(offhours.cash_close > 0) - 1
    offhours['note'] = np.where(offhours.cash_close.isna(), 'no cash reference', 'Perp mark versus latest available cash close')
    add('offhours_board', offhours)
    artifacts['health'] = Artifact('intraday', _health(conn, paths, now, run_id, stages, latest))
    if history:
        _history(conn, now, add, notes)
    return artifacts, notes


def _history(conn, now, add, notes):
    def save(name, frame, source):
        return add(name, frame, 'history', source)
    with da.connection_session(conn, now=now):
        cross = zscores.cross_sectional_table()
        if not cross.empty:
            cross['crowding'] = crowding.label_table(cross)
            cross = cross.join(funding_basis.current_basis(), rsuffix='_basis')
        save('crypto_cross_section', cross, 'Binance funding / selected oi_src / Binance candles; basis: Binance, Bybit, Hyperliquid')
        save('regime', regime.compute_regime(), 'Binance / selected OI sources / Deribit; compute_regime')
        buckets = regime_returns.bucket_table()
        buckets['limitations'] = LIMITATIONS
        save('regime_returns', buckets, 'compute_regime / Binance daily candles')
        save('lab_regime_buckets', buckets, 'v1 Research: regime_returns.bucket_table / Binance daily candles')
        save('liquidations_daily', liquidations.daily_liquidations(), 'Coinalyze: hourly sum with >=20 observations, otherwise daily fallback')
        panel = flush.flush_panel()
        save('flush_events', flush.flush_events(panel, now=now), 'Coinalyze / continuous OI source / Binance candles')
        tops = flush.top_flush_now(panel, now=now)
        top = pd.concat([value.assign(window=key) for key, value in tops.items()], ignore_index=True) if tops else pd.DataFrame()
        save('top_flush_now', top, 'Coinalyze / continuous OI source / Binance candles')
        options = []
        for component, factory in [('term_structure', options_metrics.latest_term_structure),
                                   ('rr25', options_metrics.chain_metrics), ('dvol', da.load_dvol),
                                   ('vol_spread', vol.vol_spread)]:
            frame = factory()
            if frame.empty:
                notes['options_metrics.' + component] = 'No usable inputs at or before as_of.'
            else:
                options.append(_frame(frame, now, 'Deribit / Binance candles' if component == 'vol_spread' else 'Deribit').assign(component=component))
        save('options_metrics', pd.concat(options, ignore_index=True) if options else pd.DataFrame(columns=['component']), 'Deribit / Binance candles')
    hourly = conn.execute(f'''SELECT s.instrument_id, date_trunc('hour', ts) AS hour, ts AS observed_at,
        oi_usd, mark_px, oracle_px, premium, funding_rate, funding_interval_h, source, venue, underlying,
        {BUCKET} AS bucket FROM market_snapshots s LEFT JOIN instruments i USING (instrument_id)
        WHERE ts >= ? AND ts <= ? QUALIFY row_number() OVER
        (PARTITION BY instrument_id, date_trunc('hour', ts) ORDER BY ts DESC)=1''',
        [now - pd.Timedelta(days=90), now]).df()
    # Coinalyze is an overlapping aggregate, not an additional venue.
    oi = hourly[hourly.venue.ne('coinalyze')].groupby(['hour', 'bucket', 'venue', 'source'], dropna=False).oi_usd.sum(min_count=1).reset_index()
    save('oi_history_hourly', oi, 'market_snapshots')
    funding = conn.execute('''SELECT instrument_id, date_trunc('hour', ts) AS hour, ts AS observed_at,
        rate, interval_h, rate / nullif(interval_h, 0) AS funding_per_hour, premium, kind, source
        FROM funding WHERE ts >= ? AND ts <= ? QUALIFY row_number() OVER
        (PARTITION BY instrument_id, date_trunc('hour', ts) ORDER BY ts DESC)=1''',
        [now - pd.Timedelta(days=30), now]).df()
    save('funding_history_hourly', funding, 'funding')
    candles = conn.execute('''SELECT instrument_id, ts, interval, open, high, low, close, volume, source
        FROM candles WHERE ts <= ? AND (interval='1d' OR (interval='1h' AND ts >= ?))''',
        [now, now - pd.Timedelta(days=90)]).df()
    history_funding = conn.execute('''SELECT instrument_id, ts, rate, interval_h, premium, source FROM funding
        WHERE ts >= ? AND ts <= ? QUALIFY row_number() OVER
        (PARTITION BY instrument_id, date_trunc('hour', ts) ORDER BY ts DESC)=1''',
        [now - pd.Timedelta(days=90), now]).df()
    _, last_close, _ = cash_session(now)
    cash = conn.execute('''SELECT i.instrument_id, c.underlying, c.date, c.close, c.source
        FROM cash_reference c JOIN instruments i USING (underlying) WHERE c.date <= ?
        AND (i.first_seen_at IS NULL OR i.first_seen_at <= ?)''',
        [last_close.date() if last_close is not None else now.date() - pd.Timedelta(days=1), now]).df()
    detail = pd.concat([hourly.rename(columns={'hour': 'ts'}).assign(component='snapshot'),
                        candles.assign(component='candle'), history_funding.assign(component='funding'),
                        cash.assign(component='cash')], ignore_index=True)
    save('market_detail_series', detail, 'row source')
