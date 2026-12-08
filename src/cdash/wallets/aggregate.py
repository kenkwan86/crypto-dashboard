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


FLOW_RANK = 100
FLOW_DAYS = 7


def stream_flow(conn, now, scores):
    """Per market and UTC day: what the top-ranked wallets bought and sold on the public stream.

    Every trade has a buyer and a seller, so all-wallet flow nets to zero; a ranked subset
    does not. Rows without the buy/sell split (stream data written before it existed) are
    left out rather than guessed.
    """
    ranked = scores[(scores.tradytics_rank <= FLOW_RANK) & scores['class'].eq('directional')] \
        if {'tradytics_rank', 'class'} <= set(scores) else scores.iloc[:0]
    columns = ['instrument', 'session_day', 'bought_usd', 'sold_usd', 'net_usd', 'wallets',
               'wallet_addresses']
    if ranked.empty:
        return pd.DataFrame(columns=columns)
    rows = conn.execute('''
        SELECT instrument_id AS instrument, date AS session_day, address,
            sum(buy_notional_usd) AS bought_usd, sum(sell_notional_usd) AS sold_usd
        FROM wallet_activity
        WHERE date > ? AND date <= ? AND buy_notional_usd IS NOT NULL
            AND (last_ts IS NULL OR last_ts <= ?) AND address IN (SELECT unnest(?))
        GROUP BY 1, 2, 3
    ''', [(now - pd.Timedelta(days=FLOW_DAYS)).date(), now.date(), now,
          sorted(set(ranked.address))]).df()
    if rows.empty:
        return pd.DataFrame(columns=columns)
    rows['net_usd'] = rows.bought_usd - rows.sold_usd
    rows['size'] = rows.net_usd.abs()
    # Name only the five largest net contributors per market-day; the count covers all.
    named = (rows.sort_values(['size', 'address'], ascending=[False, True])
             .groupby(['instrument', 'session_day']).address
             .agg(lambda s: ','.join(s.head(5))).rename('wallet_addresses'))
    flow = rows.groupby(['instrument', 'session_day']).agg(
        bought_usd=('bought_usd', 'sum'), sold_usd=('sold_usd', 'sum'), net_usd=('net_usd', 'sum'),
        wallets=('address', 'nunique')).join(named).reset_index()
    flow = flow.assign(order=flow.net_usd.abs()).sort_values(
        ['session_day', 'order'], ascending=[False, False]).drop(columns='order')
    return flow[columns]


MATCHED_SHARE = 0.8


def matched_change(group, before, observed, instrument):
    """Net notional change over wallets observed at both times (prior holdings of wallets that
    since closed included). Shown only when those wallets hold >= MATCHED_SHARE of the market's
    current gross notional, so a newly followed wallet does not blank the change for a day."""
    now_rows = group[group.address.isin(observed)]
    gross = group.notional_usd.abs().sum()
    covered = now_rows.notional_usd.abs().sum()
    if gross > 0 and covered / gross < MATCHED_SHARE:
        return np.nan
    prior = before[before.index.get_level_values('instrument') == instrument] if len(before) else before
    prior_total = prior[prior.index.get_level_values('address').isin(observed)].sum() if len(prior) else 0.0
    return now_rows.notional_usd.sum() - (0.0 if pd.isna(prior_total) else prior_total)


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
    polled = {}
    old_by = {}
    for hours in (1, 24):
        old = positions_at(conn, now-pd.Timedelta(hours=hours))
        old = old[old.address.isin(followed)]
        changes[hours] = old.groupby('instrument').notional_usd.sum(min_count=1)
        # A wallet observed by then with no row in a market held nothing there (closes are
        # written as explicit zeros); a wallet not yet observed is left out of the change.
        polled[hours] = set(old.address)
        old_by[hours] = old.groupby(['instrument', 'address']).notional_usd.sum(min_count=1)
    consensus = []
    for instrument, group in current.groupby('instrument'):
        total = group.notional_usd.sum(min_count=1)
        mark = marks.loc[instrument, 'mark'] if instrument in marks.index else None
        # Entry and PnL of the dominant side only: blending longs and shorts means nothing.
        side = np.sign(total) if total == total and total else 0
        held = group[(np.sign(group['size']) == side) & group.entry.notna() & (group['size'] != 0)] \
            if side else group.iloc[:0]
        entry = np.average(held.entry, weights=held['size'].abs()) if len(held) else None
        consensus.append(dict(instrument_id=instrument, net_notional_usd=total,
            long_wallets=group.loc[group['size'] > 0, 'address'].nunique(),
            short_wallets=group.loc[group['size'] < 0, 'address'].nunique(),
            **{f'change_{hours}h': matched_change(group, old_by[hours], polled[hours], instrument)
               for hours in (1, 24)},
            side='long' if side > 0 else 'short' if side < 0 else None, average_entry=entry,
            mark=mark, side_pnl_pct=(mark / entry - 1) * side if entry and mark else None,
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
    flow = stream_flow(conn, now, scores)
    bands = positions[positions.address.isin(followed | ranked)].merge(
        marks.reset_index().rename(columns={'ts': 'mark_as_of'}),
        left_on='instrument', right_on='instrument_id')
    bands['distance'] = (bands.liquidation_price/bands.mark-1).round(12)
    bands = bands[bands.distance.between(-.1, .1) & (bands['size'] != 0)].copy()
    bands['band_lower_pct'] = np.minimum(9, np.floor((bands.distance*100).round(8)))
    bands['notional_usd'] = bands.notional_usd.abs()
    # Longs liquidate below the mark (forced selling), shorts above it (forced buying).
    bands['liquidates'] = np.where(bands['size'] > 0, 'longs (sell)', 'shorts (buy)')
    bands = bands.groupby(['instrument_id', 'band_lower_pct', 'liquidates'], as_index=False).agg(
        notional_usd=('notional_usd', 'sum'), wallets=('address', 'nunique'),
        position_as_of=('ts', 'min'), mark_as_of=('mark_as_of', 'min'), mark=('mark', 'last'))
    bands['band_upper_pct'] = bands.band_lower_pct+1
    bands['price_from'] = bands.mark * (1 + bands.band_lower_pct / 100)
    bands['price_to'] = bands.mark * (1 + bands.band_upper_pct / 100)
    return dict(consensus=pd.DataFrame(consensus), prints_feed=feed, flow=flow,
                liquidation_bands=bands,
                consensus_events=conn.execute('SELECT * FROM consensus_events WHERE first_seen_at <= ?',
                                              [now]).df())
