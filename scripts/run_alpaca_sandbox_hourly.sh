#!/usr/bin/env bash
set -uo pipefail

REPO_DIR="/home/saif/AI/Masari"
LOG_FILE="$REPO_DIR/logs/alpaca_sandbox_cron.log"
# Live configuration (MAS-23). Change it only at a phase boundary: the
# evaluation window is frozen for 40 trades (HISTORY.md, phase v6).
CONFIG="$REPO_DIR/config/v6.json"

cd "$REPO_DIR"
source "$REPO_DIR/.venv/bin/activate"

{
  echo "===== $(date -Iseconds) ====="
  python test_alpaca_optionsplay_sandbox_execution.py --submit --config "$CONFIG"
  rc=$?
  [ "$rc" -ne 0 ] && echo "[scan] exited with status $rc"
  echo
} >> "$LOG_FILE" 2>&1

# A failing scan alerts through the dead-man's switch (MAS-35); success is
# signalled by the monitor, which runs every 15 minutes.
if [ "${rc:-0}" -ne 0 ]; then
  python -c "import sys; from investment_strategies import heartbeat; heartbeat.ping('/fail', 'scan exited ' + sys.argv[1])" "$rc" >> "$LOG_FILE" 2>&1
fi
exit "${rc:-0}"
