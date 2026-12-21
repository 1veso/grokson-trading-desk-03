# readiness.py
# one read-only answer to "what is this desk allowed to do right now, and is it prepared?", shared by
# desk.py status / deskctl.sh and the dashboard. every item comes from a recorded observation:
#   watcher health, free sources (source_checks), supervisors (flocks), routines declared (schedules.json)
#   vs observed (job_runs rows the jobs wrote, by trigger), paid research gate (run/funding.json),
#   measured trial (meta), and whether NEW paper entries are permitted (book.entry_gate + monitoring + limits).
# it never writes, never probes, never calls xAI.
import json, os, time
import settings, ledger, book, funding, srchealth

HERE = os.path.dirname(os.path.abspath(__file__))
SCHEDULES = os.path.join(HERE, "dashboard", "schedules.json")
FREE_SOURCES = ("rpc", "rugcheck", "dexscreener", "jupiter")
TRIGGERS = ("routine", "manual", "test")
NOT_YET = "first scheduled run not yet observed"

LIMITATIONS = [
    "Grok Bot routines run server-side and cannot be listed or queried from the box: 'declared' comes from "
    "dashboard/schedules.json, 'observed' only from job_runs rows the jobs wrote themselves.",
    "There is no API to test-invoke a routine; the 'test' trigger is reserved and unused.",
    "Routines fire inside a flexible window (0 min early / up to 10 min late); exact run times are not guaranteed.",
    "Whether box sleep/restart, routine inactivity pauses or plan usage limits can delay or stop routines is not "
    "documented in /home/box/reference; recovery time after an outage is therefore NOT bounded (no 10-minute guarantee).",
    "watchd/watchsup/dashsup are ordinary box processes: if the box restarts they stay down until the next watchdog "
    "routine run (bash ensure.sh) starts them again.",
    "The dashboard is local only (127.0.0.1:8788), read-only, with no public port or tunnel.",
]


def declared():
    try:
        with open(SCHEDULES) as f:
            return json.load(f).get("routines", [])
    except (OSError, ValueError):
        return []


def _cols(c):
    try:
        return {r["name"] for r in ledger.q("PRAGMA table_info(job_runs)", (), c)}
    except Exception:
        return set()


def routines(c=None, now=None):
    """per declared routine: the declared schedule and the last observed run per trigger."""
    now = now or time.time()
    cols = _cols(c)
    out = []
    for r in declared():
        d = {k: r.get(k) for k in ("key", "id", "name", "schedule", "cron", "tz", "flex", "command", "created",
                                   "enabled", "every_sec", "required_for_activation", "activation_note")}
        by = {}
        if cols:
            for t in TRIGGERS:
                if t == "routine" and "routine_id" in cols:
                    row = ledger.q1("SELECT run_id,started_at,finished_at,status,error,summary,trigger,routine_id FROM job_runs "
                                    "WHERE job=? AND trigger='routine' AND (routine_id=? OR routine_id IS NULL) "
                                    "ORDER BY started_at DESC LIMIT 1", (r["key"], r.get("id")), c)
                else:
                    row = ledger.q1("SELECT run_id,started_at,finished_at,status,error,summary,trigger FROM job_runs "
                                    "WHERE job=? AND trigger=? ORDER BY started_at DESC LIMIT 1", (r["key"], t), c)
                by[t] = row
            other = ledger.q1("SELECT run_id,started_at,status,trigger FROM job_runs WHERE job=? AND "
                              "trigger NOT IN ('routine','manual','test') ORDER BY started_at DESC LIMIT 1", (r["key"],), c)
            if other:
                by["legacy"] = other        # pre-trigger-flag runs (e.g. 'ensure.sh'): origin not provable
        d["last_by_trigger"] = by
        rt = by.get("routine")
        late = (r.get("every_sec") or 0) + (r.get("flex_late_sec") or 0) + settings.get("JOB_LATE_GRACE_SEC")
        if not rt:
            d["observed"], d["observed_text"] = False, NOT_YET
        elif r.get("every_sec") and now - rt["started_at"] > late:
            d["observed"], d["observed_text"] = False, (f"last routine run {round((now - rt['started_at']) / 60)} min ago: "
                                                        f"overdue (cadence + flex + grace)")
        else:
            d["observed"], d["observed_text"] = True, f"routine run observed ({rt['status']})"
        out.append(d)
    return out


def free_sources(c=None, now=None):
    return {p: srchealth.state(p, c, now) for p in FREE_SOURCES}


def _lock_alive(path):
    """True if some process holds a flock on path (read via /proc/locks; never opens or creates the file)."""
    try:
        st = os.stat(path)
        dev = f"{os.major(st.st_dev):02x}:{os.minor(st.st_dev):02x}:{st.st_ino}"
        for ln in open("/proc/locks").read().splitlines():
            t = [x for x in ln.split() if x != "->"]
            if len(t) >= 6 and t[1] == "FLOCK" and t[5] == dev:
                return True
    except OSError:
        pass
    return False


