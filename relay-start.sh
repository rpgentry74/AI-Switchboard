#!/bin/bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
VENV_ACTIVATE="$BASE_DIR/.venv/bin/activate"
SERVER_SCRIPT="$BASE_DIR/relay_server.py"
PID_FILE="$BASE_DIR/relay_server.pid"
LOG_FILE="$BASE_DIR/relay_server.log"
URL="http://127.0.0.1:8765"
OPEN_BROWSER=1
CLEAN=0

for arg in "$@"; do
  case "$arg" in
    --no-browser) OPEN_BROWSER=0 ;;
    --clean) CLEAN=1 ;;
    *)
      echo "Usage: $0 [--no-browser] [--clean]" >&2
      exit 1
      ;;
  esac
done

fail() {
  echo "Error: $1" >&2
  if [ -t 0 ]; then
    read -r -p "Press Enter to close."
  fi
  exit 1
}

cd "$BASE_DIR" || fail "Couldn't enter $BASE_DIR"
[ -f "$SERVER_SCRIPT" ] || fail "Couldn't find $SERVER_SCRIPT"
[ -f "$VENV_ACTIVATE" ] || fail "Couldn't find $VENV_ACTIVATE"

# shellcheck disable=SC1090
source "$VENV_ACTIVATE"
python3 -c "import patchright" 2>/dev/null || fail "Patchright isn't installed in $BASE_DIR/.venv"
echo "Using $(command -v python3) in $PWD"

# Stop any previous server cleanly using its PID file first.
if [ -f "$PID_FILE" ]; then
  OLD_PID="$(tr -d '[:space:]' < "$PID_FILE" || true)"
  if [[ "$OLD_PID" =~ ^[0-9]+$ ]] && kill -0 "$OLD_PID" 2>/dev/null; then
    if ps -p "$OLD_PID" -o args= 2>/dev/null | grep -q "relay_server\.py"; then
      kill "$OLD_PID" 2>/dev/null || true
    fi
  fi
fi
pkill -f "python.*relay_server\.py" 2>/dev/null || true
for _ in {1..10}; do
  if ! pgrep -f "python.*relay_server\.py" >/dev/null 2>&1; then
    break
  fi
  sleep 0.5
done

if [ "$CLEAN" -eq 1 ]; then
  echo "Cleaning up lingering relay and dedicated Chrome instances..."
  pkill -TERM -f "relay_engine\.py|relay_test\.py|browser_worker\.py" 2>/dev/null || true
  pkill -TERM -f "browser_profiles/chrome" 2>/dev/null || true
  for _ in {1..10}; do
    if ! pgrep -f "relay_engine\.py|relay_test\.py|browser_worker\.py|browser_profiles/chrome" >/dev/null 2>&1; then
      break
    fi
    sleep 0.5
  done
  pkill -KILL -f "relay_engine\.py|relay_test\.py|browser_worker\.py" 2>/dev/null || true
  pkill -KILL -f "browser_profiles/chrome" 2>/dev/null || true
elif pgrep -f "relay_engine\.py|relay_test\.py|browser_worker\.py" >/dev/null 2>&1; then
  echo "Note: another relay run is still active (use --clean or 'Clean up instances' in the UI to stop it)."
fi

if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:9222/json/version', timeout=1)" >/dev/null 2>&1; then
  echo "Dedicated Chrome on port 9222: running"
else
  echo "Dedicated Chrome on port 9222: not detected (using Launch Chrome mode or start Chrome first)"
fi

if [ "$OPEN_BROWSER" -eq 1 ]; then
  (
    for _ in {1..20}; do
      if python3 -c "import urllib.request; urllib.request.urlopen('$URL', timeout=1)" >/dev/null 2>&1; then
        break
      fi
      sleep 0.25
    done
    if command -v firefox >/dev/null 2>&1; then
      setsid firefox "$URL" >/dev/null 2>&1
    else
      setsid xdg-open "$URL" >/dev/null 2>&1
    fi
  ) &
fi

python3 -u "$SERVER_SCRIPT" 2>&1 | tee -a "$LOG_FILE"
