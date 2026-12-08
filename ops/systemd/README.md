# systemd user units

Every unit runs from `/home/kk/code/crypto-dashboard`, using its `.venv/bin/cdash`
and `CDASH_DATA=/home/kk/data/crypto-dashboard`. Linger is enabled, so they run
without a login session.

| Unit | When | Work |
|---|---|---|
| `cdash-web` | Always on | `cdash serve` on 100.91.17.94:8501 (waits up to 60 s for Tailscale; restarts on exit) |
| `cdash-wallet-stream` | Always on | `cdash wallets stream`: public Hyperliquid trades into `wallet_activity` |
| `cdash-tick` | Every 5 min at :30 s | Hyperliquid snapshots, follow ranked wallets, publish a serving generation (4-min limit) |
| `cdash-collect` | Hourly at :22 UTC | Binance, Bybit, Coinalyze, Deribit; hourly wallet sweep (15-min limit) |
| `cdash-setups` | Hourly at :35 UTC | Log and grade setup alerts |
| `cdash-daily` | 00:20 UTC | Options chain, Hyperliquid leaderboard, reference universe |
| `cdash-wallets-score` | 00:40 UTC | `cdash wallets rank`: screen candidates (up to 20 min), rank, pick followed wallets |
| `cdash-backup` | 03:30 UTC | Verify DuckDB and SQLite backups, keep the newest seven |
| `cdash-brief` | 08:00 Singapore | Daily brief through `claude -p` |
| `cdash-weekly` | Sunday 15:00 Singapore | Grade alerts, rebuild the universe, weekly review |
| `cdash-compact` | Day 1, 04:30 UTC | Retention and DuckDB space reclaim |

Tick accepts exit 0 (complete), 3 (partial) and 75 (busy, lock held). Check job
status and logs even when systemd reports success. Keys never go in unit files:
entry points load `~/.config/crypto-dashboard/secrets.env` themselves.

## Install or update

After changing a unit file:

```sh
cp ops/systemd/cdash-* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now cdash-web.service cdash-wallet-stream.service \
  cdash-{tick,collect,setups,daily,wallets-score,backup,brief,weekly,compact}.timer
```

After changing web code: `systemctl --user restart cdash-web`.

## Check

```sh
systemctl --user list-timers 'cdash-*'
journalctl --user -u cdash-tick -u cdash-collect --since today
.venv/bin/python tools/check_pages.py http://100.91.17.94:8501
```
