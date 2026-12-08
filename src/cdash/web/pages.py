"""Presentation of published artifacts only; no analytics or market-store imports."""

import sqlite3
from urllib.parse import quote

import pandas as pd
from markupsafe import Markup

from . import setups
from .formatting import cell, number, percent, timestamp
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
ROLLING_COLUMNS = [('symbol', 'Coin'), ('total_usd', 'Total (USD)'), ('long_usd', 'Longs liquidated (USD)'),
                   ('short_usd', 'Shorts liquidated (USD)'), ('observed_hours', 'Hours covered')]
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


PROVENANCE_COLUMNS = ('source', 'as_of', 'run_id', 'writer', 'ingested_at', 'import_source')
TIME_COLUMNS = ('observed_at', 'ts', 'hour', 'day', 'date')
WORDS = {'usd': '(USD)', 'oi': 'OI', 'hl': 'HL', 'apr': 'APR', 'pct': '%', 'dvol': 'DVOL',
         'iv': 'IV', 'rr25': 'RR25', 'pnl': 'PnL', 'roi': 'ROI', 'utc': 'UTC', 'id': ''}


NAMES = {'instrument_id': 'Market', 'instrument': 'Market', 'symbol': 'Coin', 'base': 'Coin', 'ts': 'Time',
         'usd': 'Liquidated (USD)', 'z': 'z-score', 'ratio': 'Liquidated / OI', 'n': 'Events',
         'currency': 'Currency', 'oi_src': 'OI source'}


def label(column):
    """long_usd -> Long (USD); oi_change_24h -> OI change 24h."""
    if column in NAMES:
        return NAMES[column]
    words = [WORDS.get(w.lower(), w) for w in str(column).split('_')]
    text = ' '.join(w for w in words if w).strip() or str(column)
    return text[0].upper() + text[1:]


def _when(values, now=None):
    try:
        stamps = pd.to_datetime(values, utc=True)
    except (TypeError, ValueError):
        return f'{values.min()} to {values.max()}'
    first, last = stamps.min(), stamps.max()
    now = now if now is not None else last
    return str(timestamp(first, now)) if first == last else f'{timestamp(first, now)} to {timestamp(last, now)}'


def provenance(data, now=None):
    """One readable line: where the rows come from and when they were observed."""
    parts = []
    if 'source' in data and data['source'].notna().any():
        parts.append(', '.join(sorted(data['source'].dropna().astype(str).unique())))
    for name in ('ts', 'observed_at', 'hour', 'day', 'date', 'cash_date'):
        if name in data and data[name].notna().any():
            parts.append(f'observed {_when(data[name].dropna(), now)}')
            break
    if 'as_of' in data and data['as_of'].notna().any():
        parts.append(f'computed {_when(data["as_of"].dropna(), now)}')
    return ' · '.join(parts) or 'Source and observation time not available'


def panel(snapshot, artifact, title, columns=None, *, data=None, note='', chart=None, limit=None, empty=None):
    data = frame(snapshot, artifact) if data is None else data
    columns = columns or [(c, label(c)) for c in data.columns
                          if c not in PROVENANCE_COLUMNS and c not in {'stale', 'stale_since', 'listing_hidden'}]
    # Source and computation time go to the collapsed source line. An observation-time
    # column is added only when rows were observed at different times.
    columns = [(c, t) for c, t in columns if c in data or c in {'change'}] or list(columns)
    keys = {c for c, _ in columns}
    for c in TIME_COLUMNS:
        if c in data and c not in keys and data[c].nunique(dropna=True) > 1:
            columns.append((c, 'Observed' if c in {'ts', 'observed_at'} else label(c)))
            break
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
    missing = empty or notes.get(artifact, 'No published observations for this selection.')
    component_notes = [str(v) for k, v in notes.items() if k.startswith(artifact + '.')]
    return {'title': title, 'columns': [text for _, text in columns], 'rows': rows,
            'note': note, 'empty': str(missing), 'provenance': provenance(data, snapshot.as_of),
            'component_notes': component_notes, 'chart': chart, 'shown': len(shown), 'total': len(data)}


def placeholder(title, note):
    return {'title': title, 'note': note, 'rows': [], 'empty': '', 'columns': []}


