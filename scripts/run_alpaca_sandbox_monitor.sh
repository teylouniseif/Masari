#!/usr/bin/env bash
set -uo pipefail

REPO_DIR="/home/saif/AI/Masari"
LOG_FILE="$REPO_DIR/logs/alpaca_sandbox_cron.log"
CONFIG="$REPO_DIR/config/v6.json"

cd "$REPO_DIR"
source "$REPO_DIR/.venv/bin/activate"

{
  echo "===== $(date -Iseconds) [monitor] ====="
  python test_alpaca_optionsplay_sandbox_execution.py --monitor --submit --config "$CONFIG"
  rc=$?
  [ "$rc" -ne 0 ] && echo "[monitor] exited with status $rc"
  echo
} >> "$LOG_FILE" 2>&1

# Dead-man's switch (MAS-35): ping with the exit code every run, so both a
# crash and silence (host down) raise an alert. No-op until a URL is set in
# alerting.json or MASARI_HEARTBEAT_URL.
python -c "import sys; from investment_strategies import heartbeat; heartbeat.ping('/' + sys.argv[1])" "${rc:-1}" >> "$LOG_FILE" 2>&1
exit "${rc:-0}"
