#!/usr/bin/env bash
# exit 0 = watchd running, fresh heartbeat, supervisor running; 1 = watchd not running;
# 2 = watchd heartbeat stale; 4 = watchd fine but supervisor not running (no automatic crash restart)
# the exit code is WATCHER HEALTH ONLY. it does not mean new entries are permitted or paid research is enabled:
# the printed readiness block shows those separately (entries permitted + reason, paid research, trial, routines
# declared vs observed). 'PREPARED — AWAITING XAI' is printed only when every unpaid check passes from recorded evidence.
cd /workspace/desk || exit 1
exec python3 desk.py status
