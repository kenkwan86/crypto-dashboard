"""Pre-registered triggers. All features are trailing and available at evaluation time."""
import json

import numpy as np
import pandas as pd

from cdash.setups.config import load_setups
from cdash.setups.data import LIMITATION, Data, cash_open, utc

COLUMNS = ['trigger_ts', 'instrument_id', 'direction', 'details']
# ETFs in the instrument catalog remain equity for display/costs, but the S4
# registration explicitly excludes them from its single-stock experiment.
ETF_UNDERLYINGS = {'DRV', 'EWJ', 'EWT', 'EWY', 'EWZ', 'GDX', 'IGV', 'KORU', 'KWEB',
                   'MAGS', 'MUU', 'NVDL', 'SMH', 'SOXL', 'SOXS', 'TLT', 'TQQQ',
                   'URNM', 'XBI', 'XLE'}


def registration(setup_id):
    return next(s for s in load_setups().setups if s.id == setup_id)


def result(rows=(), limitations=(), data=None):
    frame = pd.DataFrame(rows, columns=COLUMNS)
    frame.attrs['limitations'] = [LIMITATION, *limitations]
    frame.attrs['eligible_starts'] = data.eligible if data is not None else {}
    return frame


def grid(series, frequency='1h'):
    if series.empty:
        return series
    return series.reindex(pd.date_range(series.index.min(), series.index.max(), freq=frequency))


def emit(rows, data, iid, mask, direction, start, end, details, eligible=None):
    eligible = mask if eligible is None else eligible
    eligible = eligible.fillna(False) & data.member(iid, eligible.index)
    eligible &= (eligible.index >= utc(start)) & (eligible.index <= min(utc(end), data.now))
    times = eligible.index[eligible]
    if len(times):
        info = details(times[0]) if callable(details) else details
        key = info.get("spec", "primary")
        data.eligible[key] = min(data.eligible.get(key, times[0]), times[0])
    mask = mask.fillna(False) & data.member(iid, mask.index)
    mask &= (mask.index >= utc(start)) & (mask.index <= min(utc(end), data.now))
    for ts in mask.index[mask]:
        d = direction.loc[ts] if isinstance(direction, pd.Series) else direction
        if pd.isna(d) or d == 0:
            continue
        info = details(ts) if callable(details) else details
        rows.append((ts, iid, int(d), json.dumps(info, default=str)))


def _crypto(conn, start, end, now, setup_id):
    data, spec, rows = Data(conn, now), registration(setup_id), []
    th = {k: v.value for k, v in spec.trigger.thresholds.items()}
    for iid, instrument in data.instruments.iterrows():
        if instrument.venue != 'binance' or not instrument.asset_class.startswith('crypto'):
            continue
        price = grid(data.price(iid))
        if price.empty:
            continue
        oi, source = data.oi(iid)
        oi = oi.reindex(price.index)
        complete = price.notna().rolling(721).sum().eq(721) & oi.notna().rolling(721).sum().eq(721)
        details = {'spec': 'crypto', 'mode': 'historical', 'price_source': iid,
                   'oi_source': source, 'version': 'hourly'}
        if setup_id == 'S1':
            candidates = data.instruments.index[(data.instruments.base == instrument.base)
                                                & (data.instruments.venue == 'coinalyze')]
            for liq_id in candidates:
                long = data.series('liquidations', liq_id, 'long_usd', interval='1h').reindex(price.index)
                short = data.series('liquidations', liq_id, 'short_usd', interval='1h').reindex(price.index)
                liq = long + short
                prior = liq.shift(1).rolling(720, min_periods=720)
                z = (liq - prior.mean()) / prior.std().replace(0, np.nan)
                mask = complete & z.ge(th['liquidation_z']) & (100 * (oi / oi.shift(1) - 1)).le(-th['oi_drop_pct'])
                emit(rows, data, iid, mask, -np.sign(price.diff()), start, end,
                     details | {'liquidation_source': liq_id, 'liquidation_interval': '1h'},
                     eligible=complete & prior.count().eq(720) & liq.notna())
        elif setup_id == 'S2':
            funding_ids = data.instruments.index[(data.instruments.base == instrument.base)
                                                 & data.instruments.venue.isin(['binance', 'hl'])
                                                 & data.instruments.dex.fillna('main').isin(['', 'main'])]
            for funding_id in funding_ids:
                funding = data.funding(funding_id, price.index)
                prior = funding.shift(1).rolling(720, min_periods=720)
                tail = funding.le(prior.quantile(th['tail_pct'] / 100)) | funding.ge(prior.quantile(1 - th['tail_pct'] / 100))
                baseline = th['crypto_baseline']
                qualifying = tail & (funding - baseline).abs().ge(th['baseline_multiple'] * abs(baseline))
                persistent = qualifying.rolling(int(th['persistence_h']) + 1).sum().eq(th['persistence_h'] + 1)
                daily_moves = pd.concat([(price.shift(24 * d) / price.shift(24 * (d + 1)) - 1).abs()
                                         for d in range(1, 31)], axis=1)
                stall = (price / price.shift(24) - 1).abs().lt(daily_moves.median(axis=1)) & daily_moves.notna().all(axis=1)
                emit(rows, data, iid, complete & persistent & oi.gt(oi.shift(6)) & stall & data.member(funding_id, price.index),
                     -np.sign(funding), start, end, details | {'funding_source': funding_id},
                     eligible=complete & prior.count().eq(720) & daily_moves.notna().all(axis=1))
        else:
            age = data.listing_age(iid, price.index)
            mask = complete & (100 * (oi / oi.shift(24) - 1)).ge(th['oi_rise_pct'])
            mask &= (100 * (price / price.shift(24) - 1)).abs().le(th['price_change_pct'])
            mask &= age >= pd.Timedelta(days=th['minimum_listing_days'])
            emit(rows, data, iid, mask, 1, start, end, details,
                 eligible=complete & (age >= pd.Timedelta(days=th['minimum_listing_days'])))
    if setup_id in ('S2', 'S3'):
        rows.extend(_hip3(data, start, end, spec))
    limitations = []
    if setup_id == 'S3' and data.instruments.listed_at.isna().any():
        limitations.append('S3 listing age uses listed_at or the earliest point-in-time stored candle, snapshot or funding observation as a lower bound; bounds under 30 days are excluded.')
    return result(rows, limitations, data)


