#!/usr/bin/env bash
# Monthly v1 universe rebuild, serialized with collection and briefing.
set -u
cd "$(dirname "$(readlink -f "$0")")/.." || exit 9
SECRETS="${CRYPTO_DASHBOARD_SECRETS:-$HOME/.config/crypto-dashboard/secrets.env}"
if [ -r "$SECRETS" ]; then
  while IFS= read -r line; do
    case "$line" in ''|'#'*) continue ;; esac
    export "${line%%=*}=${line#*=}"
  done < "$SECRETS"
fi
PY="$PWD/.venv/bin/python"
[ -x "$PY" ] || exit 9
mkdir -p logs
LOG="$PWD/logs/universe.log"
log() { echo "$(date '+%F %T %Z') $*" >> "$LOG"; }
exec 9>"$PWD/logs/.collect.lock"
if ! flock -w 1800 9; then
  log "busy: lock held for 30 min, skipping"
  exit 75
fi
log "=== universe start ==="
# The collector atomically writes logs/universe-status.json, including failures.
"$PY" -m collectors.universe >> "$LOG" 2>&1
RESULT=$?
log "=== universe exit $RESULT ==="
exit "$RESULT"
