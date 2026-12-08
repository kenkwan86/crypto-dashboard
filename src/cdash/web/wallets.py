"""Wallet presentation reads only the captured generation and personal app state."""
import json

import numpy as np
import pandas as pd

from cdash.store import app_db

from .pages import PROVENANCE_COLUMNS, frame, label, panel, placeholder, select

PRINT_COLUMNS = [('address', 'Wallet'), ('instrument', 'Market'), ('side', 'Side'), ('label', 'Type'),
                 ('notional_usd', 'Notional (USD)'), ('size', 'Size'), ('avg_px', 'Avg price'),
                 ('first_fill_ts', 'First fill'), ('last_fill_ts', 'Last fill')]
CONSENSUS_COLUMNS = [('instrument_id', 'Market'), ('net_notional_usd', 'Net notional (USD)'),
                     ('long_wallets', 'Long wallets'), ('short_wallets', 'Short wallets'),
                     ('change_1h', 'Change 1h'), ('change_24h', 'Change 24h'),
                     ('side', 'Net side'), ('average_entry', 'Net-side avg entry'), ('mark', 'Mark'),
                     ('side_pnl_pct', 'Net side PnL')]
BAND_COLUMNS = [('instrument_id', 'Market'), ('liquidates', 'Liquidates'), ('band_lower_pct', 'From % of mark'),
                ('band_upper_pct', 'To % of mark'), ('price_from', 'Price from'), ('price_to', 'Price to'),
                ('notional_usd', 'Notional (USD)'), ('wallets', 'Wallets')]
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


ACTION_HOURS = 4
ACTION_COLUMNS = [('address', 'Wallet'), ('style', 'Style'), ('instrument', 'Market'), ('side', 'Side'),
                  ('labels', 'What'), ('notional_usd', 'Notional (USD)'), ('vwap', 'Avg price'),
                  ('position', 'Position now'), ('position_notional_usd', 'Position size (USD)'),
                  ('position_pnl_pct', 'Position PnL now'), ('prints', 'Prints'),
                  ('first_fill_ts', 'First fill'), ('last_fill_ts', 'Last fill')]


def wallet_actions(snapshot, prints, now, hours=ACTION_HOURS):
    """Followed-wallet prints over the last `hours`, rolled up per wallet, market and side: one
    row per decision instead of one per order slice."""
    columns = [c for c, _ in ACTION_COLUMNS]
    if prints.empty or not {'address', 'instrument', 'side', 'notional_usd', 'last_fill_ts'} <= set(prints):
        return pd.DataFrame(columns=columns)
    recent = prints[pd.to_datetime(prints.last_fill_ts, utc=True) > pd.Timestamp(now) - pd.Timedelta(hours=hours)]
    if recent.empty:
        return pd.DataFrame(columns=columns)
    size = recent['size'].abs() if 'size' in recent else pd.Series(np.nan, index=recent.index)
    price = recent['avg_px'] if 'avg_px' in recent else pd.Series(np.nan, index=recent.index)
    recent = recent.assign(value=price * size, qty=size.where(price.notna()),
                           first=recent['first_fill_ts'] if 'first_fill_ts' in recent else recent.last_fill_ts,
                           label=recent['label'] if 'label' in recent else None,
                           source=recent['source'] if 'source' in recent else None,
                           as_of=recent['as_of'] if 'as_of' in recent else None)
    order = ['open', 'add', 'trim', 'close', 'flip']
    actions = recent.groupby(['address', 'instrument', 'side'], as_index=False).agg(
        notional_usd=('notional_usd', 'sum'), value=('value', 'sum'), qty=('qty', 'sum'),
        prints=('notional_usd', 'size'), first_fill_ts=('first', 'min'), last_fill_ts=('last_fill_ts', 'max'),
        labels=('label', lambda x: ', '.join(sorted(set(x.dropna()), key=lambda v: order.index(v) if v in order else 9))),
        source=('source', 'first'), as_of=('as_of', 'first'))
    actions['vwap'] = actions.value / actions.qty.where(actions.qty > 0)
    # Is the wallet adding to a winner or averaging into a loser? Its open position now says.
    positions = open_positions(snapshot)
    if {'address', 'instrument', 'pnl_pct', 'size', 'notional_usd'} <= set(positions):
        now_held = positions.assign(
            position=np.where(positions['size'] > 0, 'long', 'short'),
            position_notional_usd=positions.notional_usd.abs())
        actions = actions.merge(now_held[['address', 'instrument', 'position', 'position_notional_usd', 'pnl_pct']]
                                .rename(columns={'pnl_pct': 'position_pnl_pct'}),
                                on=['address', 'instrument'], how='left')
    ranks = frame(snapshot, 'wallet_rankings')
    if {'address', 'style', 'tradytics_rank'} <= set(ranks):
        styles = ranks.sort_values('tradytics_rank').drop_duplicates('address')[['address', 'style']]
        actions = actions.merge(styles, on='address', how='left')
    return actions.sort_values('notional_usd', ascending=False).drop(columns=['value', 'qty'])


