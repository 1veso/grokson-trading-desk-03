#!/usr/bin/env bash
# start the supervisor (which runs and restarts watchd). both are flock singletons.
# clears the intentional-stop marker run/watch.stopped, so the watchdog routine may recover it again.
cd /workspace/desk || exit 1
mkdir -p run
if [ -f run/watch.stopped ]; then
  rm -f run/watch.stopped
  python3 -c 'import ledger
with ledger.write() as c: ledger.event(c, "manual_start", "watcher started by hand (start.sh); intentional-stop marker cleared", "info")' 2>/dev/null
fi
if bash status.sh >/dev/null 2>&1; then echo "already running"; bash status.sh; exit 0; fi
if ! python3 -c 'import desk,sys; sys.exit(0 if desk.supervisor()["alive"] else 1)'; then
  setsid nohup python3 watchsup.py >>run/watchsup.out 2>&1 < /dev/null &
fi
for i in $(seq 1 20); do sleep 0.5; bash status.sh >/dev/null 2>&1 && break; done
bash status.sh
