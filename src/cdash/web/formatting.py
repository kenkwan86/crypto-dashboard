"""Shared plain-English cell and Jinja formats. All date labels take an explicit now."""
import math
from decimal import Decimal
from numbers import Real

import pandas as pd
from markupsafe import Markup, escape


def missing(reason='no published observation'):
    return Markup('<span title="not available: {}">—</span>').format(escape(reason))


def unavailable(value):
    return value is None or pd.isna(value) or isinstance(value, Real) and not math.isfinite(value)


def number(value):
    """Readable magnitudes: whole numbers above 1,000, two decimals above 1, four significant below."""
    if unavailable(value):
        return missing()
    if isinstance(value, bool):
        return 'yes' if value else 'no'
    if isinstance(value, Real):
        if not value % 1 or abs(value) >= 1000:
            return f'{value:,.0f}'
        if abs(value) >= 1:
            return f'{value:,.2f}'.rstrip('0').rstrip('.')
        digits = max(4, 4 - Decimal(str(abs(value))).adjusted() - 1)
        return format(round(Decimal(str(value)), digits), 'f').rstrip('0').rstrip('.') or '0'
    return str(value)


VENUES = {'binance': 'Binance', 'bybit': 'Bybit', 'coinalyze': 'Coinalyze'}
BUCKET_NAMES = {'crypto majors': 'Crypto majors', 'crypto alts': 'Crypto alts', 'pre_ipo': 'Pre-IPO', 'fx': 'FX',
                'hl': 'Hyperliquid', 'binance': 'Binance', 'bybit': 'Bybit'}


def market(value):
    """hl:BTC -> BTC; hl:xyz:NVDA -> NVDA · xyz; binance:BTCUSDT -> BTCUSDT · Binance."""
    if not isinstance(value, str) or ':' not in value:
        return value
    parts = value.split(':')
    if parts[0] == 'hl':
        return parts[1] if len(parts) == 2 else f'{parts[2]} · {parts[1]}'
    return f'{":".join(parts[1:])} · {VENUES.get(parts[0], parts[0])}'


def usd(value):
    if unavailable(value):
        return missing()
    sign, value = ('−' if value < 0 else ''), abs(value)
    for scale, suffix in [(1e12, 'T'), (1e9, 'B'), (1e6, 'M'), (1e3, 'k')]:
        if value >= scale:
            decimals = 0 if value / scale >= 100 else 1
            return f'{sign}${value / scale:,.{decimals}f}{suffix}'
    return sign + ('$' + number(value) if 0 < value < .01 else f'${value:,.2f}')


PRICES = {'mark_px', 'oracle_px', 'cash_close', 'close', 'open', 'high', 'low', 'entry', 'average_entry',
          'mark', 'liquidation_price', 'entry_vwap', 'exit_vwap', 'avg_px', 'price', 'prev_day_px'}


def price(value):
    """Prices keep their precision: $46,612; $57.96; $0.003601."""
    if unavailable(value):
        return missing()
    sign, value = ('−' if value < 0 else ''), abs(value)
    if value >= 1000:
        return f'{sign}${value:,.0f}'
    return sign + (f'${value:,.2f}' if value >= 1 else '$' + number(value))


def percent(value):
    return missing() if unavailable(value) else f'{value * 100:+.2f}%'


def funding_bp(value):
    return missing() if unavailable(value) else f'{value * 10000:+.2f} bp'


def timestamp(value, now):
    if unavailable(value):
        return missing('observation time unknown')
    ts = pd.Timestamp(value)
    ts = ts.tz_localize('UTC') if ts.tzinfo is None else ts.tz_convert('UTC')
    return ts.strftime('%H:%M UTC' if ts.date() == pd.Timestamp(now).date() else '%d %b %H:%M UTC')


def cell(value, key, now):
    if unavailable(value):
        return missing()
    if key in {'instrument_id', 'instrument'}:
        return market(value)
    if key == 'segment' and isinstance(value, str):
        return {'crypto': 'Crypto', 'equity_macro': 'Equity and macro'}.get(value, value)
    if key in {'bucket', 'venue'} and isinstance(value, str):
        return BUCKET_NAMES.get(value, value.replace('_', ' ').capitalize())
    if key in {'ts', 'observed_at', 'hour', 'day', 'date', 'cash_date', 'as_of', 'context_ts',
               'covered_from', 'covered_to', 'position_as_of', 'mark_as_of', 'first_seen_at', 'last_fill_ts', 'open_ts', 'close_ts', 'context_as_of', 'funding_observed_at', 'aggregate_observed_at', 'window_start', 'window_end', 'last_session_close', 'start', 'end', 'last_trade_ts',
               'first_fill_ts', 'last_ts', 'first_ts'}:
        return timestamp(value, now)
    if key == 'funding_per_hour' or key.startswith('funding_change_'):
        return funding_bp(value)
    if key in PRICES:
        return price(value)
    if key.endswith('_usd') or key in {'usd', 'account_value', 'pnl', 'realized_pnl', 'unrealized_pnl', 'max_drawdown', 'funding', 'fees', 'change_1h', 'change_24h',
        'pnl_1d', 'pnl_7d', 'pnl_30d', 'pnl_all', 'volume_30d', 'segment_notional_7d',
        'crypto_notional_7d', 'equity_notional_7d'} or key.startswith('oi_delta_'):
        return usd(value)
    if 'oi_change_' in key or key in {'funding_annualised', 'mark_oracle_premium', 'premium',
        'win_rate', 'week_share', 'month_share', 'entry_vs_mark', 'hit_rate', 'mean_return', 'move_since_cash_close', 'price_change_24h', 'ratio', 'cash_premium',
        'roi_30d', 'equity_share'}:
        return percent(value)
    return number(value)


FILTERS = dict(usd=usd, price=price, percent=percent, funding_bp=funding_bp, timestamp=timestamp,
               number=number, market=market, missing=missing, format_cell=cell)
