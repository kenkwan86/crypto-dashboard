"""Wallet presentation reads only the captured generation and personal app state."""
import json

import pandas as pd

from cdash.store import app_db

from .pages import PROVENANCE_COLUMNS, frame, label, panel, placeholder, select

PRINT_COLUMNS = [('address', 'Wallet'), ('instrument', 'Market'), ('side', 'Side'), ('label', 'Type'),
                 ('notional_usd', 'Notional (USD)'), ('size', 'Size'), ('avg_px', 'Avg price'),
                 ('first_fill_ts', 'First fill'), ('last_fill_ts', 'Last fill')]
CONSENSUS_COLUMNS = [('instrument_id', 'Market'), ('net_notional_usd', 'Net notional (USD)'),
                     ('long_wallets', 'Long wallets'), ('short_wallets', 'Short wallets'),
                     ('change_1h', 'Change 1h'), ('change_24h', 'Change 24h'),
                     ('average_entry', 'Avg entry'), ('mark', 'Mark'), ('entry_vs_mark', 'Entry vs mark')]
BAND_COLUMNS = [('instrument_id', 'Market'), ('band_lower_pct', 'From % of mark'),
                ('band_upper_pct', 'To % of mark'), ('notional_usd', 'Notional (USD)'), ('wallets', 'Wallets')]
FLOW_COLUMNS = [('instrument', 'Market'), ('bought_usd', 'Bought (USD)'), ('sold_usd', 'Sold (USD)'),
                ('net_usd', 'Net (USD)'), ('wallets', 'Wallets'), ('wallet_addresses', 'Largest wallets')]
POSITION_COLUMNS = [('instrument', 'Market'), ('size', 'Size'), ('entry', 'Entry'),
                    ('notional_usd', 'Notional (USD)'), ('unrealized_pnl', 'Unrealised PnL'),
                    ('leverage', 'Leverage'), ('liquidation_price', 'Liquidation price'), ('ts', 'Observed')]
HIDDEN = {'index', 'level_0', 'print_id', 'open_tid', 'stale_since', *PROVENANCE_COLUMNS}


def segment_of(instrument):
    """hl:BTC is crypto (main venue); hl:xyz:NVDA is equity and macro (HIP-3)."""
    return 'crypto' if isinstance(instrument, str) and instrument.count(':') == 1 else 'equity_macro'


def readable(data):
    data = data.copy()
    if 'side' in data:
        data['side'] = data.side.map({'B': 'Buy', 'A': 'Sell'}).fillna(data.side)
    return data


def short_address(value):
    return value[:6] + '…' + value[-4:] if isinstance(value, str) and value.startswith('0x') else value


def personal(paths, address):
    if not paths.app_db.exists():
        return '', False
    with app_db.connect(paths) as conn:
        row = conn.execute('SELECT label FROM wallet_labels WHERE address=?', [address]).fetchone()
        pinned = conn.execute('SELECT 1 FROM pinned_wallets WHERE address=?', [address]).fetchone()
    return row[0] if row else '', bool(pinned)


def table(snapshot, artifact, title, *, data=None, columns=None, note=''):
    data = readable(frame(snapshot, artifact) if data is None else data)
    if 'wallet_addresses' in data:
        data['wallet_addresses'] = data.wallet_addresses.map(
            lambda value: ', '.join(short_address(a) for a in value.split(',')))
    observation = 'position_as_of' if 'position_as_of' in data else 'ts'
    if observation in data and snapshot.as_of and ('liquidation_price' in data or 'position_as_of' in data):
        data['stale'] = pd.to_datetime(data[observation], utc=True) < pd.Timestamp(snapshot.as_of) - pd.Timedelta(minutes=15)
    if 'instrument' in data:
        data = data.rename(columns={'instrument': 'instrument_id'})
    if columns is None:
        columns = [(c, label(c)) for c in data if c not in HIDDEN]
    columns = [('instrument_id' if c == 'instrument' else c, t) for c, t in columns]
    columns = [(c, t) for c, t in columns if c in data] or columns
    result = panel(snapshot, artifact, title, columns, data=data, limit=30, note=note)
    for row in result['rows']:
        for cell in row:
            if cell['key'] == 'address':
                cell['href'] = '/wallet/' + str(cell['value'])
                cell['value'] = short_address(cell['value'])
                cell['sort'] = cell['value']
    return result


