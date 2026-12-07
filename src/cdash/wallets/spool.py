"""Ingest immutable batches in the caller's transaction; delete only after commit."""

import pandas as pd


def ingest(conn, paths, now, run_id):
    completed = []
    count = 0
    conn.execute('DELETE FROM wallet_seen')
    for path in sorted(paths.wallet_trades.glob('*.parquet')):
        if path.name.startswith('_') or not path.is_file():
            continue
        if conn.execute('SELECT 1 FROM spool_ingested WHERE batch_id=?',
                        [path.stem]).fetchone():
            completed.append(path)
            continue
        frame = pd.read_parquet(path)
        required = ['ts', 'address', 'instrument_id', 'side', 'notional_usd', 'trades']
        if list(frame.columns) != required or frame[required].isna().any().any():
            raise ValueError('Invalid wallet spool schema or null values')
        frame['ts'] = pd.to_datetime(frame.ts, utc=True)
        if (not frame.side.isin(['buy', 'sell']).all()
                or not frame.instrument_id.str.startswith('hl:').all()
                or (frame.notional_usd < 0).any()
                or (frame.trades < 0).any()):
            raise ValueError('Invalid wallet spool values')
        conn.register('wallet_batch', frame)
        try:
            conn.execute("""
                INSERT INTO wallet_activity
                    (date, address, instrument_id, notional_usd, trades,
                     buy_notional_usd, sell_notional_usd, first_ts, last_ts)
                SELECT CAST(ts AT TIME ZONE 'UTC' AS DATE), address, instrument_id,
                       sum(notional_usd), sum(trades),
                       sum(CASE WHEN side='buy' THEN notional_usd ELSE 0 END),
                       sum(CASE WHEN side='sell' THEN notional_usd ELSE 0 END), min(ts), max(ts)
                FROM wallet_batch GROUP BY 1,2,3
                ON CONFLICT (date, address, instrument_id) DO UPDATE SET
                    writer='cdash',
                    notional_usd=wallet_activity.notional_usd+excluded.notional_usd,
                    trades=wallet_activity.trades+excluded.trades,
                    buy_notional_usd=wallet_activity.buy_notional_usd+excluded.buy_notional_usd,
                    sell_notional_usd=wallet_activity.sell_notional_usd+excluded.sell_notional_usd,
                    first_ts=least(wallet_activity.first_ts, excluded.first_ts),
                    last_ts=greatest(wallet_activity.last_ts, excluded.last_ts)
            """)
            conn.execute("""
                INSERT INTO wallets (address, first_seen_at, last_seen_at, discovery_source)
                SELECT address, min(ts), max(ts), 'stream' FROM wallet_batch GROUP BY address
                ON CONFLICT (address) DO UPDATE SET
                    first_seen_at=least(wallets.first_seen_at, excluded.first_seen_at),
                    last_seen_at=greatest(wallets.last_seen_at, excluded.last_seen_at)
            """)
            conn.execute("""
                INSERT INTO wallet_seen
                SELECT address, max(ts) FROM wallet_batch GROUP BY address
                ON CONFLICT (address) DO UPDATE SET
                    last_trade_ts=greatest(wallet_seen.last_trade_ts, excluded.last_trade_ts)
            """)
            conn.execute('INSERT INTO spool_ingested VALUES (?, ?, ?)', [path.stem, now, run_id])
        finally:
            conn.unregister('wallet_batch')
        completed.append(path)
        count += len(frame)
    return completed, count


def delete_committed(paths):
    for path in paths:
        path.unlink(missing_ok=True)
