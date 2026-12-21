#!/usr/bin/env bash
# intentional stop: write run/watch.stopped FIRST (supervisor and watchdog routine will not restart it),
# then stop the supervisor (it stops its watchd cleanly), then any watchd running without it.
# open positions are NOT monitored while stopped; entries are blocked (monitoring_problem). start.sh resumes.
cd /workspace/desk || exit 1
mkdir -p run
date +%s > run/watch.stopped
python3 -c 'import ledger, book
n = len(book.open_positions())
with ledger.write() as c: ledger.event(c, "manual_stop", f"watcher stopped by hand (stop.sh); {n} open positions now UNMONITORED; entries blocked; automatic recovery suspended until start.sh", "warn")' 2>/dev/null
wait_gone() { for i in $(seq 1 35); do kill -0 "$1" 2>/dev/null || return 0; sleep 1; done; return 1; }
is_desk() { [ "$(readlink /proc/$1/cwd 2>/dev/null)" = /workspace/desk ] && tr '\0' ' ' </proc/$1/cmdline | grep -q "$2"; }
if [ -f run/watchsup.pid ]; then
  s=$(cat run/watchsup.pid)
  if is_desk "$s" watchsup.py && kill -TERM "$s" 2>/dev/null; then
    wait_gone "$s" && echo "stopped supervisor $s" || { echo "supervisor $s did not exit after 35s"; exit 1; }
  else rm -f run/watchsup.pid; fi
fi
[ -f run/watchd.pid ] || { echo "watchd not running (no pid file)"; exit 0; }
pid=$(cat run/watchd.pid)
is_desk "$pid" watchd.py && kill -TERM "$pid" 2>/dev/null || { echo "watchd pid $pid not alive"; exit 0; }
wait_gone "$pid" && { echo "stopped watchd $pid"; exit 0; }
echo "pid $pid did not exit after 35s; kill -KILL $pid if needed"; exit 1
