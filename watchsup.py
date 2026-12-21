# watchsup.py
# minimal supervisor for watchd.py: restarts it after any crash, with backoff. this box has no usable
# init/systemd-user/cron restart facility (PID 1 is tini, no user bus, no cron), so this is the
# runtime's automatic restart. ensure.sh (10-min routine) stays as the backup and restarts THIS if it dies.
# singleton by flock on run/watchsup.lock; watchd keeps its own flock, so two watchers can never run.
# SIGTERM: stop the child cleanly (watchd removes its pid file) and exit. log: run/watchsup.log
# intentional stop: run/watch.stopped (written by stop.sh, removed by start.sh) -> never restart, exit.
# hung watchd (alive but heartbeat older than HEARTBEAT_STALE_SEC, e.g. SIGSTOP or a deadlock): kill -9 and
# restart with the same backoff. restart backoff 1,2,4..SUP_BACKOFF_MAX_SEC, reset after SUP_STABLE_SEC.
# every fault (crash, hang, restart) is also a ledger event, so it reaches alerts and the dashboard.
import fcntl, json, os, signal, subprocess, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE); sys.path.insert(0, HERE)
import settings
from util import redact

RUN = os.path.join(HERE, settings.get("RUN_DIR"))
os.makedirs(RUN, exist_ok=True)
LOCK, PID, STATE, LOG, OUT = (os.path.join(RUN, n) for n in
                              ("watchsup.lock", "watchsup.pid", "watchsup.json", "watchsup.log", "watchd.out"))
HB, STOPPED = os.path.join(RUN, "heartbeat.json"), os.path.join(RUN, "watch.stopped")
BACKOFF_MAX, HEALTHY_RUN_SEC = settings.get("SUP_BACKOFF_MAX_SEC"), settings.get("SUP_STABLE_SEC")
LOCKED_RETRY_SEC, ADOPT_POLL_SEC, POLL_SEC = 5, 0.5, 1.0
HUNG_SEC = settings.get("HEARTBEAT_STALE_SEC")
stopping, child = False, None


def log(msg):
    if os.path.exists(LOG) and os.path.getsize(LOG) > 2_000_000:
        os.replace(LOG, LOG + ".1")
    with open(LOG, "a") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S %Z')} {redact(msg)}\n")


def save(**st):
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(st, f)
    os.replace(tmp, STATE)


def event(kind, msg, severity="warn", **data):
    try:
        import ledger
        with ledger.write() as c:
            ledger.event(c, kind, msg, severity, data=data or None)
    except Exception as e:
        log(f"could not write event {kind}: {e}")


def stop_requested():
    return os.path.exists(STOPPED)


def hb_age(pid, began, now=None, *, began_mono=None, now_mono=None):
    """Runtime liveness uses the same monotonic clock as watchd's cadence.

    Wall timestamps remain in the heartbeat for reporting and entry freshness. A
    suspended VM can advance wall time without advancing its monotonic clock;
    that is a monitoring gap, not evidence of a blocked Python main thread.
    Legacy heartbeats retain the old fail-closed wall-clock behavior.
    """
    now = time.time() if now is None else now
    now_mono = time.monotonic() if now_mono is None else now_mono
    try:
        with open(HB) as f:
            hb = json.load(f)
    except (OSError, ValueError):
        hb = {}
    if began_mono is not None:
        if hb.get("pid") == pid:
            tick = hb.get("alive_mono")
            if isinstance(tick, (float, int)) and 0 <= tick <= now_mono:
                return now_mono - max(tick, began_mono)
        else:
            return now_mono - began_mono
    if hb.get("pid") == pid and hb.get("alive_at"):
        return now - max(hb["alive_at"], began or 0)
    return now - (began if began is not None else now)


def clock_sample():
    return {"wall": time.time(), "mono": time.monotonic(),
            "boot": time.clock_gettime(time.CLOCK_BOOTTIME)}


