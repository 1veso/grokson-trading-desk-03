# jobs.py
# observed job runs. every scheduled job (scan, pulse, report, watchdog, verify) writes one job_runs row:
# run_id, job, started/finished, status ok|fail|skipped, sanitized error, host, pid. each job holds a flock
# singleton (run/job-<job>.lock); a second copy records itself as 'skipped' and does nothing.
# usage in python:  sys.exit(jobs.main("scan", run))      fn may raise jobs.Skip("reason")
# usage in shell:   python3 jobs.py record <job> <ok|fail|skipped> [message]
import argparse, fcntl, os, socket, sys, time, traceback, uuid
import ledger, settings
from util import redact

HERE = os.path.dirname(os.path.abspath(__file__))


class Fail(Exception):
    """an expected failure: recorded as 'fail' with this message, no traceback."""


class Skip(Exception):
    """the job decided not to do its work (preflight failed, nothing to do). recorded as 'skipped'."""


def _lock_path(job):
    return os.path.join(HERE, settings.get("RUN_DIR"), f"job-{job}.lock")


def lock(job):
    """returns an open, flocked file or None if another run of this job holds it."""
    p = _lock_path(job)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    f = open(p, "a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        return None
    f.seek(0); f.truncate(); f.write(str(os.getpid())); f.flush()
    return f


def held(job) -> bool:
    p = _lock_path(job)
    if not os.path.exists(p):
        return False
    with open(p) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True


def new_id(job):
    return f"{job}-{time.strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"


TRIGGERS = ("routine", "manual", "test")


def cli(argv=None, extra=None):
    """common job flags: --trigger routine|manual|test (default manual), --routine-id ID.
    extra(parser) may add job-specific arguments. unknown flags are an error (exit 2), never ignored."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--trigger", choices=TRIGGERS, default="manual")
    ap.add_argument("--routine-id", default=None)
    if extra:
        extra(ap)
    return ap.parse_args(argv)


def require_funding():
    """job-entry gate: raises Skip('awaiting_funding: ...') when paid research is disabled (funding.py)."""
    import funding
    if (why := funding.blocker()):
        raise Skip(why)


def start(job, trigger=None, now=None, routine_id=None):
    rid = new_id(job)
    with ledger.write() as c:
        c.execute("INSERT INTO job_runs(run_id,job,started_at,status,host,pid,trigger,routine_id) "
                  "VALUES(?,?,?,?,?,?,?,?)",
                  (rid, job, now or time.time(), "running", socket.gethostname(), os.getpid(), trigger, routine_id))
    return rid


def finish(rid, status, error=None, summary=None, now=None):
    assert status in ("ok", "fail", "skipped")
    with ledger.write() as c:
        c.execute("UPDATE job_runs SET finished_at=?, status=?, error=?, summary=? WHERE run_id=?",
                  (now or time.time(), status, redact(str(error))[:500] if error else None,
                   redact(str(summary))[:500] if summary else None, rid))


def record(job, status, error=None, summary=None, trigger=None, routine_id=None):
    rid = start(job, trigger, routine_id=routine_id)
    finish(rid, status, error, summary)
    return rid


def _reap(job):
    """we hold the job lock, so any 'running' row for this job belongs to a process that died mid-run."""
    with ledger.write() as c:
        c.execute("UPDATE job_runs SET status='fail', finished_at=COALESCE(finished_at,?), "
                  "error='process ended without finishing (killed or box restart); not re-run' "
                  "WHERE job=? AND status='running'", (time.time(), job))


def main(job, fn, trigger=None, routine_id=None) -> int:
    f = lock(job)
    if f is None:
        record(job, "skipped", "another run of this job is still executing (singleton lock held)", trigger=trigger,
               routine_id=routine_id)
        print(f"{job}: skipped, another run is still executing")
        return 0
    try:
        _reap(job)
        rid = start(job, trigger, routine_id=routine_id)
        try:
            summary = fn()
        except Skip as e:
            finish(rid, "skipped", str(e))
            print(f"{job}: skipped: {redact(str(e))}")
            return 0
        except Fail as e:
            finish(rid, "fail", str(e))
            print(f"{job}: failed: {redact(str(e))}")
            return 1
        except SystemExit as e:
            code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
            finish(rid, "ok" if code == 0 else "fail", None if code == 0 else f"exit {e.code}")
            return code
        except BaseException as e:
            finish(rid, "fail", f"{type(e).__name__}: {e}")
            sys.stderr.write(redact(traceback.format_exc(limit=5)))
            return 1
        finish(rid, "ok", summary=summary if isinstance(summary, str) else None)
        return 0
    finally:
        f.close()


if __name__ == "__main__":
    a = sys.argv[1:]
    if len(a) >= 3 and a[0] == "record":
        print(record(a[1], a[2], " ".join(a[3:]) or None, trigger="shell"))
    else:
        sys.exit("usage: jobs.py record <job> <ok|fail|skipped> [message]")
