#!/usr/bin/env bash
# backup watchdog (10-min "DEV WATCH watchdog" routine). logic in ensure.py: restarts a dead supervisor,
# kills a hung watchd, keeps the dashboard supervisor up, prints undelivered alerts once.
# respects run/watch.stopped and dashboard/stopped. records a 'watchdog' job_run.
cd /workspace/desk || exit 1
# routine prompt: bash ensure.sh --trigger routine --routine-id dev-watch-watchdog   (default --trigger manual)
exec python3 ensure.py "$@"
