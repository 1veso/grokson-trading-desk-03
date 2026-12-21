#!/usr/bin/env python3
"""watchdog.py - 60s local supervisor for the PAPER desk (run.py + server.py on :8788).
Single instance via fcntl.flock on data/watchdog.pid. Never touches port 8787, settings.yaml or desk data
(only appends WATCHDOG rows to events and updates watchdog_heartbeat_ts in meta). Never logs secrets.
Usage: watchdog.py [--once]
"""
import fcntl
import os
import signal
import sqlite3
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import defaultdict, deque

DESK = "/workspace/desk"
DATA = os.path.join(DESK, "data")
DB = os.path.join(DATA, "desk.db")
PIDFILE = os.path.join(DATA, "watchdog.pid")
LOG = os.path.join(DATA, "watchdog.log")
SETTINGS = os.path.join(DESK, "settings.yaml")
STATE_URL = "http://127.0.0.1:8788/api/state"

INTERVAL = 60
TERM_TIMEOUT_S = 6.0
KILL_TIMEOUT_S = 1.5
STORM_WINDOW_S = 600
MAX_RESTARTS_WINDOW = 5
STORM_BACKOFF_S = 10
RESUME_GRACE_S = 45.0

SERVICES = {
    "run": (os.path.join(DESK, "run.py"), os.path.join(DATA, "run.log")),
    "server": (os.path.join(DESK, "server.py"), os.path.join(DATA, "server.log")),
}

_stop = False
_restarts = defaultdict(deque)
_backoff_until = {}
_resume_grace_until = 0.0


def log(msg):
    line = time.strftime("%Y-%m-%d %H:%M:%S %Z") + " [watchdog] " + msg
    if sys.stdout.isatty() or "--once" in sys.argv:
        print(line, flush=True)
    try:
        os.makedirs(os.path.dirname(LOG) or ".", exist_ok=True)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
            f.flush()
    except Exception:
        pass


def reap_children():
    """Reap any exited child processes spawned by watchdog so they never stay <defunct> zombies."""
    reaped = []
    while True:
        try:
            pid, _status = os.waitpid(-1, os.WNOHANG)
            if pid <= 0:
                break
            reaped.append(pid)
        except ChildProcessError:
            break
        except Exception:
            break
    return reaped


def proc_state(pid):
    """Return single-character Linux /proc/<pid>/stat state ('R', 'S', 'Z', etc.) or None if absent."""
    try:
        with open("/proc/%d/stat" % int(pid), "r", encoding="utf-8") as f:
            raw = f.read()
        after_comm = raw.rsplit(")", 1)[1].strip()
        return after_comm.split()[0] if after_comm else None
    except Exception:
        return None


def is_pid_alive(pid):
    """True only if pid exists and is NOT a zombie ('Z') or dead ('X'/'x')."""
    reap_children()
    st = proc_state(pid)
    return st is not None and st not in ("Z", "X", "x")


def find_pids(script):
    reap_children()
    pids = []
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        pid = int(d)
        st = proc_state(pid)
        if st in (None, "Z", "X", "x"):
            continue
        try:
            with open("/proc/%s/cmdline" % d, "rb") as f:
                parts = f.read().split(b"\0")
        except Exception:
            continue
        args = [p.decode(errors="ignore") for p in parts if p]
        if len(args) >= 2 and os.path.basename(args[0]).startswith("python") and args[1] == script:
            pids.append(pid)
    return pids


def proc_uptime(pid):
    try:
        with open("/proc/%d/stat" % int(pid), "r", encoding="utf-8") as f:
            start = int(f.read().rsplit(")", 1)[1].split()[19])
        with open("/proc/uptime", "r", encoding="utf-8") as f:
            up = float(f.read().split()[0])
        return max(0.0, up - start / os.sysconf("SC_CLK_TCK"))
    except Exception:
        return 0.0


def ro_db():
    c = sqlite3.connect("file:%s?mode=ro" % DB, uri=True, timeout=5.0)
    c.execute("PRAGMA busy_timeout=5000")
    return c


def rw_db():
    c = sqlite3.connect(DB, timeout=5.0)
    c.execute("PRAGMA busy_timeout=5000")
    return c


def meta(key):
    c = None
    try:
        c = ro_db()
        r = c.execute("select value from meta where key=?", (key,)).fetchone()
        return r[0] if r else None
    except Exception:
        return None
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass


def touch_watchdog_heartbeat():
    c = None
    try:
        now = time.time()
        c = rw_db()
        c.execute(
            "INSERT INTO meta(key, value, updated_at) VALUES(?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            ("watchdog_heartbeat_ts", f"{now:.3f}", now),
        )
        c.commit()
    except Exception:
        pass
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass


def heartbeat_ages():
    c = ro_db()
    try:
        rows = dict(c.execute("select agent, ts from heartbeats").fetchall())
    finally:
        c.close()
    now = time.time()
    return {k: now - float(v) for k, v in rows.items()}