class ObservationGuard:
    """A stale child is a hang only after continuously observing the supervisor.

    VM freeze / CPU starvation may advance ALL clocks, not just wall time. Never
    infer child deadlock from time during which this supervisor wasn't scheduled.
    Existing HUNG_SEC is reused; trading freshness is deliberately unaffected.
    """
    def __init__(self, sample=None):
        self.last = sample or clock_sample()
        self.since = self.last["mono"]

    def observe(self, sample=None):
        sample = sample or clock_sample()
        delta = {k: sample[k] - self.last[k] for k in sample}
        gap = any(v < 0 or v > 5 * POLL_SEC for v in delta.values())
        if gap:
            self.since = sample["mono"]
        self.last = sample
        return {"clocks": sample, "poll_elapsed_sec": delta, "scheduling_gap": gap,
                "continuous_since_mono": self.since,
                "continuous_sec": max(0, sample["mono"] - self.since)}

    def hung(self, age, observation):
        return age > HUNG_SEC and observation["continuous_sec"] > HUNG_SEC


def observe_runtime(guard, st=None):
    observation = guard.observe()
    if st is not None:
        st["observation"] = observation
        save(**st)
    if observation["scheduling_gap"]:
        log("SUPERVISOR scheduling/clock gap: " + json.dumps(observation, sort_keys=True)
            + "; require continuous observation before any hung kill; entries still fail closed")
    return observation


def is_desk_watchd(pid):
    try:
        cmd = open(f"/proc/{pid}/cmdline", "rb").read().split(b"\0")
        return any(c.endswith(b"watchd.py") for c in cmd) and os.readlink(f"/proc/{pid}/cwd") == HERE
    except OSError:
        return False


def kill_hung(pid, age, began, *, guard=None):
    # Stack signal and final freshness check precede SIGKILL. A resumed main loop
    # may finish its bounded wait while diagnostics are collected: do not kill it.
    before = {}
    try:
        with open(HB) as f:
            before = json.load(f)
        if before.get("pid") == pid and before.get("stack_signal") is True:
            with open(os.path.join(RUN, "watchd.stacks.log"), "a") as f:
                f.write("\nPRE-KILL " + json.dumps({"pid": pid, "age_sec": age,
                        "clock": clock_sample(), "heartbeat": before}) + "\n")
            os.kill(pid, signal.SIGUSR1)
            time.sleep(0.2)
        with open(HB) as f:
            after = json.load(f)
        if after.get("pid") != pid:
            return False
        if hb_age(pid, began, began_mono=0) <= HUNG_SEC:
            log(f"watchd pid={pid} recovered during stack capture; cancelling hung kill")
            return False
    except (OSError, ValueError):
        pass
    observation = guard.observe() if guard else None
    if guard and not guard.hung(age, observation):
        log(f"watchd pid={pid}: scheduling gap during diagnosis; cancelling hung kill: "
            + json.dumps(observation, sort_keys=True))
        return False
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return False
    # Do not put a potentially slow SQLite event write between the last check
    # and the kill: that used to allow a healthy heartbeat followed by a kill.
    log(f"HUNG watchd pid={pid}: no heartbeat for {age:.0f}s (> {HUNG_SEC}s); kill -9")
    event("watchd_hung", f"watchd pid {pid} hung (no heartbeat for {age:.0f}s); killed with SIGKILL, restarting",
          pid=pid, heartbeat_age_sec=round(age, 1), age_clock="monotonic" if before.get("alive_mono") else "legacy_wall",
          clock=clock_sample(), observation=observation)
    return True


