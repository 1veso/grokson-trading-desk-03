#!/bin/sh
# Container entrypoint: seed wallets, start server.py + run.py + watchdog.py, forward SIGTERM cleanly.
set -u
cd /workspace/desk
mkdir -p data logs
python3 seed_import.py || echo "seed_import failed (continuing)"
python3 /workspace/desk/server.py   >> data/server.log   2>&1 & SRV=$!
python3 /workspace/desk/run.py      >> data/run.log      2>&1 & RUN=$!
sleep 5
python3 /workspace/desk/watchdog.py >> data/watchdog.log 2>&1 & WD=$!
echo "started server=$SRV run=$RUN watchdog=$WD"
term() {
  echo "SIGTERM: stopping watchdog first, then run.py, then server.py"
  kill -TERM "$WD" 2>/dev/null; wait "$WD" 2>/dev/null
  pkill -TERM -f '/workspace/desk/run.py' 2>/dev/null
  pkill -TERM -f '/workspace/desk/server.py' 2>/dev/null
  i=0; while pgrep -f '/workspace/desk/(run|server).py' >/dev/null && [ $i -lt 20 ]; do sleep 0.5; i=$((i+1)); done
  pkill -KILL -f '/workspace/desk/(run|server).py' 2>/dev/null
  exit 0
}
trap term TERM INT
# Stay alive while watchdog supervises; if watchdog dies, exit so Docker restarts the container.
wait "$WD"; echo "watchdog exited; exiting container for restart"; term