def supervisors():
    import desk
    run = desk.RUN
    return {"watchsup": _lock_alive(os.path.join(run, "watchsup.lock")),
            "dashsup": _lock_alive(os.path.join(HERE, "dashboard", "dashsup.lock"))}


def trial_active(c=None, now=None):
    s = ledger.q1("SELECT value FROM meta WHERE key='trial_start'", (), c)
    e = ledger.q1("SELECT value FROM meta WHERE key='trial_end'", (), c)
    now = now or time.time()
    return {"active": bool(s), "start": s and float(s["value"]), "end": e and float(e["value"]),
            "ended": bool(s and e and now >= float(e["value"]))}


def entries(c=None, now=None):
    """are NEW paper entries permitted right now? every reason that says no, in order. exits are never gated."""
    now = now or time.time()
    why = []
    if (g := book.entry_gate(c)):
        why.append(g)
    if (mp := book.monitoring_problem(c, now)):
        why.append(mp)
    bad = [p for p in settings.get("SCAN_MANDATORY_SOURCES") if srchealth.state(p, c, now)["state"] == srchealth.FAILED]
    if bad:
        why.append("research_blocked:screening_source_failed:" + ",".join(bad))
    if not why and (g2 := book.guard("readiness-probe", c, now)) and not g2.startswith(("already", "cooldown")):
        why.append(g2)                                  # capacity / daily-loss halt
    return {"permitted": not why, "reasons": why}


def summary(c=None, now=None, health_rc=None):
    """health_rc: desk._health_rc() result (0 ok), passed in so this module needs no process probing of its own."""
    now = now or time.time()
    fs = free_sources(c, now)
    sup = supervisors()
    rts = routines(c, now)
    mp = book.monitoring_problem(c, now)
    watcher_ok = health_rc == 0 and not mp
    fund = funding.read()
    tri = trial_active(c, now)
    ent = entries(c, now)
    obs = {r["key"]: r["observed"] for r in rts}
    unpaid = [
        ("free_sources", all(s["state"] == srchealth.HEALTHY for s in fs.values()),
         "; ".join(f"{p} {s['state']}" for p, s in fs.items())),
        ("watcher", watcher_ok, "watcher + heartbeat ok" if watcher_ok else f"status rc {health_rc}" + (f", {mp}" if mp else "")),
        ("supervisors", all(sup.values()), ", ".join(f"{k} {'running' if v else 'NOT running'}" for k, v in sup.items())),
        ("routines_observed", bool(obs.get("watchdog") and obs.get("pulse")),
         ", ".join(f"{r['key']}: {r['observed_text']}" for r in rts if r.get("required_for_activation"))),
    ]
    missing = [f"{k} ({why})" for k, ok, why in unpaid if not ok]
    paid = funding.funded()
    if tri["active"]:
        banner = "TRIAL ENDED" if tri["ended"] else "TRIAL ACTIVE — AUTONOMOUS PAPER"
    elif paid:
        banner = "FUNDED — AWAITING ACTIVATION (python3 desk.py activate)"
    elif not missing:
        banner = "PREPARED — AWAITING XAI"
    else:
        banner = "NOT PREPARED"
    return {"banner": banner, "missing": missing,
            "unpaid_checks": [{"key": k, "ok": ok, "why": why} for k, ok, why in unpaid],
            "watcher_ok": watcher_ok, "entries_permitted": ent["permitted"], "entry_blockers": ent["reasons"],
            "paid_research_enabled": paid, "funding_state": fund.get("state"), "funding_set_at": fund.get("set_at_local"),
            "trial_active": tri["active"] and not tri["ended"], "trial": tri,
            "routines": rts, "free_sources": {p: s["state"] for p, s in fs.items()}, "supervisors": sup,
            "limitations": LIMITATIONS}


def lines(s):
    yield f"readiness: {s['banner']}" + (f" — missing: {'; '.join(s['missing'])}" if s["missing"] else "")
    yield f"  watcher health: {'OK' if s['watcher_ok'] else 'NOT OK'}"
    yield (f"  new paper entries: {'PERMITTED' if s['entries_permitted'] else 'NOT permitted'}"
           + ("" if s["entries_permitted"] else f" ({', '.join(s['entry_blockers'])})") + "; exits always run")
    yield f"  paid xAI research: {'ENABLED' if s['paid_research_enabled'] else 'DISABLED'} (gate {s['funding_state']})"
    yield f"  measured trial: {'ACTIVE' if s['trial_active'] else ('ENDED' if s['trial']['ended'] else 'not active')}"
    yield "  free sources: " + ", ".join(f"{p} {st}" for p, st in s["free_sources"].items())
    for r in s["routines"]:
        rt = r["last_by_trigger"].get("routine")
        mn = r["last_by_trigger"].get("manual")
        yield (f"  routine {r['id']} ({r['schedule']}): {r['observed_text']}"
               + (f"; last manual run {time.strftime('%d %b %H:%M', time.localtime(mn['started_at']))} {mn['status']}" if mn else ""))