def log_event(level, etype, message):
    c = None
    try:
        c = rw_db()
        c.execute(
            "insert into events(ts,agent,level,event_type,symbol,message,payload_json) values(?,?,?,?,?,?,?)",
            (time.time(), "watchdog", level, etype, None, message, None),
        )
        c.commit()
    except Exception as e:
        log("event write failed: %s" % type(e).__name__)
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass


def telegram(text):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    chat = meta("telegram_chat_id")
    if not token or not chat:
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": text}).encode()
        urllib.request.urlopen("https://api.telegram.org/bot%s/sendMessage" % token, data=data, timeout=5).read()
    except Exception:
        pass  # fail silently, never log the URL (contains token)


def mode_guard():
    mode = None
    try:
        with open(SETTINGS, "r", encoding="utf-8") as f:
            for ln in f:
                if ln.strip().startswith("mode:"):
                    mode = ln.split(":", 1)[1].split("#")[0].strip().strip('"' + "'")
                    break
    except Exception as e:
        log("WARN cannot read settings.yaml: %s" % e)
    if mode != "PAPER" and os.environ.get("DESK_LIVE_ARMED") != "1":
        log("WARN mode=%r but DESK_LIVE_ARMED!=1" % mode)
        return False
    return True


def http_ok():
    try:
        with urllib.request.urlopen(STATE_URL, timeout=4) as r:
            return r.status == 200
    except Exception:
        return False


def can_restart(name):
    """Allow immediate restarts; warn and apply short 10s backoff only if >5 restarts in 10 min."""
    now = time.time()
    if _backoff_until.get(name, 0.0) > now:
        rem = _backoff_until[name] - now
        log("%s restart brief backoff (%.1fs left)" % (name, rem))
        return False
    q = _restarts[name]
    while q and now - q[0] > STORM_WINDOW_S:
        q.popleft()
    if len(q) >= MAX_RESTARTS_WINDOW:
        _backoff_until[name] = now + STORM_BACKOFF_S
        msg = "%s restarted %d times in %dm - short %ds storm backoff" % (
            name, len(q), STORM_WINDOW_S // 60, STORM_BACKOFF_S
        )
        log("WARN " + msg)
        log_event("WARN", "WATCHDOG_STORM", msg)
        telegram("Desk watchdog WARN: " + msg)
        return False
    q.append(now)
    return True


