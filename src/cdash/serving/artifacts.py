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
HL_SOURCES = ('hyperliquid', 'hyperliquid:metaAndAssetCtxs', 'v1:hl_snapshots')
SOURCE_FAMILY = ("CASE WHEN source IN ('hyperliquid', 'hyperliquid:metaAndAssetCtxs', 'v1:hl_snapshots') "
                 "THEN 'hyperliquid' ELSE source END")


def source_family(source):
    """Sources that publish the same observation under different names (the HL v2 cutover)."""
    return 'hyperliquid' if source in HL_SOURCES else source


MATCHED_SHARE = 0.8
MOVER_MIN_OI = 1_000_000  # movers and OI leaderboards ignore smaller markets
FLUSH_MIN_USD = 50_000  # flush lists ignore hours with less liquidated (display only)  # leverage map: minimum share of OI with a prior observation
HISTORY = ('wallet_rankings', 'rank_persistence', 'crypto_cross_section', 'regime', 'regime_returns', 'liquidations_daily',
           'flush_events', 'flush_after_effects', 'top_flush_now', 'oi_history_hourly', 'funding_history_hourly',
           'options_metrics', 'lab_regime_buckets', 'market_detail_series')

COLUMNS = {
    'crypto_cross_section': ['symbol', 'funding_rate', 'funding_z90', 'oi_usd', 'oi_z90', 'oi_src', 'crowding', 'binance_hyperliquid_apr_%'],
    'regime': ['ts', 'regime', 'funding_z', 'funding_pct', 'oi_z', 'momentum_z', 'breadth', 'dvol_pct', 'n_components'],
    'regime_returns': ['bucket', 'n_days', 'avg_coins', 'limitations'],
    'lab_regime_buckets': ['bucket', 'n_days', 'avg_coins', 'limitations'],
    'liquidations_daily': ['symbol', 'day', 'long_usd', 'short_usd'],
    'flush_after_effects': ['sample', 'n', 'hit_rate', 'mean_return', 'threshold', 'forward_hours', 'start', 'end'],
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
        records.append((row.run_id, row.started_at, json.loads(row.stages or '{}'), row.job if isinstance(row.job, str) else ''))
    if run_id not in set(runs.run_id):
        records.append((run_id, now, stages, ''))
    for rid, ts, stage_map, job in records:
        if not isinstance(stage_map, dict):
            stage_map = {}
        stage_map = {key: value for key, value in stage_map.items() if isinstance(value, dict)}
        failures = events[events.run_id.eq(rid)]
        for source in set(stage_map) | set(failures.source):
            if source in {'ingest', 'publish'}:
                continue
            key = f'{job}:{source}' if 'backfill' in job else source
            state = states.setdefault(key, dict(last_good_at=None, failing_streak=0))
            entry = stage_map.get(source, {})
            problems = failures[failures.source.eq(source) | failures.source.str.startswith(source + ':')]
            reported = entry.get('status')
            reported = reported if isinstance(reported, str) else 'unknown'
            failed = reported in {'failed', 'degraded', 'busy'} or problems.severity.eq('error').any()
            status = 'failed' if failed else 'warning' if len(problems) else reported
            if failed:
                state['failing_streak'] += 1
            elif entry.get('status') == 'ok':
                state['last_good_at'] = ts.isoformat()
                state['failing_streak'] = 0
            state.update(status=status, rows=entry.get('rows'), as_of=ts.isoformat(), source=key, job=job)
    # Events without a run record still remain visible.
    backfill_runs = set(runs.loc[runs.job.fillna('').str.contains('backfill'), 'run_id'])
    for source, group in events.loc[~events.run_id.isin(backfill_runs)].groupby('source'):
        if source not in states:
            states[source] = dict(source=source, status='failed', last_good_at=None,
                                  failing_streak=int(group.run_id.nunique()), as_of=group.ts.max().isoformat())
    coverage = latest.groupby('source').size().to_dict()
    for source, state in states.items():
        state['coverage'] = coverage.get(source, 0)
    disk = shutil.disk_usage(paths.root)
    return dict(run_id=run_id, as_of=now.isoformat(), source='runs / quality_events / market_snapshots / filesystem',
                per_source_status=states,
                jobs=json.loads(runs.loc[runs.job.fillna('').str.startswith('backfill-')]
                    .drop_duplicates('job', keep='last')[['job', 'started_at', 'finished_at', 'status']]
                    .to_json(orient='records', date_format='iso')),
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
    from cdash.wallets.aggregate import build as wallet_artifacts
    for name, frame in wallet_artifacts(conn, now).items():
        add(name, frame, source='hyperliquid:wallet observations')
    from cdash.serving.wallets import build as profile_artifacts
    rankings, persistence, profiles = profile_artifacts(conn, paths, now)
    add('wallet_profiles', profiles, source='Hyperliquid / stored wallet observations')
    if history or run_id.startswith('wallets-score:'):
        add('wallet_rankings', rankings, 'history', 'Hyperliquid / wallet_scores')
        add('rank_persistence', persistence, 'history', 'wallet_rank_persistence')
    latest = conn.execute(f"""
        SELECT s.*, i.* EXCLUDE (instrument_id), {BUCKET} AS bucket
        FROM market_snapshots s LEFT JOIN instruments i USING (instrument_id)
        WHERE ts <= ? AND (first_seen_at IS NULL OR first_seen_at <= ?)
        QUALIFY row_number() OVER (PARTITION BY instrument_id ORDER BY ts DESC)=1
        ORDER BY instrument_id
    """, [now, now]).df()
    # Tick sources have a 15-minute grace; hourly sources have a two-hour grace.
    tolerance = pd.to_timedelta(np.where(latest.source.eq('hyperliquid:metaAndAssetCtxs'), 15, 120), unit='m')
    retired = latest.delisted_at.notna() & latest.delisted_at.le(now)
    stale = retired | ((now - latest.ts) > tolerance)
    excluded = latest.loc[stale]
    stale_note = (f'Stale or retired: {len(excluded)} instruments excluded; oldest observation: '
                  f'{excluded.ts.min() if len(excluded) else "none"}. Source: market_snapshots; as of {now}.')
    for name in ('latest_snapshots', 'leverage_map', 'movers', 'offhours_board'):
        notes[name + '.freshness'] = stale_note
    latest['stale'] = stale
    latest['stale_since'] = (latest.ts + tolerance).where(stale)
    latest['listing_hidden'] = retired | ((now - latest.ts) > pd.Timedelta(days=7))
    notes['latest_snapshots.freshness'] = (
        f'{int(latest.listing_hidden.sum())} delisted or inactive over 7 days omitted from listings; '
        f'{int((stale & ~latest.listing_hidden).sum())} stale observations retained. As of {now}.')
    latest['funding_observed_at'] = latest.ts
    latest['funding_source'] = latest.source
    funding = conn.execute("""SELECT instrument_id, rate, interval_h, ts AS funding_ts,
        source AS rate_source FROM funding WHERE ts <= ?
        QUALIFY row_number() OVER (PARTITION BY instrument_id ORDER BY ts DESC)=1""", [now]).df()
    latest = latest.merge(funding, on='instrument_id', how='left', validate='one_to_one')
    reference = latest.venue.isin(['binance', 'bybit'])
    for target, origin in [('funding_rate', 'rate'), ('funding_interval_h', 'interval_h'),
                           ('funding_observed_at', 'funding_ts'), ('funding_source', 'rate_source')]:
        latest.loc[reference, target] = latest.loc[reference, origin]
    latest.loc[latest.instrument_id.str.startswith('coinalyze:'), 'funding_rate'] = np.nan
    latest = latest.drop(columns=['rate', 'interval_h', 'funding_ts', 'rate_source'])
    latest['funding_stale'] = latest.funding_observed_at.isna() | (
        (now - latest.funding_observed_at) > pd.to_timedelta(
            np.maximum(latest.funding_interval_h.fillna(0) * 60, 120), unit='m'))
    latest['funding_per_hour'] = latest.funding_rate / latest.funding_interval_h.where(latest.funding_interval_h > 0)
    latest['mark_oracle_premium'] = latest.mark_px / latest.oracle_px.where(latest.oracle_px > 0) - 1
    latest['funding_annualised'] = latest.funding_per_hour * 24 * 365
    if 'prev_day_px' in latest:
        latest['price_change_24h'] = latest.mark_px / latest.prev_day_px.where(latest.prev_day_px > 0) - 1
    latest['funding_baseline'] = latest.venue.eq('hl') & ~latest.dex.fillna('main').isin(['', 'main']) & np.isclose(latest.funding_per_hour, 0.00000625, rtol=0, atol=1e-12)
    for label, hours in [('1h', 1), ('24h', 24), ('7d', 168)]:
        # Changes compare like with like (same source family). The Hyperliquid feed's source
        # name changed at the v2 cutover; those names are one family, so changes span it.
        prior = conn.execute(f'''SELECT instrument_id, {SOURCE_FAMILY} AS family, oi_usd,
                funding_rate / nullif(funding_interval_h, 0) AS funding
            FROM market_snapshots WHERE ts <= ? AND ts > ? AND oi_usd IS NOT NULL
            QUALIFY row_number() OVER (PARTITION BY instrument_id, {SOURCE_FAMILY} ORDER BY ts DESC)=1''',
            [now - pd.Timedelta(hours=hours), now - pd.Timedelta(hours=hours+1)]).df()
        families = latest[['instrument_id']].assign(family=latest.source.map(source_family))
        aligned = families.merge(prior, how='left', on=['instrument_id', 'family'])
        latest[f'oi_change_{label}'] = latest.oi_usd / aligned.oi_usd.where(aligned.oi_usd > 0) - 1
        latest[f'oi_delta_{label}'] = latest.oi_usd - aligned.oi_usd
        latest[f'funding_change_{label}'] = latest.funding_per_hour - aligned.funding
        prior_rates = conn.execute('''SELECT instrument_id, source AS funding_source,
            rate / nullif(interval_h, 0) AS prior_rate FROM funding WHERE ts <= ? AND ts > ?
            QUALIFY row_number() OVER (PARTITION BY instrument_id, source ORDER BY ts DESC)=1''',
            [now - pd.Timedelta(hours=hours), now - pd.Timedelta(hours=hours+1)]).df()
        aligned_rates = latest[['instrument_id', 'funding_source']].merge(
            prior_rates, how='left', on=['instrument_id', 'funding_source'])
        latest.loc[reference, f'funding_change_{label}'] = (
            latest.funding_per_hour - aligned_rates.prior_rate).loc[reference]
    add('latest_snapshots', latest)
    latest = latest.loc[~latest.stale].reset_index(drop=True)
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
        row = dict(bucket=bucket, markets=len(group),
                   source=', '.join(sorted(group.source.dropna().unique())), observed_at=group.ts.min())
        for prefix, venues in [('hl', ['hl']), ('reference', ['binance', 'bybit'])]:
            cohort = group[group.venue.isin(venues)]
            level = cohort.oi_usd.sum(min_count=1)
            row[f'{prefix}_oi_usd'] = level
            for label in ('1h', '24h', '7d'):
                # Markets present at both times; a newly listed or missed market no longer blanks
                # the whole asset class. Published only when the matched set is >= 80% of OI.
                matched = cohort[cohort[f'oi_delta_{label}'].notna()]
                now_oi, delta = matched.oi_usd.sum(), matched[f'oi_delta_{label}'].sum()
                covered = now_oi / level if level else np.nan
                row[f'{prefix}_oi_change_{label}'] = (
                    delta / (now_oi - delta) if len(matched) and covered >= MATCHED_SHARE
                    and now_oi != delta else np.nan)
        leverage.append(row)
    add('leverage_map', pd.DataFrame(leverage, columns=[
        'bucket', 'hl_oi_usd', 'reference_oi_usd', 'markets', 'source', 'observed_at',
        *[f'{venue}_oi_change_{period}' for venue in ('hl', 'reference') for period in ('1h', '24h', '7d')]]))
    movers = []
    for metric in ('oi', 'funding'):
        for period in ('1h', '24h'):
            column = f'{metric}_change_{period}'
            # Native venues only (the Coinalyze aggregate double-counts them), and markets big
            # enough to matter.
            valid = latest.dropna(subset=[column])
            valid = valid.loc[~valid.instrument_id.str.startswith('coinalyze:') & valid.oi_usd.ge(MOVER_MIN_OI)]
            if metric == 'funding':
                valid = valid.loc[~valid.funding_stale]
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
    end = now.floor('h')
    rolling = conn.execute('''SELECT coalesce(i.base, i.legacy_symbol, l.instrument_id) AS symbol,
        l.source, sum(l.long_usd) AS long_usd, sum(l.short_usd) AS short_usd,
        count(DISTINCT l.ts) AS observed_hours, count(l.long_usd) AS long_hours,
        count(l.short_usd) AS short_hours, max(l.ts) AS observed_at
        FROM liquidations l LEFT JOIN instruments i USING (instrument_id)
        WHERE l.interval='1h' AND l.ts >= ? AND l.ts < ?
        GROUP BY symbol, l.source ORDER BY symbol, l.source''',
        [end - pd.Timedelta(hours=24), end]).df()
    rolling['total_usd'] = rolling.long_usd + rolling.short_usd
    rolling['window_start'] = end - pd.Timedelta(hours=24)
    rolling['window_end'] = end
    rolling['coverage'] = np.where((rolling.observed_hours == 24) &
                                   (rolling.long_hours == 24) & (rolling.short_hours == 24),
                                   'complete', 'partial: observed sums only')
    add('liquidations_24h', rolling, source='Coinalyze hourly liquidations')
    hourly_liq = conn.execute("""SELECT ts, source, sum(long_usd) AS long_usd,
        sum(short_usd) AS short_usd, count(DISTINCT instrument_id) AS observed_markets
        FROM liquidations WHERE interval='1h' AND ts >= ? AND ts < ?
        GROUP BY ts, source ORDER BY ts, source""", [end-pd.Timedelta(hours=24), end]).df()
    add('liquidations_hourly', hourly_liq, source='Coinalyze hourly liquidations')
    from cdash.setups.state import build_state
    artifacts['setups_state'] = Artifact('intraday', build_state(paths, now))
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
        events = flush.flush_events(panel, now=now)
        save('flush_events', events[events.usd.ge(FLUSH_MIN_USD)] if 'usd' in events else events,
             'Coinalyze / continuous OI source / Binance candles')
        effects = flush.falsifier(panel)
        rows = [dict(sample=sample, **effects[sample],
                     **{key: effects.get(key) for key in ('threshold', 'forward_hours', 'start', 'end')})
                for sample in ('base', 'long', 'short') if effects[sample] is not None]
        save('flush_after_effects', pd.DataFrame(rows), 'Coinalyze / fixed OI source / Binance hourly closes; v1 flush.falsifier')
        tops = flush.top_flush_now(panel, now=now)
        top = pd.concat([value.assign(window=key) for key, value in tops.items()], ignore_index=True) if tops else pd.DataFrame()
        if 'usd' in top:
            top = top[top.usd.ge(FLUSH_MIN_USD)]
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
