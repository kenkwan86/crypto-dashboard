"""Wallet presentation reads only the captured generation and personal app state."""
import json

import pandas as pd

from cdash.store import app_db

from .pages import chart_panel, frame, panel, placeholder, select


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
        ranks, persistence = frame(snapshot, 'wallet_rankings'), frame(snapshot, 'rank_persistence')
        sections = []
        for segment in ('crypto', 'equity_macro'):
            label = 'Crypto' if segment == 'crypto' else 'Equity and macro'
            observed = select(persistence, 'segment', segment)
            measured = observed.dropna(subset=['week_share']) if 'week_share' in observed else observed
            share = measured.iloc[-1].get('week_share') if not measured.empty else None
            if share is None or pd.isna(share) or share < .3:
                sections.append(placeholder(label + ' — ranking is noise',
                    '7-day persistence is not yet measurable.' if share is None or pd.isna(share)
                    else f'7-day persistence is below 30% ({share:.1%}).'))
            sections.append(table(snapshot, 'rank_persistence', label + ' — rank persistence', data=observed,
                note='Quality top-50 overlap. Date is the starting cohort; latest measurable week and month may use different cohorts.'))
            for rank, title in [('quality_rank', 'Quality'), ('tradytics_rank', 'Tradytics rule')]:
                data = select(ranks, 'segment', segment)
                data = data.loc[data[rank].notna()].sort_values(rank) if rank in data else data
                columns = [(c, c.replace('_', ' ')) for c in (rank, 'address', 'class', 'pnl', 'win_rate', 'profit_factor', 'sharpe', 'max_drawdown', 'trips_closed', 'covered_from', 'covered_to', 'ceiling_hit', 'underwater', 'followed', 'control', 'pinned', 'mark_as_of', 'coverage_note')]
                section = table(snapshot, 'wallet_rankings', label + ' — ' + title, data=data, columns=columns,
                    note='Descriptive daily ranking. Covered span and flags apply to this score; missing metrics stay unavailable.')
                section['ranking'] = True
                sections.append(section)
        return sections, 200
    if route == '/wallet/':
        profiles = select(frame(snapshot, 'wallet_profiles'), 'address', address)
        if profiles.empty:
            return [placeholder('Unknown wallet', 'No published profile for this address.')], 404
        profile = profiles.iloc[0]
        coverage = select(frame(snapshot, 'wallet_rankings'), 'address', address)
        sections = [table(snapshot, 'wallet_rankings', 'Mark coverage and sources', data=coverage,
                          columns=[(c, c.replace('_', ' ')) for c in
                                   ('segment', 'mark_as_of', 'coverage_note')])]
        for key, title in [('daily', 'Marked equity curve'), ('trips', 'Trips'),
                           ('positions', 'Open positions with liquidation prices'), ('prints', 'Recent prints')]:
            data = pd.DataFrame(json.loads(profile[key]))
            data['source'] = profile.get('source', 'Hyperliquid wallet observations')
            data['as_of'] = profile.get('as_of', snapshot.as_of)
            data = data.drop(columns=['address'], errors='ignore')
            if key == 'daily':
                sections.append(chart_panel(snapshot, 'wallet_profiles', title, [('account_value', 'Account value (USD)')],
                    data=data.tail(60), time='date', group='segment', note='Marked account value from wallet_daily; gaps are not filled. Deposits and withdrawals can change account value; this is not a return curve.'))
            else:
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
        if 'session_day' in flow:
            flow = flow[pd.to_datetime(flow.session_day).dt.date == now.date()]
        return [table(snapshot, 'prints_feed', 'Followed-wallet prints', data=data),
                table(snapshot, 'flow', 'Per-market flow — current UTC session day', data=flow,
                      note='Observed fills for the UTC date at the generation cutoff; no fallback to an older day.')], 200
    return positioning(snapshot), 200