def _hip3(data, start, end, spec):
    rows = []
    th = {k: v.value for k, v in spec.trigger.thresholds.items()}
    start = max(utc(start), utc('2026-12-07'))
    for iid, instrument in data.instruments.iterrows():
        if instrument.venue != 'hl' or instrument.dex in (None, '', 'main'):
            continue
        price = grid(data.series('market_snapshots', iid, 'mark_px', frequency='5min'), '5min')
        if price.empty:
            continue
        oi = data.series('market_snapshots', iid, 'oi_usd', frequency='5min').reindex(price.index)
        complete = price.notna().rolling(8641).sum().eq(8641) & oi.notna().rolling(8641).sum().eq(8641)
        if spec.id == 'S2':
            rate = data.series('market_snapshots', iid, 'funding_rate', frequency='5min').reindex(price.index)
            interval = data.series('market_snapshots', iid, 'funding_interval_h', frequency='5min').reindex(price.index)
            rate = rate / interval.where(interval.gt(0))
            prior = rate.shift(1).rolling(8640)
            tail = rate.le(prior.quantile(.05)) | rate.ge(prior.quantile(.95))
            baseline = th['hip3_baseline']
            tail &= (rate - baseline).abs().ge(th['baseline_multiple'] * baseline)
            persistent = tail.rolling(73).sum().eq(73)
            moves = pd.concat([(price.shift(288 * d) / price.shift(288 * (d + 1)) - 1).abs()
                               for d in range(1, 31)], axis=1)
            mask = complete & persistent & oi.gt(oi.shift(72))
            mask &= (price / price.shift(288) - 1).abs().lt(moves.median(axis=1)) & moves.notna().all(axis=1)
            direction = -np.sign(rate)
        else:
            age = data.listing_age(iid, price.index)
            mask = complete & (100 * (oi / oi.shift(288) - 1)).ge(th['oi_rise_pct'])
            mask &= (100 * (price / price.shift(288) - 1)).abs().le(th['price_change_pct'])
            mask &= age >= pd.Timedelta(days=th['minimum_listing_days'])
            complete &= age >= pd.Timedelta(days=th['minimum_listing_days'])
            direction = 1
        emit(rows, data, iid, mask, direction, start, end,
             {'spec': 'hip3', 'mode': 'forward', 'version': '5min', 'oi_source': iid, 'price_source': iid}, eligible=complete)
    return rows