def hip3(instrument):
    """HIP-3 markets are hl:<dex>:<coin>; main-dex crypto is hl:<coin>."""
    return isinstance(instrument, str) and instrument.count(':') == 2


def positioning(snapshot, instrument=None, *, equity_only=False, only=None):
    result = []
    for name, title, columns in [('consensus', 'Followed-wallet consensus', CONSENSUS_COLUMNS),
                                 ('prints_feed', 'Recent followed-wallet prints', PRINT_COLUMNS),
                                 ('liquidation_bands', 'Whale liquidation clusters', BAND_COLUMNS)]:
        if only and name not in only:
            continue
        data = frame(snapshot, name)
        key = 'instrument' if 'instrument' in data else 'instrument_id'
        if instrument:
            data = select(data, key, instrument)
        elif equity_only and key in data:
            data = data[data[key].map(hip3)]
        if 'last_fill_ts' in data:
            data = data.sort_values('last_fill_ts', ascending=False)
        if 'net_notional_usd' in data:
            data = data.assign(order=data.net_notional_usd.abs()).sort_values('order', ascending=False)
        result.append(table(snapshot, name, title + (' — equity and macro' if equity_only else ''),
            data=data, columns=columns,
            note='Observed public wallet data; not a trading signal. Stale positions remain visible. '
                 'Liquidation clusters cover followed and top wallets within 10% of the observed mark.'))
    return result


MARKET_WALLET_COLUMNS = [('address', 'Wallet'), ('style', 'Style'), ('rank', 'Rank'), ('side', 'Side'),
                         ('notional_usd', 'Notional (USD)'), ('entry', 'Entry'),
                         ('unrealized_pnl', 'Unrealised PnL'), ('pnl_pct', 'PnL on position'),
                         ('leverage', 'Leverage'), ('liquidation_price', 'Liquidation price'),
                         ('liq_distance', 'Liquidation vs mark'), ('ts', 'Observed')]


def open_positions(snapshot):
    """Every followed wallet's open positions from the published profiles, with PnL on position."""
    rows = []
    for profile in frame(snapshot, 'wallet_profiles').to_dict('records'):
        for position in json.loads(profile.get('positions') or '[]'):
            if position.get('size'):
                rows.append({**position, 'address': profile['address']})
    data = pd.DataFrame(rows)
    if data.empty:
        return data
    # Only wallets followed now: a wallet that left the set keeps its last observed position.
    ranks = frame(snapshot, 'wallet_rankings')
    if {'address', 'followed'} <= set(ranks):
        followed = set(ranks.loc[ranks.followed.fillna(False).astype(bool), 'address'])
        data = data[data.address.isin(followed)].copy()
    if {'unrealized_pnl', 'size', 'entry'} <= set(data):
        # Return on entry cost, the same basis as the consensus table.
        cost = pd.to_numeric(data['size'], errors='coerce').abs() * pd.to_numeric(data.entry, errors='coerce')
        data['pnl_pct'] = pd.to_numeric(data.unrealized_pnl, errors='coerce') / cost.where(cost > 0)
    return data