def spawn(name):
    script, logf = SERVICES[name]
    os.makedirs(os.path.dirname(logf) or ".", exist_ok=True)
    with open(logf, "a", encoding="utf-8") as out:
        proc = subprocess.Popen(
            ["python3", script],
            cwd=DESK,
            stdout=out,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    return proc.pid


def terminate(pids, term_timeout_s=None, kill_timeout_s=None):
    if term_timeout_s is None:
        term_timeout_s = TERM_TIMEOUT_S
    if kill_timeout_s is None:
        kill_timeout_s = KILL_TIMEOUT_S
    """Send SIGTERM, wait up to term_timeout_s max, then escalate to SIGKILL and reap zombies."""
    pids = [int(p) for p in pids if int(p) > 0]
    sigterm_sent = []
    sigkill_sent = []
    for p in pids:
        if not is_pid_alive(p):
            continue
        try:
            os.kill(p, signal.SIGTERM)
            sigterm_sent.append(p)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass

    deadline = time.monotonic() + float(term_timeout_s)
    while time.monotonic() < deadline and any(is_pid_alive(p) for p in pids):
        time.sleep(0.15)

    still_alive = [p for p in pids if is_pid_alive(p)]
    for p in still_alive:
        try:
            os.kill(p, signal.SIGKILL)
            sigkill_sent.append(p)
        except ProcessLookupError:
            pass
        except PermissionError:
            pass

    if sigkill_sent:
        log("escalated pids=%s to SIGKILL after %.1fs" % (sigkill_sent, term_timeout_s))
        k_deadline = time.monotonic() + float(kill_timeout_s)
        while time.monotonic() < k_deadline and any(is_pid_alive(p) for p in sigkill_sent):
            time.sleep(0.1)

    reap_children()
    remaining = [p for p in pids if is_pid_alive(p)]
    return {"sigterm": sigterm_sent, "sigkill": sigkill_sent, "remaining": remaining}


def note_resume_grace(gap_s):
    global _resume_grace_until
    now = time.time()
    _resume_grace_until = max(_resume_grace_until, now + RESUME_GRACE_S)
    log("VM/clock resume detected (+%.1fs gap); granting %.0fs heartbeat grace window" % (gap_s, RESUME_GRACE_S))


def check_run():
    script = SERVICES["run"][0]
    pids = find_pids(script)
    reason = None
    detail = ""
    now = time.time()
    in_grace = now < _resume_grace_until

    if not pids:
        reason = "run.py not running"
    else:
        up = max(proc_uptime(p) for p in pids)
        try:
            ages = heartbeat_ages()
            mon = ages.get("monitor", 1e9)
            sc = ages.get("scout", 1e9)
            detail = "pid=%s up=%dm monitor=%ds scout=%ds" % (pids, up / 60, mon, sc)
            if in_grace and (mon > 120 or sc > 600):
                rem = max(0.0, _resume_grace_until - now)
                return True, "run.py OK (resume grace %.0fs) %s" % (rem, detail)
            if up > 180 and mon > 120:
                reason = "stale monitor heartbeat (%ds)" % mon
            elif up > 600 and sc > 600:
                reason = "stale scout heartbeat (%ds)" % sc
        except Exception as e:
            detail = "pid=%s heartbeat read error %s" % (pids, type(e).__name__)

    if not reason:
        return True, "run.py OK " + detail

    log("run.py unhealthy: %s" % reason)
    if not can_restart("run"):
        return False, "run.py UNHEALTHY (%s), restart in brief backoff" % reason

    if pids:
        terminate(pids)
    spawned_pid = spawn("run")
    new = []
    for _ in range(10):
        time.sleep(0.4)
        new = find_pids(script)
        if new:
            break
    ok = bool(new)
    msg = "restarted run.py (%s) -> %s" % (reason, "pid %s" % new if ok else "FAILED (spawned=%s)" % spawned_pid)
    log(msg)
    log_event("WARN" if ok else "ERROR", "WATCHDOG_RESTART", msg)
    telegram("Desk watchdog: " + msg)
    return ok, msg


def check_server():
    if http_ok():
        return True, "server.py OK (/api/state 200) pid=%s" % find_pids(SERVICES["server"][0])
    log("server.py /api/state not 200")
    if not can_restart("server"):
        return False, "server.py DOWN, restart in brief backoff"
    pids = find_pids(SERVICES["server"][0])
    if pids:
        terminate(pids)
    spawn("server")
    ok = False
    for _ in range(10):
        time.sleep(0.8)
        if http_ok():
            ok = True
            break
    msg = "restarted server.py -> %s" % ("HTTP 200" if ok else "FAILED")
    log(msg)
    log_event("WARN" if ok else "ERROR", "WATCHDOG_RESTART", msg)
    telegram("Desk watchdog: " + msg)
    return ok, msg


def integrity():
    c = None
    try:
        c = ro_db()
        r = c.execute("PRAGMA quick_check").fetchone()[0]
        if r != "ok":
            log("ALERT sqlite quick_check: %s" % r)
            log_event("ERROR", "WATCHDOG_SQLITE", "quick_check: %s" % r)
        return r == "ok", "sqlite quick_check=%s" % r
    except Exception as e:
        log("ALERT sqlite quick_check error %s" % e)
        return False, "sqlite quick_check error"
    finally:
        if c is not None:
            try:
                c.close()
            except Exception:
                pass


def cycle(n):
    reap_children()
    results = [(mode_guard(), "mode guard")]
    results.append(check_run())
    results.append(check_server())
    if n % 30 == 0:
        results.append(integrity())
    touch_watchdog_heartbeat()
    healthy = all(r[0] for r in results)
    log(("HEALTHY" if healthy else "DEGRADED") + " | " + " | ".join(r[1] for r in results))
    return healthy


def main():
    once = "--once" in sys.argv
    os.makedirs(DATA, exist_ok=True)
    if once:
        sys.exit(0 if cycle(0) else 1)
    fd = os.open(PIDFILE, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("watchdog already running; exiting", flush=True)
        sys.exit(0)
    os.ftruncate(fd, 0)
    os.write(fd, str(os.getpid()).encode())

    def stop(*_):
        global _stop
        _stop = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    log("started pid=%d interval=%ds term_timeout=%.1fs" % (os.getpid(), INTERVAL, TERM_TIMEOUT_S))

    n = 0
    last_cycle_wall = time.time()
    while not _stop:
        now = time.time()
        if n > 0 and (now - last_cycle_wall) > (INTERVAL + 30.0):
            note_resume_grace(now - last_cycle_wall)
        last_cycle_wall = now
        try:
            cycle(n)
        except Exception as e:
            log("cycle error: %s" % e)
        n += 1
        target = time.time() + INTERVAL
        prev_tick = time.time()
        while not _stop and time.time() < target:
            time.sleep(1.0)
            reap_children()
            cur = time.time()
            if (cur - prev_tick) > 15.0:
                # Container/VM resumed from idle suspend; wake up and grant grace before checking
                note_resume_grace(cur - prev_tick)
                break
            prev_tick = cur
    log("SIGTERM received; exiting cleanly")


if __name__ == "__main__":
    main()
