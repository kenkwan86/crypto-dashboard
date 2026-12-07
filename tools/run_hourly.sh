#!/usr/bin/env bash
# Hourly VPS collector for the crypto-dashboard-collect systemd --user timer.
# Collects every source (the Singapore VPS reaches Binance, Bybit, Deribit,
# Hyperliquid and Coinalyze), prunes write-only leftovers, and records the outcome
# in logs/sync-status.json for the dashboard's staleness warning.
# Data stays local in data/ (git-ignored); nothing is committed or pushed.
#
# Secrets: ~/.config/crypto-dashboard/secrets.env (mode 600, COINALYZE_API_KEY).
# Exit codes: 0 ok, 1 collector failed, 75 another collector/briefing run holds the lock.
set -u
cd "$(dirname "$(readlink -f "$0")")/.." || exit 9
SECRETS="${CRYPTO_DASHBOARD_SECRETS:-$HOME/.config/crypto-dashboard/secrets.env}"
if [ -r "$SECRETS" ]; then
  while IFS= read -r line; do
    case "$line" in ''|'#'*) continue ;; esac
    export "${line%%=*}=${line#*=}"
  done < "$SECRETS"
fi
export DATA_WRITER_TAG="${DATA_WRITER_TAG:-vps}"
PY="$PWD/.venv/bin/python"
[ -x "$PY" ] || exit 9
mkdir -p logs
LOG="$PWD/logs/hourly.log"
STATUS="$PWD/logs/sync-status.json"
# Keep the log bounded: trim to the last 5000 lines once it passes 5 MB.
if [ -f "$LOG" ] && [ "$(stat -c %s "$LOG")" -gt 5242880 ]; then
  tail -n 5000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi
log() { echo "$(date '+%F %T %Z') $*" >> "$LOG"; }

exec 9>"$PWD/logs/.collect.lock"
if ! flock -w 1800 9; then log "busy: lock held for 30 min, skipping"; exit 75; fi

log "=== run start (tag $DATA_WRITER_TAG) ==="
"$PY" -m collectors.hourly "$@" >> "$LOG" 2>&1
RESULT=$?
if [ "$RESULT" -eq 0 ]; then
  "$PY" -m collectors.prune >> "$LOG" 2>&1 || log "prune failed (collection kept)"
fi
# Hyperliquid all-venue snapshots and the daily leaderboard (v2 phase 0). Independent of
# the main collector; a failure is logged and does not change the run's exit code.
"$PY" -m collectors.hl_markets >> "$LOG" 2>&1 || log "hl_markets FAILED"
"$PY" - "$STATUS" "$RESULT" <<'PY'
import json, sys
from datetime import datetime, timezone
path, code = sys.argv[1], int(sys.argv[2])
now = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
try:
    last = json.load(open(path, encoding='utf-8')).get('last_success_utc')
except Exception:
    last = None
body = {'last_attempt_utc': now, 'last_success_utc': now if code == 0 else last,
        'ok': code == 0, 'error': None if code == 0 else f'collector FAILED exit={code}'}
with open(path + '.tmp', 'w', encoding='utf-8') as f:
    json.dump(body, f, indent=2)
import os; os.replace(path + '.tmp', path)
PY
log "=== run exit $RESULT ==="
exit "$RESULT"