BUCKETS = {'crypto majors': 'Crypto majors', 'crypto alts': 'Crypto alts', 'pre_ipo': 'Pre-IPO', 'fx': 'FX',
           'commodity': 'Commodity', 'equity': 'Equity', 'index': 'Index', 'unclassified': 'Unclassified',
           'hl': 'Hyperliquid', 'binance': 'Binance', 'bybit': 'Bybit', 'v1': 'v1 import'}
SOURCES = {'hyperliquid': 'HL', 'binance': 'Binance', 'bybit': 'Bybit', 'coinalyze': 'Coinalyze',
           'coinalyze_agg': 'Coinalyze daily', 'deribit': 'Deribit', 'hud': 'Cash close'}


def short_source(value):
    """coinalyze:valid_history_zero_fill -> Coinalyze; hyperliquid:metaAndAssetCtxs -> HL."""
    head = str(value).split(':')[0].split('/')[0].strip().lower()
    return SOURCES.get(head, head.replace('_', ' ').capitalize())


def chart_panel(snapshot, artifact, title, values, *, data=None, time='ts', group=None, unit='USD', note='',
                by_source=True):
    data = frame(snapshot, artifact) if data is None else data
    series = {}
    if time in data:
        group_columns = [c for c in (group, 'source' if by_source else None) if c and c in data]
        group_columns = list(dict.fromkeys(group_columns))
        groups = data.groupby(group_columns, dropna=False) if group_columns else [('', data)]
        for name, subset in groups:
            for column, series_label in values:
                if column in subset:
                    points = subset.sort_values(time).tail(200)
                    multiplier = 10000 if column == 'funding_per_hour' else 1
                    parts = name if isinstance(name, tuple) else (name,)
                    named = ' / '.join(short_source(v) if c == 'source' else str(v)
                                       for c, v in zip(group_columns or [None], parts, strict=False) if str(v))
                    named = BUCKETS.get(named, named)
                    series[f'{named} {series_label}'.strip()] = [
                        (str(t), None if pd.isna(v) else float(v) * multiplier)
                        for t, v in zip(points[time], points[column], strict=True)]
    cutoff = (f"computed {pd.Timestamp(data['as_of'].max()):%Y-%m-%d %H:%M UTC}"
              if 'as_of' in data and data['as_of'].notna().any() else 'Not available')
    figure = time_series(series, title=title, unit=unit, source=provenance(data),
                         as_of=cutoff) if series else None
    # Charts carry their own timestamp axis; the table retains exact values and provenance.
    columns = [(c, c.replace('_', ' ')) for c in (group, time) if c]
    columns.extend(values)
    # The table lists the newest observations first, and only rows with a value to show.
    table = data
    present = [c for c, _ in values if c in table]
    if present:
        table = table.loc[table[present].notna().any(axis=1)]
    if time in table:
        table = table.sort_values(time, ascending=False, kind='stable')
    result = panel(snapshot, artifact, title, columns, data=table, note=note + ' Chart shows at most 200 recent observations per series.', chart=figure, limit=200)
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
    warning = ''
    if status == 'failed':
        warning = f'The latest daily brief failed ({created:%d %b %H:%M UTC}): {reason or "no reason recorded"}.'
        good = [row for row in rows if row[3] != 'failed']
        if not good:
            return placeholder('Daily brief', warning)
        created, ts, body, status, reason = good[-1]
        warning += ' Showing the last successful brief.'
    section = placeholder('Daily brief', warning)
    section.update(cards=brief_cards(body), provenance=f'app.db daily brief · as of {ts:%d %b %Y %H:%M UTC}')
    return section


