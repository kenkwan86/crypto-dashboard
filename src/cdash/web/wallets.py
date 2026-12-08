"""Wallet presentation reads only the captured generation and personal app state."""
import json

import pandas as pd

from cdash.store import app_db

from .pages import frame, panel, placeholder, select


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
    data = frame(snapshot, artifact) if data is None else data.copy()
    if 'wallet_addresses' in data:
        data['wallet_addresses'] = data.wallet_addresses.map(
            lambda value: ', '.join(short_address(a) for a in value.split(',')))
    observation = 'position_as_of' if 'position_as_of' in data else 'ts'
    if observation in data and snapshot.as_of and ('liquidation_price' in data or 'position_as_of' in data):
        data['stale'] = pd.to_datetime(data[observation], utc=True) < pd.Timestamp(snapshot.as_of) - pd.Timedelta(minutes=15)
    if 'instrument' in data:
        data = data.rename(columns={'instrument': 'instrument_id'})
    if columns is None:
        columns = [(c, c.replace('_', ' ')) for c in data if c not in {'print_id', 'open_tid'}]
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
    for name, title in [('consensus', 'Followed-wallet consensus'),
                        ('prints_feed', 'Recent followed-wallet prints'),
                        ('liquidation_bands', 'Whale liquidation clusters')]:
        data = frame(snapshot, name)
        if instrument:
            data = select(data, 'instrument' if 'instrument' in data else 'instrument_id', instrument)
        result.append(table(snapshot, name, title, data=data,
            note='Observed public wallet data; not a trading signal. Stale positions remain visible. '
                 'Liquidation clusters cover followed and top wallets within 10% of the observed mark.'))
    return result


def home(snapshot):
    sections = [placeholder('Followed wallets', 'Observed positioning and opening prints by segment.')]
    ranks = frame(snapshot, 'wallet_rankings')
    for segment in ('crypto', 'equity_macro'):
        label = 'Crypto' if segment == 'crypto' else 'Equity and macro'
        changes = frame(snapshot, 'consensus')
        if 'instrument_id' in changes:
            changes = changes[changes.instrument_id.str.count(':').eq(1 if segment == 'crypto' else 2)]
        if 'change_24h' in changes:
            changes = changes.loc[changes.change_24h.notna()].assign(order=lambda d: d.change_24h.abs()).sort_values('order', ascending=False).head(5).drop(columns='order')
        prints = select(frame(snapshot, 'prints_feed'), 'label', 'open')
        members = select(ranks, 'segment', segment)
        if {'quality_rank', 'tradytics_rank'} <= set(members):
            members = members[(members.quality_rank <= 50) | (members.tradytics_rank <= 50)]
        if 'address' in prints and 'address' in members:
            prints = prints[prints.address.isin(members.address)]
        else:
            prints = prints.iloc[:0]
        if 'first_seen_at' in prints:
            prints = prints.sort_values('first_seen_at', ascending=False)
        sections += [table(snapshot, 'consensus', label + ' — largest 24h changes', data=changes),
                     table(snapshot, 'prints_feed', label + ' — newest opening prints', data=prints.head(5))]
    return sections


def build(snapshot, route, *, now, address=None, filters=None):
    if route == '/wallets':
        ranks = frame(snapshot, 'wallet_rankings')
        sections = []
        for segment in ('crypto', 'equity_macro'):
            label = 'Crypto' if segment == 'crypto' else 'Equity and macro (HIP-3)'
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
            section = table(snapshot, 'wallet_rankings', label + ' — top wallets by 30-day PnL',
                data=data, columns=columns,
                note='Hyperliquid leaderboard PnL covers all venues; a wallet is listed here when the public '
                     'trade stream saw it trade at least $25k in this segment over 7 days. Market makers '
                     '(volume >= 100x account, or >= 5,000 trades a day) and vaults are excluded. The top 30 '
                     'are followed: positions and prints update every 5 minutes. Past PnL is not a signal.')
            section['ranking'] = True
            sections.append(section)
        return sections, 200
    if route == '/wallet/':
        profiles = select(frame(snapshot, 'wallet_profiles'), 'address', address)
        coverage = select(frame(snapshot, 'wallet_rankings'), 'address', address)
        if profiles.empty and coverage.empty:
            return [placeholder('Unknown wallet', 'No published profile for this address.')], 404
        summary = [(c, c.replace('_', ' ')) for c in (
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
            sections.append(table(snapshot, 'wallet_profiles', title, data=data))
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
        return [table(snapshot, 'flow', 'Top-wallet flow by market — today (UTC)', data=today, note=note),
                table(snapshot, 'flow', 'Top-wallet flow by market — last 7 days', data=week, note=note),
                table(snapshot, 'prints_feed', 'Followed-wallet prints ($5k+)', data=data)], 200
    return positioning(snapshot), 200