def triggers_S1(conn, start, end, now):
    return _crypto(conn, start, end, now, 'S1')


def triggers_S2(conn, start, end, now):
    return _crypto(conn, start, end, now, 'S2')


def triggers_S3(conn, start, end, now):
    return _crypto(conn, start, end, now, 'S3')


def cash_rows(conn, now):
    frame = conn.execute('SELECT * FROM cash_reference WHERE date < ?', [utc(now).date()]).df()
    if not frame.empty:
        # Registered historical daily publication assumption, not oracle substitution.
        frame['available'] = pd.to_datetime(frame.date, utc=True) + pd.Timedelta('1D')
        frame = frame[frame.available <= utc(now)]
    return frame


def triggers_S4(conn, start, end, now):
    data, rows, cash = Data(conn, now), [], cash_rows(conn, now)
    threshold = registration('S4').trigger.thresholds['minimum_gap_pct'].value
    if cash.empty:
        return result()
    for iid, instrument in data.instruments.iterrows():
        if instrument.venue != 'hl' or instrument.asset_class != 'equity' or instrument.session_calendar != 'NYSE':
            continue
        if pd.isna(instrument.listed_at) or instrument.underlying in ETF_UNDERLYINGS:
            continue
        price = data.price(iid)
        if price.empty:
            continue
        dates = pd.date_range(max(utc(start), price.index.min()).date(), min(utc(end), data.now).date(), freq='W-MON')
        for day in dates:
            t = pd.Timestamp(str(day.date()) + ' 09:00', tz='America/New_York').tz_convert('UTC')
            if t < instrument.listed_at:
                continue
            if not cash_open(t + pd.Timedelta('1h')):
                continue
            friday = (day - pd.Timedelta('3D')).date()
            if not cash_open(pd.Timestamp(str(friday) + ' 12:00', tz='America/New_York')):
                continue
            ref = cash[(cash.underlying == instrument.underlying) & (cash.date.dt.date == friday) & (cash.available <= t)]
            p = price.loc[(price.index <= t) & (price.index > t - pd.Timedelta('1h'))].dropna()
            if ref.empty or p.empty:
                continue
            gap = p.iloc[-1] / ref.iloc[-1].close - 1
            emit(rows, data, iid, pd.Series(abs(gap) * 100 >= threshold, index=[t]), np.sign(gap), start, end,
                 {'spec': 'primary', 'mode': 'historical', 'friday_close': float(ref.iloc[-1].close),
                  'underlying': instrument.underlying, 'monday': str(day.date()), 'gap': gap,
                  'score': 'cash-direction prediction, not an executable entry return'},
                 eligible=pd.Series(True, index=[t]))
    return result(rows, ['S4 excludes ETFs and unknown listing dates as registered.'], data)


def triggers_S5(conn, start, end, now):
    data, rows = Data(conn, now), []
    for iid, instrument in data.instruments.iterrows():
        if instrument.venue != 'hl' or instrument.asset_class not in ('equity', 'index') or instrument.session_calendar != 'NYSE':
            continue
        for version in ('hourly', '5min'):
            if version == 'hourly':
                frame = data.rows('funding', iid)
                if frame.empty:
                    continue
                frame = frame[frame.kind.eq('settled')].sort_values('available')
                series = frame.set_index('available').premium
            else:
                mark = data.series('market_snapshots', iid, 'mark_px', frequency='5min')
                oracle = data.series('market_snapshots', iid, 'oracle_px', frequency='5min')
                series = mark / oracle.where(oracle.gt(0)) - 1
            series = series.dropna()
            series = series[[cash_open(t) for t in series.index]]
            if series.empty:
                continue
            th = registration('S5').trigger.thresholds
            lookback = pd.Timedelta(days=th['lookback_days'].value)
            band = series.rolling(lookback, closed='left').quantile(th['percentile'].value / 100)
            # A session with missing samples does not count toward the 20-session gate.
            completed = []
            cadence = '1h' if version == 'hourly' else '5min'
            local_days = series.index.tz_convert('America/New_York').normalize()
            for day, observations in series.groupby(local_days):
                expected = pd.date_range(day, day + pd.DateOffset(days=1), freq=cadence, inclusive='left').tz_convert('UTC')
                expected = expected[[cash_open(t) for t in expected]]
                if len(expected) and expected.isin(observations.index).all():
                    completed.append(day)
            eligible = pd.Series(False, index=series.index)
            for t in series.index:
                local_day = t.tz_convert('America/New_York').normalize()
                count = sum(t - lookback <= day < local_day for day in completed)
                eligible.loc[t] = count >= 20 and t - series.index.min() >= lookback
            mask = eligible & series.gt(band) & series.gt(0)
            lower = max(utc(start), utc('2026-12-07')) if version == '5min' else start
            emit(rows, data, iid, mask, 1, lower, end,
                 {'spec': version, 'mode': 'forward' if version == '5min' else 'historical', 'version': version,
                  'source': 'fundingHistory premium' if version == 'hourly' else 'mark/oracle'}, eligible=eligible)
    return result(rows, data=data)