def brief_cards(body):
    """Brief boxes: the bottom line first, then one card per section. Raw HTML is never rendered.

    Structured (JSON) briefs give title, headline and points; older markdown briefs are
    split at their ## headings."""
    import json

    from markdown_it import MarkdownIt
    md = MarkdownIt('commonmark', {'html': False}).enable('table')
    try:
        data = json.loads(body or '')
    except ValueError:
        data = None
    if isinstance(data, dict) and isinstance(data.get('sections'), list):
        cards = [dict(title='Bottom line', lead=True, html=Markup(md.renderInline(data.get('bottom_line', ''))))]
        for section in data['sections']:
            html = ''
            if section.get('headline'):
                html += '<p class="brief-headline">' + md.renderInline(section['headline']) + '</p>'
            if section.get('points'):
                html += '<ul>' + ''.join('<li>' + md.renderInline(point) + '</li>' for point in section['points']) + '</ul>'
            cards.append(dict(title=section.get('title', ''), lead=False, html=Markup(html)))
        return cards
    cards = []
    preamble, *chunks = ('\n' + (body or '').strip()).split('\n## ')
    preamble = '\n'.join(line for line in preamble.strip().splitlines() if not line.startswith('# '))
    if preamble.strip():
        cards.append(dict(title='Brief', lead=True, html=Markup(md.render(preamble))))
    for chunk in chunks:
        title, _, text = chunk.strip().partition('\n')
        cards.append(dict(title=title.strip('# ').strip(), lead=not cards, html=Markup(md.render(text))))
    return cards


MARKET_COLUMNS = [('instrument_id', 'Market'), ('mark_px', 'Price (USD)'), ('price_change_24h', 'Price 24h'),
                  ('day_ntl_vlm', 'Volume 24h (USD)'),
                  ('oi_usd', 'OI (USD)'), ('oi_change_1h', 'OI change 1h'),
                  ('oi_change_24h', 'OI change 24h'), ('oi_change_7d', 'OI change 7d'),
                  ('funding_per_hour', 'Funding / hour'), ('funding_annualised', 'Funding annualised'),
                  ('premium', 'Venue premium'), ('mark_oracle_premium', 'Mark / oracle premium')]
SPLIT = 10  # market columns up to and including funding; venue-specific columns go after these
HIP3_COLUMNS = MARKET_COLUMNS[:SPLIT] + [('funding_status', 'Funding baseline')] + MARKET_COLUMNS[SPLIT:]


WALLET_NET_COLUMNS = [('wallet_net_usd', 'Followed wallets net (USD)'), ('wallet_split', 'Wallets L / S')]


def with_wallets(snapshot, data):
    """Followed-wallet net position per market, from the consensus table, beside OI and funding."""
    consensus = frame(snapshot, 'consensus')
    if data.empty or 'instrument_id' not in data or not {'instrument_id', 'net_notional_usd'} <= set(consensus):
        return data
    nets = consensus[['instrument_id', 'net_notional_usd', 'long_wallets', 'short_wallets']].rename(
        columns={'net_notional_usd': 'wallet_net_usd'})
    nets['wallet_split'] = nets.long_wallets.astype('Int64').astype(str) + ' / ' + nets.short_wallets.astype('Int64').astype(str)
    return data.merge(nets[['instrument_id', 'wallet_net_usd', 'wallet_split']], on='instrument_id', how='left')


def order_markets(data):
    """Fresh before stale, Hyperliquid before reference venues, then by OI."""
    if data.empty or 'instrument_id' not in data:
        return data
    keys = pd.DataFrame({'stale': data['stale'].fillna(False).astype(bool) if 'stale' in data else False,
                         'venue': ~data.instrument_id.str.startswith('hl:'),
                         'oi': -data['oi_usd'].fillna(0) if 'oi_usd' in data else 0}, index=data.index)
    return data.loc[keys.sort_values(['stale', 'venue', 'oi'], kind='stable').index]


def context_panels():
    return [placeholder('Spot vs perp leadership — context',
                        'Binance spot / perp basis: not collected. Mark / oracle premium is '
                        'shown separately; the oracle is not an observed spot trade.'),
            placeholder('Whale liquidation clusters', 'See the market page: clusters come from followed and top wallets.')]


