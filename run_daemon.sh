#!/usr/bin/env bash
# Optional process supervisor if you are not using systemd.
# Default paths assume Raspberry Pi OS with the bot in /home/pi/hyperliquid-bot.
set -u

BOT_DIR="${BOT_DIR:-/home/pi/hyperliquid-bot}"
cd "$BOT_DIR"
LOG_FILE="$BOT_DIR/bot.log"
STATE_FILE="$BOT_DIR/state.json"
PID_FILE="$BOT_DIR/bot.pid"
CHILD_PID_FILE="$BOT_DIR/bot_worker.pid"
MAX_STALE_SECONDS=180
PYTHON="${PYTHON:-/usr/bin/python3}"
if [ -x "$BOT_DIR/.venv/bin/python" ]; then
  PYTHON="$BOT_DIR/.venv/bin/python"
fi

if [ -f "$PID_FILE" ]; then
  OLD_PID=$(cat "$PID_FILE" 2>/dev/null || true)
  if [ -n "$OLD_PID" ] && kill -0 "$OLD_PID" 2>/dev/null; then
    echo "Daemon already running with PID $OLD_PID"
    exit 0
  fi
fi

echo $$ > "$PID_FILE"
CHILD_PID=""

cleanup() {
  if [ -n "$CHILD_PID" ] && kill -0 "$CHILD_PID" 2>/dev/null; then
    kill -TERM "$CHILD_PID" 2>/dev/null || true
  fi
  rm -f "$PID_FILE" "$CHILD_PID_FILE"
  exit 0
}
trap cleanup SIGINT SIGTERM

while true; do
  echo "$(date -Iseconds) [SUPERVISOR] Starting bot.py --loop" >> "$LOG_FILE"
  "$PYTHON" "$BOT_DIR/bot.py" --loop >> "$BOT_DIR/daemon_stdout.log" 2>&1 &
  CHILD_PID=$!
  echo "$CHILD_PID" > "$CHILD_PID_FILE"
  echo "$(date -Iseconds) [SUPERVISOR] Spawned bot.py worker PID $CHILD_PID" >> "$LOG_FILE"

  while kill -0 "$CHILD_PID" 2>/dev/null; do
    sleep 30
    if ! kill -0 "$CHILD_PID" 2>/dev/null; then
      break
    fi

    NOW_TS=$(date +%s)
    STATE_MTIME=$(stat -c %Y "$STATE_FILE" 2>/dev/null || echo "$NOW_TS")
    LOG_MTIME=$(stat -c %Y "$LOG_FILE" 2>/dev/null || echo "$NOW_TS")
    LATEST_MTIME=$STATE_MTIME
    if [ "$LOG_MTIME" -gt "$LATEST_MTIME" ]; then
      LATEST_MTIME=$LOG_MTIME
    fi
    AGE=$((NOW_TS - LATEST_MTIME))

    if [ "$AGE" -gt "$MAX_STALE_SECONDS" ]; then
      echo "$(date -Iseconds) [SUPERVISOR] WATCHDOG: state.json/bot.log stale for ${AGE}s (>${MAX_STALE_SECONDS}s). Killing hung worker PID $CHILD_PID with SIGKILL..." >> "$LOG_FILE"
      kill -9 "$CHILD_PID" 2>/dev/null || true
      wait "$CHILD_PID" 2>/dev/null || true
      break
    fi
  done

  wait "$CHILD_PID" 2>/dev/null
  EXIT_CODE=$?
  echo "$(date -Iseconds) [SUPERVISOR] bot.py (PID $CHILD_PID) exited with code $EXIT_CODE; restarting in 5s..." >> "$LOG_FILE"
  sleep 5
done