def triggers_S6(conn, start, end, now):
    data, rows = Data(conn, now), []
    hours = registration('S6').trigger.thresholds['carry_hours'].value
    for iid, instrument in data.instruments.iterrows():
        if instrument.venue != 'hl' or not instrument.asset_class.startswith('crypto'):
            continue
        matches = data.instruments[(data.instruments.base == instrument.base) & (data.instruments.venue == 'binance')]
        for other in matches.index:
            frame = data.rows('funding', iid)
            if frame.empty:
                continue
            times = pd.date_range(frame.available.min().ceil('h'), data.now.floor('h'), freq='h')
            gap = data.funding(iid, times) - data.funding(other, times)
            cost = data.cost(iid) + data.cost(other)
            emit(rows, data, iid, gap.abs().mul(hours * 10000).gt(cost) & data.member(other, times), np.sign(gap), start, end,
                 {'spec': 'primary', 'mode': 'historical', 'other': other, 'cost_bp': cost,
                  'direction': 'positive means short HL and long Binance'},
                 eligible=gap.notna() & data.member(other, times))
    return result(rows, data=data)


def triggers_S7(conn, start, end, now, *, cohort='followed'):
    tables = {r[0] for r in conn.execute('SHOW TABLES').fetchall()}
    if not {'wallet_scores', 'prints'} <= tables or any(
        not conn.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone() for table in ('wallet_scores', 'prints')
    ):
        return result(limitations=['insufficient data: wallet tables not available'])
    data, rows = Data(conn, now), []
    scores = conn.execute('SELECT * FROM wallet_scores WHERE covered_to < ? AND date <= ?',
                          [utc(now), utc(now).date()]).df()
    prints = conn.execute('SELECT * FROM prints WHERE first_seen_at <= ? AND last_fill_ts <= ?',
                          [utc(now), utc(now)]).df()
    if scores.empty or prints.empty:
        return result(limitations=['insufficient data: wallet tables not available'])
    rank_column = next((c for c in ('scored_at', 'computed_at', 'ingested_at', 'as_of') if c in scores), None)
    if rank_column is None:
        return result(limitations=['insufficient data: wallet rank availability is not recorded'])
    scores['rank_at'] = pd.to_datetime(scores[rank_column], utc=True)
    scores = scores[scores.rank_at.notna() & scores.rank_at.le(utc(now))]
    # Mutable print totals lack a first-seen vintage. Use only completed observations.
    limitations = ['Print totals are usable only when last_fill_ts <= first_seen_at; later accumulated prints excluded. Flips require recorded opened_notional_usd; otherwise excluded.']
    if 'opened_notional_usd' in prints:
        flips = prints.label.eq('flip') & prints.opened_notional_usd.gt(0)
        prints.loc[flips, 'notional_usd'] = prints.loc[flips, 'opened_notional_usd']
        prints.loc[flips, 'label'] = 'open'
    prints = prints[prints.last_fill_ts.le(prints.first_seen_at) & prints.label.isin(['open', 'add'])]
    for iid, group in prints.groupby('instrument'):
        if iid not in data.instruments.index:
            continue
        segment = 'crypto' if data.instruments.loc[iid, 'asset_class'].startswith('crypto') else 'equity_macro'
        spec = next(s for s in registration('S7').segments if s.name == segment)
        ranks = scores[scores.segment.eq(segment)].copy()
        ranks = ranks[ranks.covered_to.le(ranks.rank_at)]
        for t in sorted(group.first_seen_at.unique()):
            known = ranks[(ranks.rank_at < t) & (ranks.date.dt.date <= t.date())]
            # A later ranking is a complete cohort snapshot. Do not carry wallets
            # omitted from that snapshot forward from an older followed set.
            known = known[known.date.eq(known.date.max())]
            known = known.sort_values('rank_at').drop_duplicates('address', keep='last')
            known = known[known[cohort].eq(True) & (known.covered_from <= known.covered_to - pd.Timedelta('30D'))]
            window = group[(group.first_seen_at > t - pd.Timedelta('4h')) & (group.first_seen_at <= t)]
            window = window.merge(known[['address', 'rank_at']], on='address')
            window = window[window.first_seen_at > window.rank_at]
            signed = window.notional_usd * window.side.map({'B': 1, 'buy': 1, 'long': 1, 'A': -1, 'sell': -1, 'short': -1})
            net = signed.groupby(window.address).sum()
            direction = np.sign(net.sum())
            qualifies = abs(net.sum()) >= spec.threshold_usd and (np.sign(net) == direction).sum() >= spec.k_wallets
            emit(rows, data, iid, pd.Series(qualifies, index=[t]), direction, max(utc(start), utc(spec.test_period.start)), end,
                 {'spec': segment, 'mode': 'forward', 'version': '5min', 'first_seen_at': str(t), 'cohort': cohort})
    return result(rows, limitations, data)


