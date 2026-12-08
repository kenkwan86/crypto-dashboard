"""Bounded wallet profile payloads, selected at the publication cutoff."""
import json

import pandas as pd

from cdash.store import app_db
from cdash.wallets.aggregate import positions_at
from cdash.wallets.follow import selected


def build(conn, paths, now):
    scores = selected(conn, now)
    pins = set()
    if paths.app_db.exists():
        with app_db.connect(paths) as state:
            pins = {r['address'] for r in state.execute('SELECT * FROM pinned_wallets')
                    if r['pinned_at'] and pd.Timestamp(r['pinned_at']) <= now}
    scores['pinned'] = scores.address.isin(pins)
    for key in ('pnl', 'win_rate', 'profit_factor', 'max_drawdown', 'sharpe', 'trips_closed',
                'coverage_note', 'mark_as_of',
                # Simple ranking (wallets/rank.py): leaderboard and stream metrics.
                'account_value', 'roi_30d', 'pnl_7d', 'pnl_1d', 'pnl_all', 'volume_30d', 'turnover',
                'trades_per_day', 'equity_share', 'segment_notional_7d', 'top_markets',
                'last_trade_ts', 'orders_per_day', 'taker_share', 'markets_7d', 'closes_7d', 'style',
                'avg_win', 'avg_loss', 'screen_note', 'screened_at', 'capped', 'role', 'master'):
        scores[key] = scores.metrics.map(lambda value, key=key: json.loads(value or '{}').get(key))
    members = set(scores.loc[scores.followed.fillna(False) | scores.pinned |
                            (scores.quality_rank <= 100) | (scores.tradytics_rank <= 100), 'address']) | pins
    profiles = []
    def records(data):
        return json.loads(data.to_json(orient='records', date_format='iso'))
    daily = conn.execute('SELECT * FROM wallet_daily WHERE date <= ?', [now.date()]).df()
    trips = conn.execute('SELECT * FROM wallet_trips WHERE open_ts <= ? AND (close_ts IS NULL OR close_ts <= ?)', [now, now]).df()
    positions = positions_at(conn, now)
    prints = conn.execute('SELECT * FROM prints WHERE first_seen_at <= ? AND last_fill_ts <= ?', [now, now]).df()
    for address in sorted(members):
        d = daily[daily.address.eq(address)].sort_values('date').tail(400)
        t = trips[trips.address.eq(address)].sort_values('open_ts').tail(100)
        p = positions[positions.address.eq(address) & positions['size'].ne(0)]
        f = prints[prints.address.eq(address)].sort_values('first_seen_at', ascending=False).head(100)
        markets = sorted(set(trips.loc[trips.address.eq(address), 'instrument']) |
                         set(prints.loc[prints.address.eq(address), 'instrument']) | set(p.instrument))
        profiles.append(dict(address=address, daily=json.dumps(records(d)), trips=json.dumps(records(t)),
                             positions=json.dumps(records(p)), prints=json.dumps(records(f)),
                             markets=json.dumps(markets)))
    persistence = conn.execute('''SELECT * FROM wallet_rank_persistence WHERE date <= ?
        QUALIFY row_number() OVER (PARTITION BY segment ORDER BY (week_share IS NOT NULL) DESC, date DESC)=1
        OR (month_share IS NOT NULL AND row_number() OVER
            (PARTITION BY segment ORDER BY (month_share IS NOT NULL) DESC, date DESC)=1)
        ORDER BY segment, date''', [now.date()]).df()
    return scores.drop(columns=['metrics']), persistence, pd.DataFrame(profiles, columns=[
        'address', 'daily', 'trips', 'positions', 'prints', 'markets'])