def market_wallets(snapshot, instrument, mark=None):
    """Who makes up the consensus in one market: each followed wallet's open position."""
    data = open_positions(snapshot)
    data = data[data.instrument.eq(instrument)].copy() if 'instrument' in data else data
    if not data.empty:
        ranks = frame(snapshot, 'wallet_rankings')
        if {'address', 'style', 'tradytics_rank', 'segment'} <= set(ranks):
            here = ranks[ranks.segment.eq('equity_macro' if hip3(instrument) else 'crypto')]
            best = here.sort_values('tradytics_rank').drop_duplicates('address')
            data = data.merge(best[['address', 'style', 'tradytics_rank']].rename(
                columns={'tradytics_rank': 'rank'}), on='address', how='left')
        data['side'] = np.where(data['size'] > 0, 'long', 'short')
        notional = data.notional_usd.abs()
        if mark and mark > 0 and 'liquidation_price' in data:
            data['liq_distance'] = pd.to_numeric(data.liquidation_price, errors='coerce') / mark - 1
        data = data.assign(order=notional).sort_values('order', ascending=False).drop(columns='order')
    return table(snapshot, 'wallet_profiles', 'Followed wallets in this market', data=data,
                 columns=MARKET_WALLET_COLUMNS,
                 note='Each followed wallet\'s open position here, largest first. PnL on position is unrealised '
                      'PnL over notional. Liquidation vs mark is how far price must move to liquidate it.')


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
            traders = data.loc[data.tradytics_rank.notna()].sort_values('tradytics_rank') \
                if 'tradytics_rank' in data else data
            columns = [(c, t) for c, t in (
                ('tradytics_rank', 'Rank'), ('address', 'Wallet'), ('style', 'Style'),
                ('account_value', 'Account (USD)'), ('pnl', '30d PnL (USD)'), ('roi_30d', '30d ROI'),
                ('pnl_7d', '7d PnL (USD)'), ('pnl_all', 'All-time PnL (USD)'), ('win_rate', 'Win rate 7d'),
                ('profit_factor', 'Profit factor 7d'), ('avg_win', 'Avg win (USD)'), ('avg_loss', 'Avg loss (USD)'),
                ('closes_7d', 'Closes 7d'), ('orders_per_day', 'Orders / day'),
                ('top_markets', 'Top markets'), ('followed', 'Followed'))
                if c in traders or c in ('tradytics_rank', 'address')]
            section = table(snapshot, 'wallet_rankings', heading + ' — traders worth following',
                data=traders, columns=columns,
                note='Human-paced traders only: screened from each wallet\'s own fills over 7 days, '
                     'at most 300 orders a day (Swing: up to 30, Active: 30 to 300), positive all-time PnL '
                     'and at least 10 closing orders. Ranked by Hyperliquid 30-day PnL (all venues); the top 30 '
                     'are followed (positions and prints every 5 minutes).\n'
                     'Win rate and profit factor (total won ÷ total lost) are on closing orders, net of fees. '
                     'Past PnL is not a signal.')
            section['ranking'] = True
            sections.append(section)
            bots = data[data['class'].eq('bot')].sort_values('pnl', ascending=False) \
                if 'class' in data and 'pnl' in data else data.iloc[:0]
            bot_columns = [(c, t) for c, t in (
                ('address', 'Wallet'), ('account_value', 'Account (USD)'), ('pnl', '30d PnL (USD)'),
                ('roi_30d', '30d ROI'), ('orders_per_day', 'Orders / day'), ('trades_per_day', 'Fills / day'),
                ('markets_7d', 'Markets 7d'), ('win_rate', 'Win rate 7d'), ('profit_factor', 'Profit factor 7d'),
                ('top_markets', 'Top markets')) if c in bots or c == 'address']
            section = table(snapshot, 'wallet_rankings', heading + ' — bots (not followed)',
                data=bots, columns=bot_columns,
                note='Profitable wallets placing more than 300 orders a day. Too fast to follow trade by trade; '
                     'listed for reference.')
            section['ranking'] = True
            sections.append(section)
        return sections, 200
    if route == '/wallet/':
        profiles = select(frame(snapshot, 'wallet_profiles'), 'address', address)
        coverage = select(frame(snapshot, 'wallet_rankings'), 'address', address)
        if profiles.empty and coverage.empty:
            return [placeholder('Unknown wallet', 'No published profile for this address.')], 404
        names = {'tradytics_rank': 'Rank', 'pnl': '30d PnL', 'segment_notional_7d': 'Traded here 7d (USD)',
                 'volume_30d': '30d volume', 'last_trade_ts': 'Last trade', 'coverage_note': 'Basis',
                 'trades_per_day': 'Fills / day (stream)', 'win_rate': 'Win rate 7d (closing orders)',
                 'profit_factor': 'Profit factor 7d', 'closes_7d': 'Closing orders 7d',
                 'markets_7d': 'Markets traded 7d', 'screen_note': 'Why not ranked',
                 'avg_win': 'Avg win (USD)', 'avg_loss': 'Avg loss (USD)', 'screened_at': 'Screened',
                 'pnl_all': 'All-time PnL', 'role': 'Hyperliquid role', 'master': 'Master account'}
        summary = [(c, names.get(c, label(c))) for c in (
            'segment', 'tradytics_rank', 'class', 'account_value', 'pnl', 'roi_30d', 'pnl_7d', 'pnl_1d',
            'pnl_all', 'volume_30d', 'segment_notional_7d', 'equity_share', 'top_markets', 'style',
            'screen_note', 'orders_per_day', 'trades_per_day', 'taker_share', 'markets_7d', 'closes_7d',
            'win_rate', 'profit_factor', 'avg_win', 'avg_loss', 'screened_at', 'role', 'master', 'last_trade_ts',
            'followed', 'coverage_note') if c in coverage]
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
        actions = wallet_actions(snapshot, data, now)
        return [table(snapshot, 'prints_feed', f'Followed-wallet actions — last {ACTION_HOURS}h', data=actions,
                      columns=ACTION_COLUMNS,
                      note='Each followed wallet\'s prints in the last four hours, combined per market and side '
                           '(one row per decision, not per order slice). Largest first. Prints under $5k are not shown.'),
                table(snapshot, 'flow', 'Top-wallet flow by market — today (UTC)', data=today, note=note,
                      columns=FLOW_COLUMNS),
                table(snapshot, 'flow', 'Top-wallet flow by market — last 7 days', data=week, note=note,
                      columns=FLOW_COLUMNS[:4] + [('days', 'Days')]),
                table(snapshot, 'prints_feed', 'Followed-wallet prints ($5k+)', data=data,
                      columns=PRINT_COLUMNS)], 200
    return positioning(snapshot), 200