def build_page(snapshot, route, paths, *, now, instrument=None):
    """now is the captured generation cutoff, never an implicit wall-clock selection."""
    from .wallets import home, market_wallets, positioning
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
                           ('funding_per_hour', 'Funding / hour'), ('funding_annualised', 'Annualised')], data=heat)
        heat_panel['market_links'] = True
        add(heat_panel)
        sections.extend(home(snapshot))
        rolling = frame(snapshot, 'liquidations_24h')
        top = rolling.nlargest(10, 'total_usd') if 'total_usd' in rolling else rolling
        cascade = panel(snapshot, 'liquidations_24h', 'Cascade monitor — rolling 24h liquidations', ROLLING_COLUMNS,
                        data=top, note=ROLLING_NOTE)
        hourly = frame(snapshot, 'liquidations_hourly')
        cascade['chart'] = chart_panel(snapshot, 'liquidations_hourly', 'Last 24h liquidations — observed hourly sums',
                                      [('long_usd', 'Long'), ('short_usd', 'Short')], data=hourly)['chart']
        add(cascade)
        movers = frame(snapshot, 'movers')
        if {'metric', 'period', 'direction'} <= set(movers):
            movers = movers.groupby(['metric', 'period', 'direction'], sort=False).head(5).copy()
            movers['direction'] = movers.direction.str.capitalize()
            for metric, title, note in [('oi', 'OI movers — 1h / 24h', 'Top five up and down per period.'),
                                        ('funding', 'Funding movers — 1h / 24h',
                                         'Top five up and down per period; change in bp per hour.')]:
                add(panel(snapshot, 'movers', title, [('instrument_id', 'Market'), ('period', 'Period'),
                          ('direction', 'Direction'), ('change', 'Change')],
                          data=select(movers, 'metric', metric), note=note))
        else:
            add(panel(snapshot, 'movers', 'OI movers and funding movers', data=movers))
        closed = select(frame(snapshot, 'offhours_board'), 'cash_session_open', False)
        if not closed.empty:
            closed = closed.loc[closed.move_since_cash_close.abs().nlargest(10).index]
            add(panel(snapshot, 'offhours_board', 'Off-hours move board',
                      [('instrument_id', 'Market'), ('move_since_cash_close', 'Move'), ('cash_date', 'Cash date')], data=closed))
        add(panel(snapshot, 'regime', 'Regime context — descriptive only', data=frame(snapshot, 'regime').tail(1),
                  note='Each row is one completed UTC day (dated by its start). ' + LIMITATIONS))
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
        crypto_columns = MARKET_COLUMNS[:SPLIT] + [
            ('aggregate_oi_usd', 'Coinalyze ref OI (excl. HL)'),
            ('funding_z90', 'Funding z90'), ('crowding', 'Crowding'),
            ('binance_hyperliquid_apr_%', 'Basis Binance − HL (APR pts)'),
            ('binance_bybit_apr_%', 'Basis Binance − Bybit (APR pts)')] + WALLET_NET_COLUMNS + MARKET_COLUMNS[SPLIT:]
        crypto = order_markets(with_wallets(snapshot, crypto))
        majors = crypto.loc[crypto.base.isin(['BTC', 'ETH', 'SOL', 'HYPE'])] if 'base' in crypto else crypto.iloc[:0]
        add(panel(snapshot, 'latest_snapshots', 'Crypto majors', crypto_columns, data=majors))
        add(panel(snapshot, 'latest_snapshots', 'Crypto universe', crypto_columns, data=crypto))
        add(panel(snapshot, 'crypto_cross_section', 'Funding z90, cross-venue basis and crowding context', [
            ('symbol', 'Coin'), ('funding_z90', 'Funding z90'), ('oi_src', 'OI source'),
            ('binance_hyperliquid_apr_%', 'Basis Binance − HL (APR pts)'),
            ('binance_bybit_apr_%', 'Basis Binance − Bybit (APR pts)'),
            ('crowding', 'Crowding'), ('stale', 'Basis stale')], note=LIMITATIONS))
        add(panel(snapshot, 'liquidations_24h', 'Rolling 24h liquidations per coin', ROLLING_COLUMNS, note=ROLLING_NOTE))
        daily = frame(snapshot, 'liquidations_daily')
        if {'day', 'long_usd', 'short_usd'} <= set(daily):
            # Newest days first, biggest coins first within a day (not one coin's whole history).
            daily = daily.assign(_total=daily.long_usd.fillna(0) + daily.short_usd.fillna(0)).sort_values(
                ['day', '_total'], ascending=[False, False]).drop(columns='_total')
        add(panel(snapshot, 'liquidations_daily', 'Liquidations — daily history', data=daily,
                  note=LIQUIDATIONS_NOTE, limit=200))
    elif route == '/tradfi':
        board = frame(snapshot, 'offhours_board')
        for bucket, heading in [('index', 'Index'), ('equity', 'Single-stock and ETF'),
                              ('pre_ipo', 'Pre-IPO'), ('commodity', 'Commodity'), ('fx', 'FX'),
                              ('unclassified', 'Unclassified')]:
            data = select(latest, 'bucket', bucket)
            if 'funding_baseline' in data:
                data['funding_status'] = data.funding_baseline.map(
                    lambda v: 'pinned at baseline' if pd.notna(v) and v else None)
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
            # One comparison column: the premium to the last close in NYSE hours, the move since it off-hours.
            data['vs_cash_close'] = data.cash_premium.where(data.cash_premium.notna(),
                                                            data.get('move_since_cash_close'))
            if 'cash_source' in data:
                data['cash_source'] = data.cash_source.map(lambda v: str(v).split(':')[-1] if pd.notna(v) else None)
            data = with_wallets(snapshot, data)
            add(panel(snapshot, 'latest_snapshots', heading + ' perps', HIP3_COLUMNS[:SPLIT] + WALLET_NET_COLUMNS + [
                ('vs_cash_close', 'vs cash close'), ('cash_close', 'Cash reference'), ('cash_date', 'Cash date')]
                + HIP3_COLUMNS[SPLIT:] + [('cash_source', 'Cash source')],
                data=order_markets(data),
                note='vs cash close: in NYSE hours, the perp premium to the last completed daily close; off-hours, '
                     'the move since that close. Cash references are completed daily closes, not live quotes; '
                     '— means no close is available. Funding baseline marks HIP-3 markets pinned at 0.000625% per hour.'))
        sections.extend(positioning(snapshot, equity_only=True))
    elif route == '/m/':
        market = select(latest, 'instrument_id', instrument)
        detail = select(frame(snapshot, 'market_detail_series'), 'instrument_id', instrument)
        funding = select(frame(snapshot, 'funding_history_hourly'), 'instrument_id', instrument)
        if market.empty and detail.empty and funding.empty:
            return [placeholder('Unknown market', 'This instrument is not in the captured serving generation.')], 404
        add(panel(snapshot, 'latest_snapshots', 'Latest snapshot', MARKET_COLUMNS, data=market))
        mark = market.mark_px.dropna().iloc[0] if 'mark_px' in market and market.mark_px.notna().any() else None
        sections.append(market_wallets(snapshot, instrument, mark))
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
        if 'day' in daily:
            daily = daily.sort_values('day', ascending=False)
        add(panel(snapshot, 'liquidations_daily', 'Liquidations (aggregate across exchanges)', data=daily, note=LIQUIDATIONS_NOTE, limit=200))
        sections.extend(positioning(snapshot, instrument, only=('consensus', 'liquidation_bands', 'prints_feed')))
        add(setups.market_history(snapshot, instrument))
    elif route == '/leverage':
        add(panel(snapshot, 'leverage_map', 'OI by asset class', [
            ('bucket', 'Asset class'), ('hl_oi_usd', 'Hyperliquid OI'),
            ('reference_oi_usd', 'Binance + Bybit OI'),
            ('hl_oi_change_24h', 'HL 24h'), ('hl_oi_change_7d', 'HL 7d'),
            ('reference_oi_change_24h', 'Reference 24h'), ('reference_oi_change_7d', 'Reference 7d')]))
        history = frame(snapshot, 'oi_history_hourly')
        for group, title in [('bucket', 'Asset class — Hyperliquid'), ('venue', 'Venue')]:
            data = history
            if group == 'bucket' and 'venue' in data:
                # Reference venues' coverage varies hour to hour; summing them made the series jump.
                data = data.loc[data.venue.eq('hl')]
            if {'hour', group, 'oi_usd', 'source', 'as_of'} <= set(data):
                data = data.groupby(['hour', group], as_index=False).agg(
                    oi_usd=('oi_usd', lambda x: x.sum(min_count=1)),
                    source=('source', lambda x: ', '.join(sorted(set(x.dropna())))), as_of=('as_of', 'min'))
            add(chart_panel(snapshot, 'oi_history_hourly', f'OI over time — {title}', [('oi_usd', 'OI')],
                            data=data, time='hour', group=group, by_source=False,
                            note='Native venues only; overlapping Coinalyze aggregate excluded. Coverage may vary over time.'))
        divergence = latest.copy()
        if {'prev_day_px', 'mark_px', 'oi_change_24h'} <= set(divergence):
            divergence['price_change_24h'] = divergence.mark_px / divergence.prev_day_px.where(divergence.prev_day_px > 0) - 1
            divergence = divergence.loc[divergence.oi_change_24h.gt(0) & divergence.price_change_24h.abs().le(.01)]
        else:
            divergence = divergence.iloc[:0]
        add(panel(snapshot, 'latest_snapshots', 'OI up / price flat — descriptive divergence', MARKET_COLUMNS, data=divergence,
                  note='Flat means within ±1% versus the venue previous-day price; this is a display filter, not a passed setup.'))
        for ascending, heading in [(False, 'Build'), (True, 'Unwind')]:
            data = latest
            if {'instrument_id', 'oi_usd'} <= set(data):
                data = data.loc[~data.instrument_id.str.startswith('coinalyze:') & data.oi_usd.ge(1_000_000)]
            if 'oi_delta_24h' in data:
                data = data.loc[data.oi_delta_24h.lt(0) if ascending else data.oi_delta_24h.gt(0)].sort_values('oi_delta_24h', ascending=ascending).head(10)
            else:
                data = data.iloc[:0]
            add(panel(snapshot, 'latest_snapshots', heading + ' leaderboard — OI 24h', MARKET_COLUMNS + [('oi_delta_24h', 'OI change (USD)')], data=data))
        # Consensus and prints live on the Wallets pages; leverage keeps the liquidation clusters.
        sections.extend(positioning(snapshot, only=('liquidation_bands',)))
    elif route == '/liquidations':
        add(chart_panel(snapshot, 'liquidations_daily', 'Daily liquidations', [('long_usd', 'Long liquidations'), ('short_usd', 'Short liquidations')], time='day', data=compact_liquidations(frame(snapshot, 'liquidations_daily')), note=LIQUIDATIONS_NOTE + ' Chart sums observed coins by day; coverage varies.'))
        add(panel(snapshot, 'flush_events', 'Flush events — last 48h', note=FLUSH_NOTE))
        add(panel(snapshot, 'top_flush_now', 'Current flush observations', note=FLUSH_NOTE + ' Coins with under $50k liquidated in their newest hour are left out.',
                  empty='No coin has $50k or more liquidated in its newest observed hour.'))
        add(panel(snapshot, 'flush_after_effects', 'Flush after-effects — 24h forward falsifier', note='Exact t+24h Binance price joins; missing endpoints stay missing. Base sample requires both signal baselines. Hit rate is the share of positive returns for every sample, including shorts. Preliminary, descriptive only; clustered events do not establish an edge.'))
    elif route == '/regime':
        add(chart_panel(snapshot, 'regime', 'Regime score and components — descriptive only',
                        [(c, label(c)) for c in ['regime', 'funding_z', 'funding_pct', 'oi_z', 'momentum_z', 'breadth', 'dvol_pct']],
                        unit='Score', note=LIMITATIONS, by_source=False))
        add(panel(snapshot, 'regime_returns', 'Forward returns by regime bucket', note=LIMITATIONS,
                  data=frame(snapshot, 'regime_returns').drop(columns=['limitations'], errors='ignore')))
        options = frame(snapshot, 'options_metrics')
        # The term structure already carries 25-delta skew (RR25) per expiry, so no separate RR25 table.
        for component, heading in [('dvol', 'DVOL'), ('term_structure', 'Term structure and 25-delta skew'), ('vol_spread', 'Vol spread')]:
            data = select(options, 'component', component).dropna(axis=1, how='all')
            if {'ts', 'currency'} <= set(data):
                data = data.loc[data.ts.eq(data.groupby('currency').ts.transform('max'))]
            # Volatility levels are index points, not prices.
            data = data.drop(columns=['component'], errors='ignore').rename(columns={
                c: f'{c}_level' for c in ('open', 'high', 'low', 'close') if c in data})
            add(panel(snapshot, 'options_metrics', heading, data=data, note='Options context, not a signal. IV and realized volatility are percentages; spread percentile uses prior trailing-year observations.'))
    elif route == '/setups':
        sections.extend(setups.setups_sections(snapshot))
    elif route == '/lab':
        add(panel(snapshot, 'lab_regime_buckets', 'Forward returns by regime bucket', note=LIMITATIONS,
                  data=frame(snapshot, 'lab_regime_buckets').drop(columns=['limitations'], errors='ignore')))
    return sections, 200
