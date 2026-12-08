CREATE TABLE wallet_screen (
    address VARCHAR PRIMARY KEY, screened_at TIMESTAMPTZ, window_days DOUBLE,
    fills INTEGER, orders INTEGER, span_days DOUBLE, capped BOOLEAN,
    orders_per_day DOUBLE, taker_share DOUBLE, markets INTEGER, closes INTEGER,
    win_rate DOUBLE, profit_factor DOUBLE, avg_win DOUBLE, avg_loss DOUBLE,
    closed_pnl DOUBLE, style VARCHAR, error VARCHAR
);
