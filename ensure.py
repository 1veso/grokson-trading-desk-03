# ensure.py  (run by ensure.sh, the 10-minute "DEV WATCH watchdog" routine)
# backup recovery. the supervisors (watchsup.py, dashboard/dashsup.py) restart their children within
# seconds; this restarts a dead supervisor (e.g. after a box restart) and kills a hung watchd.
# respects intentional stops: run/watch.stopped and dashboard/stopped are never overridden.
# never touches risk halts, thresholds, budget or PAPER. prints only what the routine should relay.
# one job_runs row per run (job 'watchdog'); flock singleton.
import json, os, signal, subprocess, sys, time, urllib.request
HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE); sys.path.insert(0, HERE)
import desk, jobs, ledger, settings

RUN = os.path.join(HERE, settings.get("RUN_DIR"))
DASH = os.path.join(HERE, "dashboard")


def _sh(*args, log=None):
    out = open(log, "ab") if log else subprocess.PIPE
    try:
        r = subprocess.run(["bash", *args], cwd=HERE, stdout=out, stderr=subprocess.STDOUT, timeout=120)
    finally:
        if log:
            out.close()
    return r.returncode, (r.stdout.decode(errors="replace") if not log and r.stdout else "")


def _event(kind, msg, sev):
    with ledger.write() as c:
        ledger.event(c, kind, msg, sev)


def _ping():
    try:
        with urllib.request.urlopen("http://127.0.0.1:8788/api/ping", timeout=3) as r:
            return r.status == 200
    except Exception:
        return False


def _dashsup_alive():
    try:
        p = int(open(os.path.join(DASH, "dashsup.pid")).read())
        return os.readlink(f"/proc/{p}/cwd") == DASH and b"dashsup.py" in open(f"/proc/{p}/cmdline", "rb").read()
    except (OSError, ValueError):
        return False


def watcher():
    if os.path.exists(os.path.join(RUN, "watch.stopped")):
        return "watcher intentionally stopped (stop.sh); not recovering"
    rc = desk._health_rc()
    if rc == 0:
        return "watcher ok"
    print(f"watcher unhealthy (status {rc}), recovering")
    if rc == 2:
        hb = desk._read_json(os.path.join(RUN, "heartbeat.json")) or {}
        pid = desk._alive()
        if pid and time.time() - (hb.get("alive_at") or 0) > settings.get("HEARTBEAT_STALE_SEC"):
            # The continuously running supervisor owns hang diagnosis. A routine
            # has no poll-continuity history and must not bypass its resume guard.
            if desk.supervisor()["alive"]:
                return "watcher stale; supervisor assessing continuous runtime (entries blocked)"
            # Missing supervisor is recovered below; it adopts the child and
            # establishes observation continuity before deciding to kill it.
        elif pid:
            return "watcher alive but its sources are failing (entries blocked); not restarting"
    if desk._health_rc() != 0:
        _, out = _sh("start.sh")
        rc2 = desk._health_rc()
        _event("watchdog_recovery", f"watchdog started the watcher supervisor (status was {rc}, now {rc2})",
               "warn" if rc2 else "info")
        print(out.strip().splitlines()[-1] if out.strip() else f"status now {rc2}")
        return f"watcher recovered from status {rc} -> {rc2}"
    return f"watcher recovered by its supervisor (status was {rc})"


def dashboard():
    if os.path.exists(os.path.join(DASH, "stopped")):
        return "dashboard intentionally stopped; not recovering"
    if _ping() and _dashsup_alive():
        return "dashboard ok"
    rc, _ = _sh(os.path.join("dashboard", "start.sh"), log=os.path.join(DASH, "dashboard.log"))
    _event("dashboard_recovery", f"watchdog (re)started the dashboard supervisor (rc {rc})", "info")
    return f"dashboard restarted rc={rc}"


def free_sources():
    """free providers only (never xAI): re-probe the ones whose last recorded check is not fresh, so the
    unpaid-readiness view rests on current evidence. at most one GET per provider per staleness window
    (30-60 min); a provider in Retry-After backoff is not called."""
    import srchealth
    out = []
    for p in ("rugcheck", "dexscreener", "jupiter"):
        st = srchealth.state(p)["state"]
        if st == srchealth.HEALTHY:
            continue
        ok, err = srchealth.probe(p, context="watchdog")
        out.append(f"{p} {'ok' if ok else 'FAILED: ' + str(err)[:80]}")
    return "free sources " + (", ".join(out) if out else "fresh")


def run():
    parts = [watcher()]
    try:
        parts.append(free_sources())
    except Exception as e:                # a probe problem never stops recovery
        parts.append(f"free-source probe error {type(e).__name__}")
    desk.alerts()
    parts.append(dashboard())
    return "; ".join(parts)


if __name__ == "__main__":
    a = jobs.cli()
    sys.exit(jobs.main("watchdog", run, trigger=a.trigger, routine_id=a.routine_id))
