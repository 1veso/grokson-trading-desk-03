#!/usr/bin/env bash
# deskctl.sh status|start|stop [watch|dash|all]     (default: all)
#   watch = watchsup.py + watchd.py (monitoring)     dash = dashboard/dashsup.py + server.py (read-only UI)
# stop writes an intentional-stop marker so neither the supervisors nor the watchdog routine restart it;
# start clears it. after a box restart only the server-side watchdog routine (dev-watch-watchdog, ensure.sh every 10 min)
# can bring processes back, IF it fires and the box is awake; that is declared, not guaranteed (see RUNBOOK limitations).
# 'status' exit code = watcher/dashboard health only; entries/paid research/trial are reported in the text, not the code.
cd /workspace/desk || exit 1
cmd="${1:-status}"; what="${2:-all}"
case "$what" in watch|dash|all) ;; *) echo "usage: $0 status|start|stop [watch|dash|all]"; exit 2;; esac
w() { [ "$what" = all ] || [ "$what" = watch ]; }
d() { [ "$what" = all ] || [ "$what" = dash ]; }
rc=0
case "$cmd" in
  status)
    if w; then bash status.sh; r=$?; [ -f run/watch.stopped ] && echo "watch: INTENTIONALLY STOPPED since $(date -d @"$(cat run/watch.stopped)" '+%F %T %Z')"; [ $r -ne 0 ] && rc=$r; fi
    if d; then
      if [ -f dashboard/stopped ]; then echo "dash: INTENTIONALLY STOPPED since $(date -d @"$(cat dashboard/stopped)" '+%F %T %Z')"; rc=${rc:-0}; [ $rc -eq 0 ] && rc=5
      elif curl -fsS -m 3 http://127.0.0.1:8788/api/ping >/dev/null 2>&1; then
        echo "dash: ok http://127.0.0.1:8788 (supervisor pid $(cat dashboard/dashsup.pid 2>/dev/null || echo '?'))"
      else echo "dash: DOWN (no answer on 127.0.0.1:8788 within 3s)"; [ $rc -eq 0 ] && rc=5; fi
    fi ;;
  start) w && { bash start.sh || rc=$?; }; d && { bash dashboard/start.sh || rc=$?; } ;;
  stop)  d && { bash dashboard/stop.sh || rc=$?; }; w && { bash stop.sh || rc=$?; } ;;
  *) echo "usage: $0 status|start|stop [watch|dash|all]"; exit 2 ;;
esac
exit $rc