def wallet_persistence(conn, now):
    """Exact weekly/monthly top-50 overlaps; missing ranking days stay missing."""
    tables = {r[0] for r in conn.execute('SHOW TABLES').fetchall()}
    if 'wallet_scores' not in tables:
        return {'limitations': ['insufficient data: wallet tables not available'], 'segments': {}}
    scores = conn.execute('SELECT * FROM wallet_scores WHERE date <= ? AND covered_to <= ?',
                          [utc(now).date(), utc(now)]).df()
    rank_column = next((c for c in ('scored_at', 'computed_at', 'ingested_at', 'as_of') if c in scores), None)
    if scores.empty or rank_column is None:
        return {'limitations': ['insufficient data: wallet rank availability is not recorded'], 'segments': {}}
    scores = scores[pd.to_datetime(scores[rank_column], utc=True).le(utc(now))]
    segments = {}
    for segment, group in scores.groupby('segment'):
        top = group[group.quality_rank.between(1, 50)]
        cohorts = {date: set(rows.address) for date, rows in top.groupby('date')}
        overlaps = {}
        for days in (7, 30):
            overlaps[str(days) + 'd'] = [
                {'rank_date': str(day.date()), 'comparison_date': str((day + pd.Timedelta(days=days)).date()),
                 'top_count': len(addresses),
                 'retained_share': len(addresses & cohorts[day + pd.Timedelta(days=days)]) / len(addresses)}
                for day, addresses in cohorts.items() if day + pd.Timedelta(days=days) in cohorts]
        segments[segment] = {'top_50_persistence': overlaps, 'wallet_coverage': [
            {'address': address, 'covered_from': str(rows.covered_from.min()),
             'covered_to': str(rows.covered_to.max())} for address, rows in group.groupby('address')]}
    return {'source': 'wallet_scores quality_rank, recorded availability and covered span',
            'as_of': str(utc(now)), 'segments': segments}


def triggers_S8(conn, start, end, now):
    data, rows = Data(conn, now), []
    for iid, instrument in data.instruments.iterrows():
        if instrument.venue != 'hl' or instrument.asset_class == 'unclassified':
            continue
        frame = data.rows('market_snapshots', iid)
        if frame.empty:
            continue
        frame = frame.set_index('available')
        premium = frame.mark_px / frame.oracle_px.where(frame.oracle_px.gt(0)) - 1
        mask = (frame.at_oi_cap.eq(True) & premium.mul(10000).ge(
            registration('S8').trigger.thresholds['premium_bp'].value)).fillna(False).astype(bool)
        if instrument.dex not in (None, '', 'main'):
            # Same rule as before, but the calendar is only consulted for rows that triggered.
            flags = mask.to_numpy().copy()
            for i in np.flatnonzero(flags):
                flags[i] = instrument.session_calendar == 'NYSE' and cash_open(mask.index[i])
            mask &= pd.Series(flags, index=mask.index)
        emit(rows, data, iid, mask, 1, max(utc(start), utc('2026-12-07')), end,
             {'spec': 'primary', 'mode': 'forward', 'version': '5min'},
             eligible=premium.notna() & frame.at_oi_cap.notna())
    return result(rows, data=data)
