"""Presentation of published artifacts only; no analytics or market-store imports."""

import sqlite3
from urllib.parse import quote

import pandas as pd

from . import setups
from .formatting import cell, number, percent
from .plots import time_series

LIMITATIONS = (
    'Descriptive only, not signals or a sizing rule. Universe membership before recorded '
    'snapshots is unknown; legacy backfills lack availability timestamps. Early history '
    'has survivorship bias. Overlapping return windows and market-wide events are not '
    'independent observations. Buckets use expanding prior-history quintiles after a '
    '365-day warmup. Complete candles are required at both return endpoints.'
)
LIQUIDATIONS_NOTE = (
    'Daily totals are UTC calendar days, possibly partial: hourly sums with at least 20 observations '
    'take precedence, otherwise the named daily-row fallback. Never add the two.'
)
ROLLING_NOTE = ('Hourly rows only, last 24 complete UTC hours. Long, short and total are USD observed sums; '
                'coverage identifies missing hours. No daily fallback or zero fill. Coins with no rows are unavailable.')
FLUSH_NOTE = (
    'Descriptive context. Long flush means forced selling; short flush means forced buying. '
    'Hourly liquidations / positive OI from one fixed source; z ≥ 3 against the prior '
    '30 calendar days, excluding the event, with at least 72 baseline observations. '
    'Missing OI is not replaced from another venue. Events can cluster and are not independent.'
)


def frame(snapshot, name):
    value = snapshot.table(name)
    return value if value is not None else pd.DataFrame()


def select(data, column, value):
    return data.loc[data[column] == value].copy() if column in data else data.iloc[:0].copy()


def display(value, percent_value=False):
    return percent(value) if percent_value else number(value)


def provenance(data):
    parts = []
    for name in ('source', 'ts', 'observed_at', 'hour', 'day', 'date', 'cash_date', 'as_of'):
        if name in data and data[name].notna().any():
            values = data[name].dropna().astype(str)
            value = ', '.join(sorted(values.unique())) if name == 'source' else f'{values.min()} to {values.max()}'
            parts.append(f'{name.replace("_", " ")}: {value}')
    return ' · '.join(parts) or 'Source and observation time: Not available'


def panel(snapshot, artifact, title, columns=None, *, data=None, note='', chart=None, limit=None):
    data = frame(snapshot, artifact) if data is None else data
    columns = columns or [(c, c.replace('_', ' ')) for c in data.columns]
    # Keep row provenance even when a panel combines observations from different times.
    columns = list(columns)
    keys = {c for c, _ in columns}
    for c in ('observed_at', 'ts', 'hour', 'day', 'date', 'source', 'as_of'):
        if c in data and c not in keys:
            columns.append((c, c.replace('_', ' ')))
    rows = []
    limit = min(limit or 200, 200)
    shown = data.head(limit)
    for record in shown.to_dict('records'):
        cells = []
        for key, _ in columns:
            value = record.get(key)
            cells.append({'text': cell(value, ('funding_per_hour' if record.get('metric') == 'funding' else 'oi_change_24h') if key == 'change' else key, snapshot.as_of),
                          'value': value, 'key': ('funding_per_hour' if record.get('metric') == 'funding' else 'oi_change_24h') if key == 'change' else key,
                          'stale': bool(record.get('stale', False)),
                          'stale_chip': ('stale since ' + pd.Timestamp(record['stale_since']).strftime('%H:%M UTC')) if key == 'instrument_id' and pd.notna(record.get('stale_since')) else None,
                          'asset_class': record.get('asset_class', ''),
                          'numeric': isinstance(value, int | float),
                          'sort': '' if value is None or pd.isna(value) else str(value),
                          'href': '/m/' + quote(str(value), safe='/:') if key == 'instrument_id' and value is not None else None,
                          'baseline': key == 'funding_status' and value == 'pinned at baseline'})
        rows.append(cells)
    notes = snapshot.manifest.get('notes', {})
    missing = notes.get(artifact, 'No published observations for this selection.')
    component_notes = [str(v) for k, v in notes.items() if k.startswith(artifact + '.')]
    return {'title': title, 'columns': [label for _, label in columns], 'rows': rows,
            'note': note, 'empty': str(missing), 'provenance': provenance(data),
            'component_notes': component_notes, 'chart': chart, 'shown': len(shown), 'total': len(data)}


