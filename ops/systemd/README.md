# Crypto Dashboard v2 user units

These `cdash-*` units run from `/home/kk/code/crypto-dashboard-v2`, using its
`.venv/bin/cdash` and `CDASH_DATA=/home/kk/data/crypto-dashboard`.

| Service and matching timer | Schedule | Work |
|---|---|---|
| `cdash-tick` | Every five minutes at 30 seconds past, with 5-second accuracy | Collect Hyperliquid market snapshots and publish a serving generation. Wallet and setup hooks arrive in later phases. |
| `cdash-backup` | Daily at 03:30 UTC | Verify DuckDB and SQLite backups and retain the newest seven copies. |
| `cdash-compact` | Day 1 of each month at 04:30 UTC | Apply retention and rewrite DuckDB to reclaim space. |

No v2 timer uses minute 07: tick runs at :00:30, :05:30, :10:30 and so on.
Tick does not catch up missed runs after downtime (`Persistent=false`); backup and
compact do. Tick has a four-minute timeout, lower CPU priority (`Nice=5`), and
accepts exit 0 (complete), 3 (partial) and 75 (busy). Inspect job status and logs
even when systemd reports success. Maintenance jobs accept busy exit 75 and have
no start timeout so database work can finish.

Tick, backup and compact need no secrets. Future CLI entry points that need keys
must call `cdash.settings.load_secrets()` themselves, using process values or
`~/.config/crypto-dashboard/secrets.env`. Do not put keys or `EnvironmentFile`
in units; keys must stay out of unit configuration shown by `systemctl show`.

## Install and enable

Run these commands as the user, from the v2 worktree, when ready to start jobs.
They are operational instructions; building or testing these files does not install them.
Linger is already enabled.

```sh
mkdir -p ~/.config/systemd/user/
cp ops/systemd/cdash-{tick,backup,compact}.{service,timer} ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now cdash-tick.timer cdash-backup.timer cdash-compact.timer
```

## Check schedules and results

```sh
systemctl --user list-timers 'cdash-*'
systemctl --user status cdash-tick.timer cdash-backup.timer cdash-compact.timer
systemctl --user status cdash-tick.service cdash-backup.service cdash-compact.service
journalctl --user -u cdash-tick.service -u cdash-backup.service -u cdash-compact.service --since today
.venv/bin/python -m pytest -q tests_v2/test_units.py
```

An inactive oneshot service between runs is normal. Check its last exit status
and journal, plus the status and backup files under the v2 data root. Restic
coverage still needs operational verification; these units only create local backups.

The existing `crypto-dashboard-*` v1 units are untouched until phase 6 approval.
Do not stop, disable, replace or copy over them. Future v2 web units must use
port 8502 while v1 continues on port 8501.