def positioning(snapshot, instrument=None):
    result = []
    for name, title, columns in [('consensus', 'Followed-wallet consensus', CONSENSUS_COLUMNS),
                                 ('prints_feed', 'Recent followed-wallet prints', PRINT_COLUMNS),
                                 ('liquidation_bands', 'Whale liquidation clusters', BAND_COLUMNS)]:
        data = frame(snapshot, name)
        if instrument:
            data = select(data, 'instrument' if 'instrument' in data else 'instrument_id', instrument)
        if 'last_fill_ts' in data:
            data = data.sort_values('last_fill_ts', ascending=False)
        if 'net_notional_usd' in data:
            data = data.assign(order=data.net_notional_usd.abs()).sort_values('order', ascending=False)
        result.append(table(snapshot, name, title, data=data, columns=columns,
            note='Observed public wallet data; not a trading signal. Stale positions remain visible. '
                 'Liquidation clusters cover followed and top wallets within 10% of the observed mark.'))
    return result


def home(snapshot):
    sections = [placeholder('Followed wallets', 'Observed positioning and opening prints by segment.')]
    for segment in ('crypto', 'equity_macro'):
        title = 'Crypto' if segment == 'crypto' else 'Equity and macro'
        changes = frame(snapshot, 'consensus')
        if 'instrument_id' in changes:
            changes = changes[changes.instrument_id.str.count(':').eq(1 if segment == 'crypto' else 2)]
        if 'change_24h' in changes:
            changes = changes.loc[changes.change_24h.notna()].assign(order=lambda d: d.change_24h.abs()).sort_values('order', ascending=False).head(5).drop(columns='order')
        prints = select(frame(snapshot, 'prints_feed'), 'label', 'open')
        if 'instrument' in prints:
            prints = prints[prints.instrument.map(segment_of).eq(segment)]
        if 'last_fill_ts' in prints:
            prints = prints.sort_values('last_fill_ts', ascending=False)
        if not changes.empty:  # needs 24h of followed-wallet position snapshots
            sections.append(table(snapshot, 'consensus', title + ' — largest 24h changes', data=changes,
                                  columns=CONSENSUS_COLUMNS))
        sections.append(table(snapshot, 'prints_feed', title + ' — newest opening prints', data=prints.head(5),
                              columns=PRINT_COLUMNS))
    return sections