def placeholder(title, note):
    return {'title': title, 'note': note, 'rows': [], 'empty': '', 'columns': []}


def chart_panel(snapshot, artifact, title, values, *, data=None, time='ts', group=None, unit='USD', note=''):
    data = frame(snapshot, artifact) if data is None else data
    series = {}
    if time in data:
        group_columns = [c for c in (group, 'source') if c and c in data]
        group_columns = list(dict.fromkeys(group_columns))
        groups = data.groupby(group_columns, dropna=False) if group_columns else [('', data)]
        for name, subset in groups:
            for column, label in values:
                if column in subset:
                    points = subset.sort_values(time).tail(200)
                    multiplier = 10000 if column == 'funding_per_hour' else 1
                    series[f'{" / ".join(map(str, name)) if isinstance(name, tuple) else name} {label}'.strip()] = [
                        (str(t), None if pd.isna(v) else float(v) * multiplier)
                        for t, v in zip(points[time], points[column], strict=True)]
    cutoff = provenance(data[['as_of']]) if 'as_of' in data else 'Not available'
    figure = time_series(series, title=title, unit=unit, source=provenance(data),
                         as_of=cutoff) if series else None
    # Charts carry their own timestamp axis; the table retains exact values and provenance.
    columns = [(c, c.replace('_', ' ')) for c in (group, time) if c]
    columns.extend(values)
    result = panel(snapshot, artifact, title, columns, data=data, note=note + ' Chart shows at most 200 recent observations per series.', chart=figure, limit=200)
    result['collapsed'] = True
    return result


def compact_liquidations(data):
    if not {'day', 'long_usd', 'short_usd', 'source', 'as_of'} <= set(data):
        return data.iloc[:0]
    return data.groupby(['day', 'source'], as_index=False).agg(
        long_usd=('long_usd', lambda x: x.sum(min_count=1)),
        short_usd=('short_usd', lambda x: x.sum(min_count=1)), as_of=('as_of', 'min')).tail(200)


NO_BRIEF = 'No daily brief has been generated yet.'


def brief_rows(paths):
    """Daily brief attempts, newest first. Older app.db files may lack the status columns."""
    with sqlite3.connect(paths.app_db.as_uri() + '?mode=ro', uri=True) as conn:
        try:
            return conn.execute("SELECT as_of, body, status, reason, created_at FROM briefs WHERE kind='daily'").fetchall()
        except sqlite3.OperationalError:
            return [(a, b, None, None, a) for a, b in conn.execute("SELECT as_of, body FROM briefs WHERE kind='daily'")]


def daily_brief(paths, now):
    """Latest daily brief with its as-of, or the failure. Never writes; bound by the snapshot cutoff."""
    if not paths.app_db.exists():
        return placeholder('Daily brief', NO_BRIEF)
    try:
        rows = []
        for as_of, body, status, reason, created in brief_rows(paths):
            if not as_of:
                continue
            ts = pd.Timestamp(as_of)
            if ts.tzinfo and now is not None and ts <= now:
                rows.append((pd.Timestamp(created or as_of), ts, body, status or 'ok', reason))
    except (sqlite3.Error, ValueError):
        return placeholder('Daily brief', 'Daily brief unavailable: app.db could not be read.')
    if not rows:
        return placeholder('Daily brief', NO_BRIEF)
    rows.sort(key=lambda row: row[0])
    created, ts, body, status, reason = rows[-1]
    lines = []
    if status == 'failed':
        lines.append(f'The latest daily brief failed ({created:%Y-%m-%d %H:%M UTC}): {reason or "no reason recorded"}.')
        good = [row for row in rows if row[3] != 'failed']
        if not good:
            return {**placeholder('Daily brief', lines[0]), 'pre': True}
        created, ts, body, status, reason = good[-1]
        lines.append('Last successful brief follows.')
    lines.append(f'{body}\nSource: app.db daily brief · As of {ts}')
    return {**placeholder('Daily brief', '\n'.join(lines)), 'pre': True}


MARKET_COLUMNS = [('instrument_id', 'Market'), ('mark_px', 'Price (USD)'),
                  ('oi_usd', 'OI (USD)'), ('oi_change_1h', 'OI change 1h'),
                  ('oi_change_24h', 'OI change 24h'), ('oi_change_7d', 'OI change 7d'),
                  ('funding_per_hour', 'Funding / hour'), ('funding_annualised', 'Funding annualised'),
                  ('funding_status', 'Funding baseline'),
                  ('funding_observed_at', 'Funding observed'), ('funding_source', 'Funding source'),
                  ('premium', 'Venue premium'), ('mark_oracle_premium', 'Mark / oracle premium')]


