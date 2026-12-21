#!/usr/bin/env bash
set -e
cd /workspace/desk

# Ensure run.py, server.py, and watchdog.py are running (no duplicates)
pgrep -f "python3 /workspace/desk/run.py" >/dev/null || nohup python3 /workspace/desk/run.py >> /workspace/desk/data/run.log 2>&1 &
pgrep -f "python3 /workspace/desk/server.py" >/dev/null || nohup python3 /workspace/desk/server.py >> /workspace/desk/data/server.log 2>&1 &
pgrep -f "python3 /workspace/desk/watchdog.py" >/dev/null || nohup python3 /workspace/desk/watchdog.py >> /workspace/desk/data/watchdog.log 2>&1 &

sleep 1
# Open the live Neon HUD in the box browser
export DISPLAY="${DISPLAY:-:0}"
if command -v chromium >/dev/null 2>&1; then
  nohup chromium --new-window http://127.0.0.1:8788 >/dev/null 2>&1 &
elif command -v google-chrome >/dev/null 2>&1; then
  nohup google-chrome --new-window http://127.0.0.1:8788 >/dev/null 2>&1 &
else
  nohup xdg-open http://127.0.0.1:8788 >/dev/null 2>&1 &
fi