def build(snapshot, route, *, now, address=None, filters=None):
    if route == '/wallets':
        ranks = frame(snapshot, 'wallet_rankings')
        sections = []
        for segment in ('crypto', 'equity_macro'):
            heading = 'Crypto' if segment == 'crypto' else 'Equity and macro (HIP-3)'
            data = select(ranks, 'segment', segment)
            data = data.loc[data.tradytics_rank.notna()].sort_values('tradytics_rank') \
                if 'tradytics_rank' in data else data
            columns = [(c, t) for c, t in (
                ('tradytics_rank', 'Rank'), ('address', 'Wallet'), ('account_value', 'Account (USD)'),
                ('pnl', '30d PnL (USD)'), ('roi_30d', '30d ROI'), ('pnl_7d', '7d PnL (USD)'),
                ('pnl_1d', '1d PnL (USD)'), ('segment_notional_7d', 'Traded here 7d (USD)'),
                ('equity_share', 'Equity share'), ('top_markets', 'Top markets'),
                ('trades_per_day', 'Trades / day'), ('followed', 'Followed'), ('pinned', 'Pinned'))
                if c in data or c in ('tradytics_rank', 'address')]
            section = table(snapshot, 'wallet_rankings', heading + ' — top wallets by 30-day PnL',
                data=data, columns=columns,
                note='Ranked by Hyperliquid 30-day PnL (all venues). Listed when the wallet traded at least $25k '
                     'in this segment over 7 days; market makers and vaults excluded. The top 30 are followed '
                     '(positions and prints every 5 minutes). Past PnL is not a signal.')
            section['ranking'] = True
            sections.append(section)
        return sections, 200
    if route == '/wallet/':
        profiles = select(frame(snapshot, 'wallet_profiles'), 'address', address)
        coverage = select(frame(snapshot, 'wallet_rankings'), 'address', address)
        if profiles.empty and coverage.empty:
            return [placeholder('Unknown wallet', 'No published profile for this address.')], 404
        names = {'tradytics_rank': 'Rank', 'pnl': '30d PnL', 'segment_notional_7d': 'Traded here 7d (USD)',
                 'volume_30d': '30d volume', 'last_trade_ts': 'Last trade', 'coverage_note': 'Basis'}
        summary = [(c, names.get(c, label(c))) for c in (
            'segment', 'tradytics_rank', 'class', 'account_value', 'pnl', 'roi_30d', 'pnl_7d', 'pnl_1d',
            'volume_30d', 'segment_notional_7d', 'equity_share', 'top_markets', 'trades_per_day',
            'last_trade_ts', 'followed', 'coverage_note') if c in coverage]
        sections = [table(snapshot, 'wallet_rankings', 'Ranking', data=coverage, columns=summary)]
        if profiles.empty:
            return sections, 200
        profile = profiles.iloc[0]
        for key, title in [('positions', 'Open positions with liquidation prices'), ('prints', 'Recent prints'),
                           ('trips', 'Trips')]:
            data = pd.DataFrame(json.loads(profile[key]))
            if data.empty and key == 'trips':
                continue
            data['source'] = profile.get('source', 'Hyperliquid wallet observations')
            data['as_of'] = profile.get('as_of', snapshot.as_of)
            data = data.drop(columns=['address'], errors='ignore')
            columns = {'positions': POSITION_COLUMNS, 'prints': PRINT_COLUMNS[1:]}.get(key)
            if key == 'prints' and 'last_fill_ts' in data:
                data = data.sort_values('last_fill_ts', ascending=False)
            if key == 'positions' and 'notional_usd' in data:
                data = data.assign(order=data.notional_usd.abs()).sort_values('order', ascending=False)
            sections.append(table(snapshot, 'wallet_profiles', title, data=data, columns=columns))
        markets = pd.DataFrame({'instrument_id': json.loads(profile.markets), 'source': profile.get('source'), 'as_of': profile.get('as_of')})
        sections.append(table(snapshot, 'wallet_profiles', 'Markets traded', data=markets))
        return sections, 200
    if route == '/flow':
        data = frame(snapshot, 'prints_feed')
        for key in ('instrument', 'side', 'label'):
            if filters and filters.get(key):
                data = select(data, key, filters[key])
        flow = frame(snapshot, 'flow')
        if filters and filters.get('instrument') and 'instrument' in flow:
            flow = select(flow, 'instrument', filters['instrument'])
        today, week = flow.iloc[:0], flow.iloc[:0]
        for column in ('bought_usd', 'sold_usd'):
            if column not in flow:
                flow[column] = 0.0
        if 'net_usd' not in flow:
            flow['net_usd'] = flow.bought_usd.fillna(0) - flow.sold_usd.fillna(0)
        if 'session_day' in flow and not flow.empty:
            days = pd.to_datetime(flow.session_day).dt.date
            today = flow[days == now.date()]
            week = flow.groupby('instrument', as_index=False).agg(
                bought_usd=('bought_usd', 'sum'), sold_usd=('sold_usd', 'sum'), net_usd=('net_usd', 'sum'),
                days=('session_day', 'nunique'), source=('source', 'first'), as_of=('as_of', 'first'))
            week = week.assign(order=week.net_usd.abs()).sort_values('order', ascending=False).drop(columns='order')
        note = ('Top-100 ranked wallets per segment, from the public trade stream (every trade names buyer '
                'and seller). Net = bought minus sold. Days before the stream recorded the buy/sell split are left out.')
        if 'last_fill_ts' in data:
            data = data.sort_values('last_fill_ts', ascending=False)
        return [table(snapshot, 'flow', 'Top-wallet flow by market — today (UTC)', data=today, note=note,
                      columns=FLOW_COLUMNS),
                table(snapshot, 'flow', 'Top-wallet flow by market — last 7 days', data=week, note=note,
                      columns=FLOW_COLUMNS[:4] + [('days', 'Days')]),
                table(snapshot, 'prints_feed', 'Followed-wallet prints ($5k+)', data=data,
                      columns=PRINT_COLUMNS)], 200
    return positioning(snapshot), 200