def context_panels():
    return [placeholder('Spot vs perp leadership — context',
                        'Binance spot / perp basis: not collected. Mark / oracle premium is '
                        'shown separately; the oracle is not an observed spot trade.'),
            placeholder('Whale liquidation clusters', 'See the market page: clusters come from followed and top wallets.')]


def build_page(snapshot, route, paths, *, now, instrument=None):
    """now is the captured generation cutoff, never an implicit wall-clock selection."""
    from .wallets import home, positioning
    latest = frame(snapshot, 'latest_snapshots')
    if 'funding_baseline' in latest:
        latest['funding_status'] = latest.funding_baseline.map(
            lambda v: 'pinned at baseline' if pd.notna(v) and v else 'not pinned / unavailable')
    if route in {'/crypto', '/tradfi'} and 'listing_hidden' in latest:
        latest = latest.loc[~latest.listing_hidden].copy()
    if route in {'/', '/leverage'} and 'stale' in latest:
        latest = latest.loc[~latest.stale].copy()
    sections = []
    add = sections.append
    if route == '/':
        add(daily_brief(paths, now))
        add(setups.live_panel(snapshot))
        leverage = panel(snapshot, 'leverage_map', 'Leverage map')
        leverage['tiles'] = frame(snapshot, 'leverage_map').to_dict('records')
        leverage['columns'] = []
        add(leverage)
        heat = latest.loc[~latest.instrument_id.str.startswith('coinalyze:')].copy() if 'instrument_id' in latest else latest
        if 'funding_stale' in heat:
            heat = heat.loc[~heat.funding_stale]
        heat = heat.nlargest(30, 'oi_usd') if 'oi_usd' in heat else heat
        heat_panel = panel(snapshot, 'latest_snapshots', 'Funding heat by market',
                          [('instrument_id', 'Market'), ('oi_usd', 'OI'),
                           ('funding_per_hour', 'Funding / hour'), ('funding_annualised', 'Annualised'), ('funding_observed_at', 'Funding observed'),
                           ('funding_source', 'Funding source')], data=heat)
        heat_panel['market_links'] = True
        add(heat_panel)
        sections.extend(home(snapshot))
        rolling = frame(snapshot, 'liquidations_24h')
        top = rolling.nlargest(10, 'total_usd') if 'total_usd' in rolling else rolling
        cascade = panel(snapshot, 'liquidations_24h', 'Cascade monitor — rolling 24h liquidations', data=top, note=ROLLING_NOTE)
        hourly = frame(snapshot, 'liquidations_hourly')
        cascade['chart'] = chart_panel(snapshot, 'liquidations_hourly', 'Last 24h liquidations — observed hourly sums',
                                      [('long_usd', 'Long'), ('short_usd', 'Short')], data=hourly)['chart']
        add(cascade)
        movers = frame(snapshot, 'movers')
        if {'metric', 'period', 'direction'} <= set(movers):
            movers = movers.groupby(['metric', 'period', 'direction'], sort=False).head(5)
        add(panel(snapshot, 'movers', 'Biggest OI and funding movers — 1h / 24h', data=movers,
                  note='Top five per metric, period and direction. Funding changes in bp per hour.'))
        closed = select(frame(snapshot, 'offhours_board'), 'cash_session_open', False)
        if not closed.empty:
            closed = closed.loc[closed.move_since_cash_close.abs().nlargest(10).index]
            add(panel(snapshot, 'offhours_board', 'Off-hours move board',
                      [('instrument_id', 'Market'), ('move_since_cash_close', 'Move'), ('cash_date', 'Cash date')], data=closed))
        add(panel(snapshot, 'regime', 'Regime context — descriptive only', data=frame(snapshot, 'regime').tail(1), note=LIMITATIONS))
    elif route == '/crypto':
        crypto = select(latest, 'asset_class', 'crypto')
        if {'instrument_id', 'base', 'oi_usd'} <= set(crypto):
            aggregate = crypto.loc[crypto.instrument_id.str.startswith('coinalyze:')]
            aggregate = aggregate[['base', 'oi_usd', 'ts', 'source']].rename(columns={
                'oi_usd': 'aggregate_oi_usd', 'ts': 'aggregate_observed_at', 'source': 'aggregate_source'})
            crypto = crypto.loc[~crypto.instrument_id.str.startswith('coinalyze:')].merge(
                aggregate, on='base', how='left', validate='many_to_one')
        cross = frame(snapshot, 'crypto_cross_section')
        if 'symbol' in cross and 'base' in crypto:
            fields = [c for c in ['symbol', 'funding_z90', 'crowding', 'binance_hyperliquid_apr_%',
                                  'binance_bybit_apr_%', 'source', 'as_of', 'ts', 'stale'] if c in cross]
            cross = cross[fields].rename(columns={c: 'context_' + c for c in ['source', 'as_of', 'ts', 'stale']})
            crypto = crypto.merge(cross, left_on='base', right_on='symbol', how='left', validate='many_to_one')
        crypto_columns = MARKET_COLUMNS + [
            ('aggregate_oi_usd', 'Aggregate OI (Coinalyze)'), ('aggregate_observed_at', 'Aggregate observed'),
            ('aggregate_source', 'Aggregate source'),
            ('funding_z90', 'Funding z90'), ('crowding', 'Crowding — context'),
            ('binance_hyperliquid_apr_%', 'Binance minus HL (annual percentage points)'),
            ('binance_bybit_apr_%', 'Binance minus Bybit (annual percentage points)'),
            ('context_source', 'Context source'), ('context_ts', 'Basis observation'),
            ('context_as_of', 'Context cutoff'), ('context_stale', 'Basis stale')]
        majors = crypto.loc[crypto.base.isin(['BTC', 'ETH', 'SOL', 'HYPE'])] if 'base' in crypto else crypto.iloc[:0]
        add(panel(snapshot, 'latest_snapshots', 'Crypto majors', crypto_columns, data=majors))
        add(panel(snapshot, 'latest_snapshots', 'Crypto universe', crypto_columns, data=crypto, note=LIQUIDATIONS_NOTE))
        add(panel(snapshot, 'crypto_cross_section', 'Funding z90, cross-venue basis and crowding context', [
            ('symbol', 'Coin'), ('funding_z90', 'Funding z90'), ('oi_src', 'OI source'),
            ('binance_hyperliquid_apr_%', 'Binance minus HL (annual percentage points)'),
            ('binance_bybit_apr_%', 'Binance minus Bybit (annual percentage points)'),
            ('crowding', 'Crowding — context'), ('stale', 'Basis stale')], note=LIMITATIONS))
        add(panel(snapshot, 'liquidations_24h', 'Rolling 24h liquidations per coin', note=ROLLING_NOTE))
        add(panel(snapshot, 'liquidations_daily', 'Liquidations — daily history', note=LIQUIDATIONS_NOTE, limit=200))
        sections.extend(context_panels()[:1])
    elif route == '/tradfi':
        board = frame(snapshot, 'offhours_board')
        for bucket, label in [('index', 'Index'), ('equity', 'Single-stock and ETF'),
                              ('pre_ipo', 'Pre-IPO'), ('commodity', 'Commodity'), ('fx', 'FX'),
                              ('unclassified', 'Unclassified')]:
            data = select(latest, 'bucket', bucket)
            if 'funding_baseline' in data:
                data['funding_status'] = data.funding_baseline.map(
                    lambda v: 'pinned at baseline' if pd.notna(v) and v else 'not pinned / unavailable')
            if 'instrument_id' in data and 'instrument_id' in board:
                fields = [c for c in ['instrument_id', 'cash_session_open', 'cash_close', 'cash_date',
                                     'cash_source', 'calendar_source', 'move_since_cash_close', 'note'] if c in board]
                data = data.merge(board[fields], on='instrument_id', how='left', validate='one_to_one')
            data['cash_status'] = 'no cash reference'
            data['cash_premium'] = float('nan')
            if {'cash_close', 'cash_session_open', 'mark_px'} <= set(data):
                valid = data.cash_close.notna() & data.cash_close.gt(0)
                opened = data.cash_session_open.eq(True)
                data.loc[valid, 'cash_status'] = 'completed daily close only; not live cash'
                data.loc[valid & opened, 'cash_premium'] = data.mark_px / data.cash_close - 1
                data.loc[opened, 'move_since_cash_close'] = float('nan')
            add(panel(snapshot, 'latest_snapshots', label + ' perps', MARKET_COLUMNS + [
                ('cash_premium', 'Premium to completed cash close (open session)'),
                ('move_since_cash_close', 'Off-hours move vs cash close'), ('cash_status', 'Cash reference status'),
                ('cash_date', 'Cash date'), ('cash_source', 'Cash source'), ('calendar_source', 'Calendar source')],
                data=data, note='Cash references are completed daily closes, not intraday quotes. Funding baseline is 0.000625% per hour for pinned HIP-3 markets (serving contract).'))
        sections.extend(positioning(snapshot))
    elif route == '/m/':
        market = select(latest, 'instrument_id', instrument)
        detail = select(frame(snapshot, 'market_detail_series'), 'instrument_id', instrument)
        funding = select(frame(snapshot, 'funding_history_hourly'), 'instrument_id', instrument)
        if market.empty and detail.empty and funding.empty:
            return [placeholder('Unknown market', 'This instrument is not in the captured serving generation.')], 404
        add(panel(snapshot, 'latest_snapshots', instrument, MARKET_COLUMNS, data=market))
        observations = select(detail, 'component', 'snapshot')
        if {'mark_px', 'oracle_px'} <= set(observations):
            observations['mark_oracle_premium'] = (
                observations.mark_px / observations.oracle_px.where(observations.oracle_px > 0) - 1
            )
        candles = select(detail, 'component', 'candle')
        cash = select(detail, 'component', 'cash')
        price_panel = chart_panel(snapshot, 'market_detail_series', 'Price history', [('mark_px', 'Perp mark')], data=observations, group='source')
        cash_panel = chart_panel(snapshot, 'market_detail_series', 'Cash close', [('close', 'Completed cash close')], data=cash, time='date', group='source')
        if price_panel['chart'] and cash_panel['chart']:
            price_panel['chart']['data'].extend(cash_panel['chart']['data'])
            price_panel['note'] = 'Cash overlay: completed daily closes only. ' + provenance(cash)
        add(price_panel)
        add(chart_panel(snapshot, 'market_detail_series', 'Candle close history', [('close', 'Close')], data=candles, group='interval'))
        add(chart_panel(snapshot, 'market_detail_series', 'Cash overlay — completed daily closes', [('close', 'Cash close')], data=cash, time='date', group='source', note='No intraday cash quotes. Unmapped markets have no cash reference.'))
        add(chart_panel(snapshot, 'market_detail_series', 'OI history', [('oi_usd', 'OI')], data=observations, group='source'))
        add(chart_panel(snapshot, 'funding_history_hourly', 'Funding history', [('funding_per_hour', 'Funding / hour')], data=funding, time='hour', group='source', unit='bp per hour'))
        add(chart_panel(snapshot, 'market_detail_series', 'Premium history',
                        [('premium', 'Venue premium'), ('mark_oracle_premium', 'Mark / oracle premium')],
                        data=observations, group='source', unit='Fraction',
                        note='Mark / oracle is descriptive context; the oracle is not an observed spot trade.'))
        daily = frame(snapshot, 'liquidations_daily')
        symbols = market.base.dropna().unique() if 'base' in market else []
        daily = daily.loc[daily.symbol.isin(symbols)] if 'symbol' in daily else daily.iloc[:0]
        add(panel(snapshot, 'liquidations_daily', 'Liquidations (aggregate across exchanges)', data=daily, note=LIQUIDATIONS_NOTE, limit=200))
        sections.extend(context_panels()[:1])
        sections.extend(positioning(snapshot, instrument if route == '/m/' else None))
        add(setups.market_history(snapshot, instrument))
    elif route == '/leverage':
        add(panel(snapshot, 'leverage_map', 'OI by asset class', [
            ('bucket', 'Asset class'), ('hl_oi_usd', 'Hyperliquid OI'),
            ('reference_oi_usd', 'Binance + Bybit OI'),
            ('hl_oi_change_24h', 'HL 24h'), ('hl_oi_change_7d', 'HL 7d'),
            ('reference_oi_change_24h', 'Reference 24h'), ('reference_oi_change_7d', 'Reference 7d')]))
        history = frame(snapshot, 'oi_history_hourly')
        for group, title in [('bucket', 'Asset class'), ('venue', 'Venue')]:
            data = history
            if {'hour', group, 'oi_usd', 'source', 'as_of'} <= set(history):
                data = history.groupby(['hour', group], as_index=False).agg(
                    oi_usd=('oi_usd', lambda x: x.sum(min_count=1)),
                    source=('source', lambda x: ', '.join(sorted(set(x.dropna())))), as_of=('as_of', 'min'))
            add(chart_panel(snapshot, 'oi_history_hourly', f'OI over time — {title}', [('oi_usd', 'OI')],
                            data=data, time='hour', group=group, note='Native venues only; overlapping Coinalyze aggregate excluded. Coverage may vary over time.'))
        divergence = latest.copy()
        if {'prev_day_px', 'mark_px', 'oi_change_24h'} <= set(divergence):
            divergence['price_change_24h'] = divergence.mark_px / divergence.prev_day_px.where(divergence.prev_day_px > 0) - 1
            divergence = divergence.loc[divergence.oi_change_24h.gt(0) & divergence.price_change_24h.abs().le(.01)]
        else:
            divergence = divergence.iloc[:0]
        add(panel(snapshot, 'latest_snapshots', 'OI up / price flat — descriptive divergence', MARKET_COLUMNS + [('price_change_24h', 'Price change 24h')], data=divergence,
                  note='Flat means within ±1% versus the venue previous-day price; this is a display filter, not a passed setup.'))
        for ascending, label in [(False, 'Build'), (True, 'Unwind')]:
            data = latest
            if 'oi_delta_24h' in data:
                data = data.loc[data.oi_delta_24h.lt(0) if ascending else data.oi_delta_24h.gt(0)].sort_values('oi_delta_24h', ascending=ascending).head(10)
            else:
                data = data.iloc[:0]
            add(panel(snapshot, 'latest_snapshots', label + ' leaderboard — OI 24h', MARKET_COLUMNS + [('oi_delta_24h', 'OI change (USD)')], data=data))
        sections.extend(context_panels()[:1])
        sections.extend(positioning(snapshot, instrument if route == '/m/' else None))
    elif route == '/liquidations':
        add(chart_panel(snapshot, 'liquidations_daily', 'Daily liquidations', [('long_usd', 'Long liquidations'), ('short_usd', 'Short liquidations')], time='day', data=compact_liquidations(frame(snapshot, 'liquidations_daily')), note=LIQUIDATIONS_NOTE + ' Chart sums observed coins by day; coverage varies.'))
        add(panel(snapshot, 'flush_events', 'Flush events — last 48h', note=FLUSH_NOTE))
        add(panel(snapshot, 'top_flush_now', 'Current flush observations', note=FLUSH_NOTE))
        add(panel(snapshot, 'flush_after_effects', 'Flush after-effects — 24h forward falsifier', note='Exact t+24h Binance price joins; missing endpoints stay missing. Base sample requires both signal baselines. Hit rate is the share of positive returns for every sample, including shorts. Preliminary, descriptive only; clustered events do not establish an edge.'))
    elif route == '/regime':
        add(chart_panel(snapshot, 'regime', 'Regime score and components — descriptive only',
                        [(c, c.replace('_', ' ')) for c in ['regime', 'funding_z', 'funding_pct', 'oi_z', 'momentum_z', 'breadth', 'dvol_pct']], unit='Score', note=LIMITATIONS))
        add(panel(snapshot, 'regime_returns', 'Forward returns by regime bucket', note=LIMITATIONS))
        options = frame(snapshot, 'options_metrics')
        for component, label in [('dvol', 'DVOL'), ('term_structure', 'Term structure'), ('rr25', 'RR25'), ('vol_spread', 'Vol spread')]:
            data = select(options, 'component', component).dropna(axis=1, how='all')
            if {'ts', 'currency'} <= set(data):
                data = data.loc[data.ts.eq(data.groupby('currency').ts.transform('max'))]
            add(panel(snapshot, 'options_metrics', label, data=data, note='Options context, not a signal. IV and realized volatility are percentages; spread percentile uses prior trailing-year observations.'))
    elif route == '/setups':
        sections.extend(setups.setups_sections(snapshot))
    elif route == '/lab':
        add(panel(snapshot, 'lab_regime_buckets', 'Forward returns by regime bucket', note=LIMITATIONS))
    return sections, 200
