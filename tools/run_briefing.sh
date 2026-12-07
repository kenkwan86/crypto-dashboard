#!/usr/bin/env bash
# Weekly VPS briefing for the crypto-dashboard-briefing systemd --user timer.
# Runs python -m briefing.generate on the local data (headless `claude -p` using
# this machine's Claude Code login, no token needed), then commits only
# briefing/reports/ and pushes it to GitHub so reports stay versioned.
# Exit codes: 0 ok, 1 briefing failed, 2 report saved but git commit/push failed,
# 75 collector held the lock for 30 min.
set -u
cd "$(dirname "$(readlink -f "$0")")/.." || exit 9
export PATH="$HOME/.local/bin:$HOME/.npm-global/bin:/usr/local/bin:/usr/bin:/bin"
PY="$PWD/.venv/bin/python"
[ -x "$PY" ] || exit 9
mkdir -p logs
LOG="$PWD/logs/briefing.log"
log() { echo "$(date '+%F %T %Z') $*" >> "$LOG"; }

# Wait for an hourly collection in progress so the briefing reads a settled data set.
exec 9>"$PWD/logs/.collect.lock"
if ! flock -w 1800 9; then log "busy: lock held for 30 min, skipping"; exit 75; fi

log "=== briefing start ==="
if ! "$PY" -m briefing.generate >> "$LOG" 2>&1; then
  log "=== briefing FAILED ==="
  exit 1
fi

GIT=(git -c user.name=collector-vps -c user.email=collector-vps@users.noreply.github.com)
"${GIT[@]}" add -- briefing/reports/ >> "$LOG" 2>&1
if ! git diff --cached --quiet -- briefing/reports/; then
  "${GIT[@]}" commit -q -m "briefing: weekly report $(date -u +%F)" -- briefing/reports/ >> "$LOG" 2>&1 || { log "git commit failed"; exit 2; }
fi
if ! { "${GIT[@]}" pull -q --rebase origin main && "${GIT[@]}" push -q origin main; } >> "$LOG" 2>&1; then
  git rebase --abort >/dev/null 2>&1
  log "=== report saved locally; git pull/push FAILED ==="
  exit 2
fi
log "=== briefing ok ==="
