# desk.py  status | alerts | export | budget | verify | funding status|hold|ready
import argparse, fcntl, json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__))
os.chdir(HERE)
sys.path.insert(0, HERE)
import config, settings, ledger, book
from util import fmt, redact, rpc_label, risk_day

RUN = os.path.join(HERE, settings.get("RUN_DIR"))


def _alive():
    try:
        pid = int(open(os.path.join(RUN, "watchd.pid")).read())
        os.kill(pid, 0)
    except (FileNotFoundError, ValueError, ProcessLookupError, PermissionError):
        pid = None
    try:   # the flock is the truth: if we can take it, nobody is running
        with open(os.path.join(RUN, "watchd.lock"), "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
            return None
    except BlockingIOError:
        return pid or -1
    except FileNotFoundError:
        return None


TRIAL = os.path.join(RUN, "trial.json")
ROUTINES = os.path.join(RUN, "routines.json")
SCAN_EVERY_H, PULSE_EVERY_MIN = 2, 60


def _write_json(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
    os.replace(tmp, path)


def _read_json(path):
    try:
        return json.load(open(path))
    except (FileNotFoundError, ValueError):
        return None


def commissioning_info():
    t = ledger.meta("commissioning_start")
    return {"start": float(t), "note": ledger.meta("commissioning_note")} if t else None


def trial_info():
    """the MEASURED 7-day trial. exists only after trial-activate passed every precondition."""
    t = ledger.meta("trial_start")
    if not t:
        return None
    return {"start": float(t), "end": float(ledger.meta("trial_end")), "mode": ledger.meta("trial_mode")}


def _trial_json():
    co, tr = commissioning_info(), trial_info()
    _write_json(TRIAL, {
        "tz": "Europe/Berlin", "paper": config.PAPER,
        "commissioning": co and {"start": co["start"], "start_local": fmt(co["start"]), "note": co["note"]},
        "measured_trial": tr and {"start": tr["start"], "start_local": fmt(tr["start"]), "end": tr["end"],
                                  "end_local": fmt(tr["end"]), "mode": tr["mode"]},
        "measured_trial_status": "active" if tr else "NOT ACTIVE: awaiting activation (python3 desk.py trial-activate)"})


def relabel_commissioning():
    """the 2 Nov 17:49:52 record was a monitoring/commissioning start, not the measured trial. idempotent."""
    old = ledger.meta("trial_start")
    if commissioning_info() or not old:
        return False
    mode = ledger.meta("trial_mode") or ""
    if "monitoring-only" not in mode:       # only the commissioning record is ever relabelled
        return False
    note = ("commissioning / monitoring history: watcher, ledger and paper engine running with no xAI "
            "budget; NOT the measured trial (originally recorded as the trial start, relabelled)")
    with ledger.write() as c:
        ledger.set_meta(c, "commissioning_start", old)
        ledger.set_meta(c, "commissioning_note", note)
        end = c.execute("SELECT value FROM meta WHERE key='trial_end'").fetchone()
        ledger.set_meta(c, "commissioning_original_planned_end", end[0] if end else None)
        c.execute("DELETE FROM meta WHERE key IN ('trial_start','trial_end','trial_mode')")
        ledger.event(c, "commissioning", f"record of {fmt(float(old))} relabelled: commissioning/monitoring "
                                         f"history, not the measured 7-day trial; measured trial awaits activation")
    _trial_json()
    return True


def routines_state():
    return _read_json(ROUTINES) or {}


def routines_mark(state: str):
    """the parent records here that the scan (every 2h) and pulse (hourly) routines were created/removed.
    this file is a declaration, it schedules nothing."""
    on = state == "on"
    _write_json(ROUTINES, {"scan": {"enabled": on, "every_hours": SCAN_EVERY_H,
                                    "command": "cd /workspace/desk && python3 scan.py"},
                           "pulse": {"enabled": on, "every_min": PULSE_EVERY_MIN,
                                     "command": "cd /workspace/desk && python3 pulse.py"},
                           "marked_at": time.time(), "marked_at_local": fmt(time.time())})
    print(f"routines marked {'ENABLED' if on else 'disabled'} in {ROUTINES}"); return 0


def activation_checks(now=None) -> list[tuple[str, bool, str]]:
    now = now or time.time()
    out = []
    v = ledger.q1("SELECT * FROM grok_calls WHERE job='verify' AND status='ok' AND model=? ORDER BY id DESC LIMIT 1",
                  (config.MODEL,))
    out.append(("xai_verify", bool(v), f"verify ok with model {config.MODEL} at {fmt(v['time'])}" if v else
                f"no successful verify call recorded with model {config.MODEL} (python3 desk.py verify)"))
    bud = getattr(config, "XAI_DAILY_BUDGET_USD", None)     # must be approved IN config.py, not a default
    ok_b = isinstance(bud, (int, float)) and not isinstance(bud, bool) and bud > 0
    out.append(("budget", ok_b, f"XAI_DAILY_BUDGET_USD ${bud}/day in config.py" if ok_b else
                "no approved XAI_DAILY_BUDGET_USD in config.py"))
    import readiness, funding, srchealth
    out.insert(0, ("funding", funding.funded(), "paid research gate FUNDED" if funding.funded() else
                   "paid research gate AWAITING_FUNDING (when credits are ready: python3 desk.py activate --credits-ready)"))
    rts = readiness.routines(now=now)
    need = [r for r in rts if r.get("required_for_activation")]
    ok_r = bool(need) and all(r.get("created") and r.get("enabled") and r["observed"] for r in need)
    dec = {r["key"] for r in rts if r.get("created") and r.get("enabled")}
    ok_r = ok_r and {"scan", "pulse", "watchdog"} <= dec
    out.append(("routines", ok_r, "; ".join(f"{r['key']}: {r['observed_text']}" for r in rts)
                + ("" if {"scan", "pulse", "watchdog"} <= dec else "; scan/pulse/watchdog not all declared created")))
    fs = readiness.free_sources(now=now)
    ok_f = all(s["state"] == srchealth.HEALTHY for s in fs.values())
    out.append(("free_sources", ok_f, ", ".join(f"{p} {s['state']}" for p, s in fs.items())))
    rc = _health_rc(now)
    mp = book.monitoring_problem(now=now)
    out.append(("watcher", rc == 0 and not mp, "watcher and supervisor healthy" if rc == 0 and not mp else
                f"watcher not healthy (status rc {rc}{', ' + mp if mp else ''})"))
    s = ledger.q1("SELECT s.time FROM social_reads s JOIN grok_calls g ON g.id=s.grok_call_id "
                  "WHERE s.job='scan' AND s.valid=1 AND g.status='ok' AND g.model=? ORDER BY s.id DESC LIMIT 1",
                  (config.MODEL,))
    out.append(("first_scan", bool(s), f"real scan completed {fmt(s['time'])} (zero candidates is fine)" if s else
                "no successful real scan recorded yet"))
    return out


def trial_activate(now=None):
    tr = trial_info()
    if tr:
        print("measured trial already active, not restarting it: " + trial_line()); return 0
    checks = activation_checks(now)
    for k, ok, why in checks:
        print(f"  [{'ok' if ok else 'NO'}] {k}: {why}")
    if not all(ok for _, ok, _ in checks):
        print("REFUSED: measured trial not activated"); return 1
    now = now or time.time()
    mode = "measured PAPER trial: scan every 2h + hourly pulse within the approved xAI budget"
    with ledger.write() as c:
        if c.execute("SELECT 1 FROM meta WHERE key='trial_start'").fetchone():   # lost a race: keep the first
            pass
        else:
            ledger.set_meta(c, "trial_start", now)
            ledger.set_meta(c, "trial_end", now + 7 * 86400)
            ledger.set_meta(c, "trial_mode", mode)
            ledger.set_meta(c, "trial_activation_checks", json.dumps(checks))
            ledger.event(c, "trial", f"measured 7-day PAPER trial ACTIVATED {fmt(now)}, ends {fmt(now + 7 * 86400)}")
    _trial_json()
    print(trial_line()); return 0


def trial_start():
    print("trial-start is retired: the measured trial starts only via python3 desk.py trial-activate")
    print(trial_line()); return 1


def trial_line(now=None):
    now = now or time.time()
    co, tr = commissioning_info(), trial_info()
    L = []
    if co:
        L.append(f"commissioning/monitoring history since {fmt(co['start'])} (NOT the measured trial)")
    if tr:
        day = min(7, int((now - tr["start"]) // 86400) + 1)
        state = "ENDED" if now >= tr["end"] else f"day {day} of 7"
        L.append(f"measured 7-day PAPER trial: {state}; start {fmt(tr['start'])}, end {fmt(tr['end'])}")
    else:
        missing = [k for k, ok, _ in activation_checks(now) if not ok]
        L.append("measured 7-day PAPER trial: NOT ACTIVE, awaiting activation (unmet: " + ", ".join(missing) + ")")
    return "; ".join(L)


def _xai_state():
    bud = getattr(config, "XAI_DAILY_BUDGET_USD", None)
    import funding
    b = f"approved budget ${bud}/day in config.py" if bud else "no approved budget"
    return (f"xAI: paid research and model compatibility AWAITING VERIFICATION ({b}; scan/pulse routines are declared "
            f"but their paid calls are gated: {funding.blocker() or 'funding gate open'})")


def xai_line():
    ok = ledger.q1("SELECT time FROM grok_calls WHERE job='verify' AND status='ok' AND model=? ORDER BY id DESC LIMIT 1",
                   (config.MODEL,))
    last = ledger.q1("SELECT time, job, status, http_status FROM grok_calls ORDER BY id DESC LIMIT 1")
    head = (f"xAI: model {config.MODEL} verified {fmt(ok['time'])}" if ok else _xai_state())
    return head + (f"; last xAI call {fmt(last['time'])} {last['job']} -> {last['status']} HTTP {last['http_status']}"
                   if last else "")


def _lock_held(name):
    try:
        with open(os.path.join(RUN, name), "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except BlockingIOError:
        return True
    except FileNotFoundError:
        return False


def supervisor():
    st = _read_json(os.path.join(RUN, "watchsup.json")) or {}
    return {"alive": _lock_held("watchsup.lock"), **st}


def _health_rc(now=None):
    """0 ok, 1 watchd not running, 2 heartbeat stale, 4 watchd ok but its supervisor is down."""
    now = now or time.time()
    if not _alive():
        return 1
    hb = _read_json(os.path.join(RUN, "heartbeat.json")) or {}
    if not hb.get("ok_at") or now - hb["ok_at"] > settings.get("HEARTBEAT_STALE_SEC"):
        return 2
    return 0 if supervisor()["alive"] else 4


def status():
    pid = _alive()
    try:
        hb = json.load(open(os.path.join(RUN, "heartbeat.json")))
    except (FileNotFoundError, json.JSONDecodeError):
        hb = {}
    age = time.time() - hb["ok_at"] if hb.get("ok_at") else None
    stale = age is None or age > settings.get("HEARTBEAT_STALE_SEC")
    print(f"watcher: {'running pid ' + str(pid) if pid else 'NOT RUNNING'}; mode {'PAPER' if config.PAPER else 'LIVE'}; "
          f"rpc {rpc_label()}")
    print(f"heartbeat: {'none' if age is None else f'{age:.0f}s ago'} (cycle {hb.get('cycle')}, "
          f"{hb.get('cycle_sec')}s, last_error {hb.get('last_error')}){'  STALE' if stale else ''}")
    sv = supervisor()
    print(f"supervisor: {'running pid ' + str(sv.get('pid')) if sv['alive'] else 'NOT RUNNING'}"
          + (f"; restarts {sv.get('restarts')}, last exit rc {sv.get('last_exit_rc')} at "
             f"{fmt(sv['last_exit_at']) if sv.get('last_exit_at') else '-'}" if sv['alive'] else ""))
    for h in ledger.q("SELECT * FROM health ORDER BY source"):
        print(f"  {h['source']:<8} last ok {fmt(h['last_ok']) if h['last_ok'] else '-'}; failures {h['failures']}"
              + (f"; err {h['err_msg']}" if h['failures'] else ""))
    import readiness
    for ln in readiness.lines(readiness.summary(health_rc=_health_rc())):
        print(ln)
    pos = book.open_positions()
    print(f"open positions: {len(pos)}; pending exit requests: {len(book.pending_requests())}")
    for p in pos:
        print(f"  #{p['id']} {p['symbol']} {p['status']}: dev rule {'ARMED' if p['dev_armed'] else 'INACTIVE'} "
              f"(dev {p['dev0_pct']:.3f}% at entry vs {config.WATCH['dev_arm_pct']}% arm threshold)")
        print(f"     {book.coverage_line(p)}")
    print(trial_line())
    print(xai_line())
    return _health_rc()


def alerts():
    rows = ledger.q("SELECT * FROM events WHERE delivered=0 ORDER BY id")
    for r in rows:
        if r["severity"] in ("action", "warn"):
            print(f"{fmt(r['time'])} [{r['severity']}] {r['message']}")
    if rows:
        with ledger.write() as c:
            c.execute("UPDATE events SET delivered=1 WHERE id<=? AND delivered=0", (rows[-1]["id"],))
    return 0


def budget():
    import grok
    b = settings.get("XAI_DAILY_BUDGET_USD")
    s = grok.spent_today()
    print(f"xAI budget ({risk_day()} Europe/Berlin): {'NOT APPROVED (all paid calls refused)' if b is None else f'${b:.2f}'}; "
          f"known billed (cost ticks) ${s['known_usd']:.4f} + reserved for {s['executing_today']} executing "
          f"${s['executing_usd']:.2f} + unresolved {s['unresolved_calls']} calls (ended without a reported cost; "
          f"counted at reserve, never resubmitted) ${s['unresolved_usd']:.2f} = committed ${s['committed_usd']:.2f}; "
          f"in flight now (all days) {s['in_flight']}/{settings.get('XAI_MAX_IN_FLIGHT')}")
    return 0


def verify(trigger="manual", routine_id=None):
    """minimal service check: rpc, rugcheck (provider probe + BONK report), dexscreener, one quote, one xAI
    call (no tools). every result is written to source_checks; the run is a 'verify' job_run.
    AWAITING_FUNDING: the free checks still run; the xAI step is 'SKIPPED: awaiting funding' (no request) and
    the run is recorded as skipped (reason awaiting_funding) when the free checks pass."""
    import jobs
    return jobs.main("verify", _verify_run, trigger=trigger, routine_id=routine_id)


def funding_cmd(action, by="owner via chat", note=""):
    import funding, grok
    if action == "status":
        d = funding.read()
        s = grok.spent_today()
        print(f"paid research gate: {d['state']}" + (f" (FAIL CLOSED: {d['fail_closed']})" if d.get("fail_closed") else
              f" set {d.get('set_at_local')} by {d.get('set_by')}") + f"; file {funding.path()}")
        print("xAI requests: " + ("allowed through budget admission" if funding.funded() else
                                  "NONE will be sent (scan/pulse/entry/verify refuse before reserving)"))
        print(f"existing ledger kept as is: {s['unknown_calls']} calls without a final cost today, "
              f"reserved ${s['reserved_usd']:.2f}, known billed ${s['known_usd']:.4f} (not a confirmed total)")
        return 0
    d = funding.set_state(funding.FUNDED if action == "ready" else funding.AWAITING, by, note)
    print(f"paid research gate -> {d['state']} at {d['set_at_local']} (by {by})")
    return 0


def activate(credits_ready_by=None, now=None):
    """the ONE activation command, run only after the owner says xAI credits are ready:
        python3 desk.py activate --credits-ready        (records FUNDED, by the owner, then proceeds)
    idempotent: an active trial is reported and nothing is called; a verify / scan already completed since
    the gate was set FUNDED is reused, never repeated. unpaid prerequisites are checked BEFORE any paid call.
    paid calls: at most one verify (no tools, no retry, no model switch) + one scan (X search), each through
    the normal budget admission and ledger. on any failure: state is left as it is, the blocker is printed,
    exit != 0. FUNDED with no active trial spends nothing on its own (scheduled scans skip trial_not_active,
    pulse skips with nothing held), so a failed activation can simply be re-run."""
    import funding, grok, jobs, scan, readiness, srchealth
    from util import SourceError

    def blocked(code, msg):
        print(f"ACTIVATION BLOCKED (exit {code}): {msg}")
        print("state preserved: nothing was rolled back or deleted; re-run python3 desk.py activate when fixed")
        return code

    print(f"DEV WATCH activation: PAPER={config.PAPER}, model {config.MODEL}")
    if not config.PAPER:
        return blocked(9, "config.PAPER is not True; this command only activates PAPER trading")
    if (tr := trial_info()):
        print("measured trial already active; nothing to do (no xAI call made): " + trial_line()); return 0
    # 0. paid research gate
    if credits_ready_by and not funding.funded():
        funding.set_state(funding.FUNDED, credits_ready_by, "desk.py activate --credits-ready")
    if not funding.funded():
        return blocked(2, "paid research gate is AWAITING_FUNDING. when xAI credits are ready run: "
                          "python3 desk.py activate --credits-ready")
    since = float(funding.read().get("set_at") or 0)
    print(f"[0] paid research gate FUNDED (set {funding.read().get('set_at_local')})")
    # 1. unpaid prerequisites first: no money is spent if any of these fail
    for p in readiness.FREE_SOURCES:
        if srchealth.state(p)["state"] != srchealth.HEALTHY:
            srchealth.probe(p, context="activate")
    pre = {k: (ok, why) for k, ok, why in activation_checks(now)}
    for k in ("budget", "free_sources", "watcher", "routines"):
        ok, why = pre[k]
        print(f"[1] {k}: {'ok' if ok else 'NO'} - {why}")
    bad = [k for k in ("budget", "free_sources", "watcher", "routines") if not pre[k][0]]
    if bad:
        return blocked(3, "unpaid prerequisites not met: " + ", ".join(f"{k} ({pre[k][1]})" for k in bad))
    # 2. bounded model verification: one call, reused if already done since FUNDED
    v = ledger.q1("SELECT time, cost_ticks FROM grok_calls WHERE job='verify' AND status='ok' AND model=? AND time>=? "
                  "ORDER BY id DESC LIMIT 1", (config.MODEL, since))
    if v:
        print(f"[2] model verify: reusing ok verify {fmt(v['time'])} (no new call)")
    else:
        try:
            print("[2] model verify: " + grok.verify())
        except Exception as e:          # budget refusal, HTTP error, bad output: all stop here, no retry
            return blocked(4, f"xAI verify failed, no retry: {redact(e)}")
    # 3. one genuine scan (X search). research-only: leads recorded, none entered before the trial starts
    def scan_ok():
        return ledger.q1("SELECT s.time, s.note, g.cost_ticks, g.id FROM social_reads s JOIN grok_calls g ON g.id=s.grok_call_id "
                         "WHERE s.job='scan' AND s.valid=1 AND g.status='ok' AND g.model=? AND s.time>=? "
                         "ORDER BY s.id DESC LIMIT 1", (config.MODEL, since))
    s = scan_ok()
    if s:
        print(f"[3] scan: reusing scan {fmt(s['time'])}: {s['note']} (no new call)")
    else:
        jobs.main("scan", lambda: scan.run(activation=True), trigger="manual", routine_id="activate")
        r = ledger.q1("SELECT status, error, summary FROM job_runs WHERE job='scan' ORDER BY started_at DESC LIMIT 1")
        s = scan_ok()
        if not s or not r or r["status"] != "ok":
            return blocked(5, f"activation scan did not complete: {r and (r['error'] or r['summary'] or r['status'])}")
        print(f"[3] scan: {r['summary']}")
    cost = (s.get("cost_ticks") / 1e10) if s.get("cost_ticks") is not None else None
    print(f"    scan cost: {'$%.4f (xAI-reported)' % cost if cost is not None else 'not reported by xAI (counted at reserve)'}")
    # 4. measured trial, once
    rc = trial_activate(now)
    if rc != 0:
        return blocked(6, "trial activation refused (see the unmet checks above)")
    print("[4] autonomous PAPER entries enabled: scheduled scans now hand leads to the shared entry path")
    return 0


def _verify_run():
    import rpc, facts, quote, grok, srchealth, jobs, funding
    from util import SourceError
    gated = funding.blocker()
    BONK = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
    probe = settings.get("RUGCHECK_PROBE_MINT")

    def bonk_report():
        try:
            return f"BONK risk_score {facts.token(BONK)['risk_score']}"
        except facts.ReportUnavailable as e:   # token-specific; provider health is the probe above
            srchealth.record_exc("rugcheck", e, context="verify", mint=BONK)
            return f"BONK: {e} (token-specific; provider is up)"

    out, fails = {}, []
    steps = [("rpc", "rpc", lambda: f"slot {rpc.slot()}"),
             ("rugcheck", "rugcheck", lambda: f"probe {probe[:6]}.. risk_score {facts.token(probe)['risk_score']}"),
             ("rugcheck_bonk", None, bonk_report),
             ("dexscreener", "dexscreener", lambda: f"{len(facts.pools(BONK))} BONK pairs"),
             ("jupiter_quote", "jupiter", lambda: (lambda b: f"$1 -> {b['qty_raw']} raw BONK, impact {b['quote']['price_impact_pct']}%")(quote.buy(BONK, 1.0))),
             ("xai", None, grok.verify)]          # grok.ask records its own source_checks row
    for name, prov, fn in steps:
        if name == "xai" and gated:
            out[name] = "SKIPPED: awaiting funding (no xAI request sent)"
            print(f"{name:<14} {out[name]}")
            continue
        t0 = time.time()
        try:
            out[name] = "OK " + str(fn())
            if prov:
                srchealth.record(prov, True, context="verify", latency_ms=int((time.time() - t0) * 1000))
        except Exception as e:
            out[name] = "FAIL " + redact(f"{type(e).__name__}: {e}")[:300]
            fails.append(name)
            if prov:
                if isinstance(e, SourceError):
                    srchealth.record_exc(prov, e, context="verify")
                else:
                    srchealth.record(prov, False, error=f"{type(e).__name__}: {e}", context="verify")
        print(f"{name:<14} {out[name]}")
    if fails:
        raise jobs.Fail("verify failed: " + ", ".join(fails) + ("; xai SKIPPED: awaiting funding" if gated else ""))
    if gated:
        raise jobs.Skip(f"{gated}; free sources OK (rpc, rugcheck, dexscreener, jupiter); xai SKIPPED: awaiting funding")
    return "all sources answered"


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["status", "alerts", "export", "budget", "verify", "trial-start", "activate",
                                    "trial-activate", "relabel-commissioning", "routines", "funding"])
    ap.add_argument("arg", nargs="?", choices=["on", "off", "status", "hold", "ready"],
                    help="routines: on|off; funding: status|hold|ready (ready ONLY when the owner says credits are ready)")
    ap.add_argument("--trigger", choices=["routine", "manual", "test"], default="manual")
    ap.add_argument("--routine-id", default=None)
    ap.add_argument("--by", default="owner via chat", help="funding: who asked for the change")
    ap.add_argument("--note", default="")
    ap.add_argument("--credits-ready", action="store_true",
                    help="activate: the owner has said xAI credits are ready; records the gate FUNDED first")
    a = ap.parse_args()
    if a.cmd == "funding":
        if a.arg not in (None, "status", "hold", "ready"):
            ap.error("funding takes status|hold|ready")
        sys.exit(funding_cmd(a.arg or "status", a.by, a.note))
    if a.cmd == "routines" and a.arg not in (None, "on", "off"):
        ap.error("routines takes on|off")
    if a.cmd == "activate":
        sys.exit(activate(("owner via activate --credits-ready" if a.by == "owner via chat" else a.by)
                          if a.credits_ready else None))
    if a.cmd == "export":
        print(ledger.export()); sys.exit(0)
    sys.exit({"status": status, "alerts": alerts, "budget": budget, "verify": lambda: verify(a.trigger, a.routine_id), "trial-start": trial_start,
              "trial-activate": trial_activate,
              "relabel-commissioning": lambda: print("relabelled" if relabel_commissioning() else "nothing to relabel") or 0,
              "routines": lambda: routines_mark(a.arg) if a.arg else print(json.dumps(routines_state(), indent=1)) or 0,
              }[a.cmd]())
