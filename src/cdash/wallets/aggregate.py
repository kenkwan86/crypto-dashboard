"""Observed wallet positioning and first-seen consensus events; no fill-price entries."""

from pathlib import Path

import numpy as np
import pandas as pd
import yaml

from cdash.store import market
from cdash.wallets.follow import selected


def event_config():
    root = Path(__file__).resolve().parents[3] / 'config'
    setups = root / 'setups.yaml'
    if setups.exists():
        config = yaml.safe_load(setups.read_text())
        if 'consensus_event' in config:
            return config['consensus_event']
    return yaml.safe_load((root / 'wallets.yaml').read_text())['consensus_event']


def positions_at(conn, now):
    return conn.execute('''SELECT * FROM wallet_positions WHERE ts <= ?
        QUALIFY row_number() OVER (PARTITION BY address,instrument ORDER BY ts DESC)=1''',
                        [now]).df()


def events(conn, now, scores, prints, config):
    rows = []
    for cohort in ('followed', 'control'):
        members = scores[scores[cohort].fillna(False)]
        since = members.groupby('address').as_of.min().to_dict()
        recent = prints[(prints.first_seen_at > now-pd.Timedelta(hours=4)) &
                        prints.label.isin(['open', 'add'])].copy()
        recent = recent[recent.apply(lambda r, since=since: r.address in since and
                                     r.first_seen_at > since[r.address] and
                                     r.last_fill_ts > since[r.address], axis=1)] if not recent.empty else recent
        if recent.empty:
            continue
        recent['signed'] = np.where(recent.side == 'B', 1, -1)*recent.notional_usd
        net = recent.groupby(['instrument', 'address'], as_index=False).signed.sum()
        net = net[net.signed != 0]
        net['direction'] = np.where(net.signed > 0, 'long', 'short')
        for (instrument, direction), group in net.groupby(['instrument', 'direction']):
            value = abs(group.signed.sum())
            if len(group) < config['min_wallets'] or value < config['notional_usd']:
                continue
            existing = conn.execute('''SELECT 1 FROM consensus_events WHERE instrument_id=?
                AND cohort=? AND direction=? AND first_seen_at > ? AND first_seen_at <= ?''',
                [instrument, cohort, direction, now-pd.Timedelta(hours=4), now]).fetchone()
            if existing:
                continue
            rows.append(dict(instrument_id=instrument, cohort=cohort, direction=direction,
                first_seen_at=now, window_start=now-pd.Timedelta(hours=4),
                notional_usd=value, wallets=len(group), source='hyperliquid:wallet prints'))
    if rows:
        market.upsert(conn, 'consensus_events', pd.DataFrame(rows),
                      ['instrument_id', 'cohort', 'direction', 'first_seen_at'])


def build(conn, now, *, config=None):
    scores = selected(conn, now)
    followed = set(scores.loc[scores.followed.fillna(False), 'address'])
    ranked = set(scores.loc[(scores.quality_rank <= 50) | (scores.tradytics_rank <= 50), 'address'])
    positions = positions_at(conn, now)
    current = positions[positions.address.isin(followed)]
    marks = conn.execute('''SELECT instrument_id,mark_px AS mark,ts FROM market_snapshots
        WHERE ts <= ? QUALIFY row_number() OVER (PARTITION BY instrument_id ORDER BY ts DESC)=1''',
                         [now]).df().set_index('instrument_id')
    changes = {}
    historical_wallets = {}
    for hours in (1, 24):
        old = positions_at(conn, now-pd.Timedelta(hours=hours))
        old = old[old.address.isin(followed)]
        changes[hours] = old.groupby('instrument').notional_usd.sum(min_count=1)
        historical_wallets[hours] = old[old.notional_usd.notna()].groupby('instrument').address.agg(set)
    consensus = []
    for instrument, group in current.groupby('instrument'):
        total = group.notional_usd.sum(min_count=1)
        weights = group['size'].abs()
        valid = group.entry.notna() & (weights > 0)
        entry = np.average(group.loc[valid, 'entry'], weights=weights[valid]) if valid.any() else None
        mark = marks.loc[instrument, 'mark'] if instrument in marks.index else None
        consensus.append(dict(instrument_id=instrument, net_notional_usd=total,
            long_wallets=group.loc[group['size'] > 0, 'address'].nunique(),
            short_wallets=group.loc[group['size'] < 0, 'address'].nunique(),
            **{f'change_{hours}h': total-changes[hours].get(instrument, np.nan)
               if set(group.address) <= historical_wallets[hours].get(instrument, set())
               else np.nan for hours in (1, 24)}, average_entry=entry,
            mark=mark, entry_vs_mark=entry/mark-1 if entry and mark else None,
            position_as_of=group.ts.min(),
            stale_wallets=group.loc[group.ts < now-pd.Timedelta(minutes=15), 'address'].nunique(),
            mark_as_of=marks.loc[instrument, 'ts']
            if instrument in marks.index else None))
    prints = conn.execute('SELECT * FROM prints WHERE first_seen_at <= ? AND last_fill_ts <= ?',
                          [now, now]).df()
    events(conn, now, scores, prints, config or event_config())
    feed = prints[prints.address.isin(followed) & (prints.notional_usd >= 5000) &
                  (prints.last_fill_ts >= now-pd.Timedelta(days=7))].sort_values(
                      ['first_seen_at', 'last_fill_ts'], ascending=False)
    fills = conn.execute('''SELECT * FROM wallet_fills WHERE ts <= ?
        AND address IN (SELECT unnest(?))''',
                         [now, sorted(followed)]).df()
    fills = fills[fills.address.isin(followed)].copy()
    fills['session_day'] = fills.ts.dt.date
    fills['bought_usd'] = np.where(fills.side == 'B', fills.price*fills['size'], 0)
    fills['sold_usd'] = np.where(fills.side == 'A', fills.price*fills['size'], 0)
    flow = fills.groupby(['instrument', 'session_day'], as_index=False).agg(
        bought_usd=('bought_usd', 'sum'), sold_usd=('sold_usd', 'sum'),
        wallets=('address', 'nunique'), wallet_addresses=('address', lambda s: ','.join(sorted(set(s)))))
    bands = positions[positions.address.isin(followed | ranked)].merge(
        marks.reset_index().rename(columns={'ts': 'mark_as_of'}),
        left_on='instrument', right_on='instrument_id')
    bands['distance'] = (bands.liquidation_price/bands.mark-1).round(12)
    bands = bands[bands.distance.between(-.1, .1) & (bands['size'] != 0)].copy()
    bands['band_lower_pct'] = np.minimum(9, np.floor((bands.distance*100).round(8)))
    bands['notional_usd'] = bands.notional_usd.abs()
    bands = bands.groupby(['instrument_id', 'band_lower_pct'], as_index=False).agg(
        notional_usd=('notional_usd', 'sum'), wallets=('address', 'nunique'),
        position_as_of=('ts', 'min'), mark_as_of=('mark_as_of', 'min'))
    bands['band_upper_pct'] = bands.band_lower_pct+1
    return dict(consensus=pd.DataFrame(consensus), prints_feed=feed, flow=flow,
                liquidation_bands=bands,
                consensus_events=conn.execute('SELECT * FROM consensus_events WHERE first_seen_at <= ?',
                                              [now]).df())