def watchd_lock_held():
    try:
        with open(os.path.join(RUN, "watchd.lock"), "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except BlockingIOError:
        return True


def adopt(st):
    """a watchd is already running (e.g. it outlived a previous supervisor): watch it, never spawn a
    second one. returns when its lock is released (it exited or crashed)."""
    try:
        pid = int(open(os.path.join(RUN, "watchd.pid")).read())
    except (FileNotFoundError, ValueError):
        pid = None
    st.update(child_pid=pid, adopted=True); save(**st)
    log(f"adopted running watchd pid={pid}; restarting it if it exits or hangs")
    began = time.time()
    began_mono = time.monotonic()
    guard = ObservationGuard()
    while not stopping and watchd_lock_held():
        observation = observe_runtime(guard, st)
        age = hb_age(pid, began, began_mono=began_mono) if pid else 0
        if pid and guard.hung(age, observation) and is_desk_watchd(pid):
            kill_hung(pid, age, began, guard=guard)
            began = time.time()
            began_mono = time.monotonic()
        time.sleep(ADOPT_POLL_SEC)
    if not stopping and not stop_requested():
        event("watchd_exit", f"adopted watchd pid {pid} exited; supervisor restarting it", "info", pid=pid)
        st.update(last_exit_rc=None, last_exit_at=time.time(), child_pid=None, adopted=False); save(**st)
        log(f"adopted watchd pid={pid} is gone; starting a new one")
    return time.time()


def on_term(*_):
    global stopping
    stopping = True
    if child and child.poll() is None:
        child.terminate()


def main():
    global child
    lk = open(LOCK, "a+")
    try:
        fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("watchsup already running", file=sys.stderr); return 3
    if stop_requested():
        print("watcher intentionally stopped (run/watch.stopped); start.sh clears it", file=sys.stderr)
        return 0
    with open(PID, "w") as f:
        f.write(str(os.getpid()))
    signal.signal(signal.SIGTERM, on_term)
    signal.signal(signal.SIGINT, on_term)
    st = {"pid": os.getpid(), "started_at": time.time(), "restarts": 0, "child_pid": None, "adopted": False,
          "last_exit_rc": None, "last_exit_at": None, "last_restart_at": None, "last_restart_delay_sec": None}
    log(f"watchsup start pid={os.getpid()}")
    backoff = 1
    try:
        while not stopping:
            if stop_requested():
                log("run/watch.stopped present: intentional stop, not restarting"); break
            if watchd_lock_held():
                gone = adopt(st)
                if stopping:
                    break
                st["restarts"] += 1; st["last_restart_at"] = time.time()
                st["last_restart_delay_sec"] = round(time.time() - gone, 2)
            began = time.time()
            began_mono = time.monotonic()
            with open(OUT, "ab") as out:
                child = subprocess.Popen([sys.executable, "watchd.py"], cwd=HERE, stdout=out, stderr=out,
                                         stdin=subprocess.DEVNULL)
            st["child_pid"] = child.pid; save(**st)
            log(f"spawned watchd pid={child.pid}")
            guard = ObservationGuard()
            while True:
                try:
                    rc = child.wait(POLL_SEC); break
                except subprocess.TimeoutExpired:
                    observation = observe_runtime(guard, st)
                    age = hb_age(child.pid, began, began_mono=began_mono)
                    if not stopping and guard.hung(age, observation):
                        kill_hung(child.pid, age, began, guard=guard)
            ended = time.time()
            st.update(last_exit_rc=rc, last_exit_at=ended, child_pid=None); save(**st)
            if stopping:
                log(f"watchd pid={child.pid} exited rc={rc} on stop"); break
            if rc == 3:                       # lost a race for the lock: adopt at the top of the loop
                log("watchd lock held by another process; adopting it")
                time.sleep(LOCKED_RETRY_SEC if not watchd_lock_held() else 0); continue
            if stop_requested():
                log(f"watchd pid={child.pid} exited rc={rc}; intentional stop marker present, not restarting"); break
            if time.monotonic() - began_mono > HEALTHY_RUN_SEC:
                backoff = 1
            log(f"CRASH watchd pid={child.pid} rc={rc} after {ended - began:.0f}s; restarting in {backoff}s")
            event("watchd_crash", f"watchd pid {child.pid} exited rc={rc} after {ended - began:.0f}s; "
                  f"supervisor restarting it in {backoff}s", pid=child.pid, rc=rc, backoff_sec=backoff)
            t = time.monotonic()
            while not stopping and time.monotonic() - t < backoff:
                time.sleep(0.2)
            if stopping:
                break
            st["restarts"] += 1
            st["last_restart_at"] = time.time()
            st["last_restart_delay_sec"] = round(time.time() - ended, 2)
            backoff = min(BACKOFF_MAX, backoff * 2)
    finally:
        if child and child.poll() is None:
            child.terminate()
            try:
                child.wait(30)
            except subprocess.TimeoutExpired:
                child.kill()
        log(f"watchsup stop pid={os.getpid()}")
        try:
            os.remove(PID)
        except FileNotFoundError:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
