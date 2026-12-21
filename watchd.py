# watchd.py
# the one supervised watcher. singleton by flock, heartbeat file + health row, clean SIGTERM.
# start/stop/status/ensure: bash start.sh | stop.sh | status.sh | ensure.sh  (all from /workspace/desk)
import faulthandler, fcntl, json, os, signal, sys, time, traceback
HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)                      # config.env() reads .env relative to cwd
sys.path.insert(0, HERE)
import settings
from util import redact

RUN = os.path.join(HERE, settings.get("RUN_DIR"))
os.makedirs(RUN, exist_ok=True)
LOCK, PID, HB, LOG = (os.path.join(RUN, n) for n in ("watchd.lock", "watchd.pid", "heartbeat.json", "watchd.log"))
stop = False


def log(msg):
    if os.path.exists(LOG) and os.path.getsize(LOG) > 5_000_000:
        os.replace(LOG, LOG + ".1")
    with open(LOG, "a") as f:
        f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S %Z')} {redact(msg)}\n")


def heartbeat(**kw):
    tmp = HB + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"pid": os.getpid(), **kw}, f)
    os.replace(tmp, HB)


def record_gap(prev_pid, prev_hb):
    """the previous watchd died without a clean stop: record the monitoring gap as a degraded event.
    entries were blocked meanwhile by book.monitoring_problem (watcher lock free / heartbeat stale)."""
    import ledger
    from util import fmt
    last = prev_hb.get("alive_at") if prev_hb.get("pid") == prev_pid else None
    now = time.time()
    gap = now - last if last else None
    msg = (f"monitoring gap: watchd pid {prev_pid} died without a clean stop; last heartbeat "
           f"{fmt(last) if last else 'unknown'}, restarted as pid {os.getpid()} at {fmt(now)}"
           + (f" ({gap:.0f}s without monitoring)" if gap is not None else "")
           + ". new entries were blocked while the watcher was down")
    log(msg)
    try:
        with ledger.write() as c:
            ledger.event(c, "monitoring_gap", msg, severity="warn",
                         data={"prev_pid": prev_pid, "last_alive_at": last, "restart_at": now, "gap_sec": gap,
                               "pid": os.getpid()})
    except Exception as e:
        log("could not record gap event: " + redact(e))


def record_clock_gap(previous, wall, mono):
    """Report lost wall time honestly; do not turn VM suspension into a deadlock."""
    if previous is None:
        return
    wall_elapsed, runtime_elapsed = wall - previous[0], mono - previous[1]
    lost = wall_elapsed - runtime_elapsed
    if lost < settings.get("HEARTBEAT_STALE_SEC"):
        return
    msg = (f"monitoring clock gap: wall elapsed {wall_elapsed:.1f}s, runtime elapsed "
           f"{runtime_elapsed:.1f}s ({lost:.1f}s discrepancy; box pause or clock correction). "
           "Not proof of a watcher deadlock; entry freshness remains enforced")
    log(msg)
    import ledger
    with ledger.write() as c:
        ledger.event(c, "monitoring_clock_gap", msg, severity="warn",
                     data={"wall_elapsed_sec": wall_elapsed, "runtime_elapsed_sec": runtime_elapsed})


def wait_for_next_cycle(started, every):
    """Elapsed-time cadence, independent of wall-clock corrections / VM pauses."""
    while not stop:
        left = every - (time.monotonic() - started)
        if left <= 0:
            break
        time.sleep(min(0.5, left))


def main():
    global stop
    lf = open(LOCK, "a+")
    try:
        fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print("watchd already running (lock held)", file=sys.stderr)
        return 3
    prev_pid, prev_hb = None, {}
    try:
        prev_pid = int(open(PID).read())          # a clean stop removes the pid file; present = crash
    except (FileNotFoundError, ValueError):
        pass
    try:
        prev_hb = json.load(open(HB))
    except (FileNotFoundError, ValueError):
        pass
    with open(PID, "w") as f:
        f.write(str(os.getpid()))

    def _term(*_):
        global stop
        stop = True
    signal.signal(signal.SIGTERM, _term)
    signal.signal(signal.SIGINT, _term)

    # Stack-only diagnostics: no locals, credentials, or RPC URLs. Keep the descriptor
    # open for the lifetime of the signal handler and the delayed-dump watchdog.
    stacks = open(os.path.join(RUN, "watchd.stacks.log"), "a", buffering=1)
    faulthandler.enable(file=stacks)
    faulthandler.register(signal.SIGUSR1, file=stacks, all_threads=True)

    import config, watch, book
    every = settings.get("WATCH_EVERY_SEC")
    log(f"watchd start pid={os.getpid()} paper={config.PAPER} every={every}s")
    if prev_pid and prev_pid != os.getpid():
        record_gap(prev_pid, prev_hb)
    w, n, last_ok, err = watch.Watcher(), 0, None, None
    previous_clock = None
    while not stop:
        t0 = time.monotonic()
        # Independent diagnostic timer, NOT an independent healthy heartbeat. If the
        # main loop blocks, entries still fail closed and watchsup still kills at 90s.
        faulthandler.dump_traceback_later(max(1, settings.get("HEARTBEAT_STALE_SEC") - 5), file=stacks)
        n += 1
        try:
            wall = time.time()
            record_clock_gap(previous_clock, wall, t0)
            previous_clock = (wall, t0)
            for e in w.cycle():
                log(e)
            last_ok, err = time.time(), None
        except Exception as e:
            err = redact(f"{type(e).__name__}: {e}")
            log("cycle error: " + err + "\n" + redact(traceback.format_exc(limit=5)))
        try:
            n_open = len(book.open_positions())
        except Exception:
            n_open = None
        heartbeat(alive_at=time.time(), ok_at=last_ok, cycle=n, cycle_sec=round(time.monotonic() - t0, 2),
                  alive_mono=time.monotonic(), stack_signal=True,
                  last_error=err, open_positions=n_open, paper=config.PAPER)
        faulthandler.cancel_dump_traceback_later()
        wait_for_next_cycle(t0, every)
    faulthandler.cancel_dump_traceback_later()
    faulthandler.unregister(signal.SIGUSR1)
    log(f"watchd stop pid={os.getpid()}")
    w.pool.shutdown(wait=False, cancel_futures=True)
    try:
        os.remove(PID)
    except FileNotFoundError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
