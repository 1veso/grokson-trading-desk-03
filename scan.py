# scan.py
# finds leads on X, then hands each one to enter.py. a mint is retried according to WHY it was last
# rejected (enter.classify): transient 15 min, too fresh when old enough, capacity 30 min, threshold 6 h,
# terminal 48 h, cooldown after the cooldown. duplicates inside one scan are dropped.
# cadence: every 2 hours (the prompt searches the last 2 hours). PAID (xAI): refuses without an approved
# XAI_DAILY_BUDGET_USD. OFF until a budget is approved and credits exist; model compatibility awaiting verification.
import json, time
import settings, ledger, book, jobs, srchealth
from grok import ask, validate_scan, BudgetError, ModelOutputError
from prompts import SCAN_PROMPT
import enter


def preflight(activation=False):
    """free checks before any paid call. raises jobs.Skip (recorded as a skipped job_run) if the scan could
    not act on its leads, or if a mandatory screening source (rugcheck, rpc, dexscreener) is failing now.
    activation=True (desk.py activate only): the trial gate is expected to be closed, every other limit holds."""
    g = book.guard("scan-capacity-probe")
    if activation and g == "entries_gated:trial_not_active":
        g = None
    if g and not g.startswith(("already", "cooldown")):
        raise jobs.Skip(f"no scan: {g}")          # don't pay for leads we couldn't act on
    if (bad := srchealth.screening_problem("scan-preflight")):
        with ledger.write() as c:
            ledger.event(c, "scan_suspended", f"paid scan skipped: mandatory screening unavailable: {bad}"[:300],
                         "warn")
        raise jobs.Skip(f"no scan: mandatory screening unavailable: {bad}")


def run(activation=False):
    """activation=True is the one research-only scan desk.py activate runs before the measured trial starts:
    leads are recorded, none is entered (entries are gated until the trial is active)."""
    jobs.require_funding()      # AWAITING_FUNDING: recorded as skipped before any free or paid work
    preflight(activation)
    try:
        raw, cid = ask("scan", SCAN_PROMPT, {"chain": "solana", "window": "2h"}, days_back=1, effort="low")
        rejected = []
        leads = validate_scan(raw, rejected=rejected)
    except BudgetError as e:
        raise jobs.Skip(f"no scan: {e}") from None
    except ModelOutputError as e:
        print(f"scan output rejected: {e}"); raise jobs.Fail(f"scan output rejected: {e}") from None
    except Exception as e:
        print(f"scan failed: {e}"); raise jobs.Fail(f"scan failed: {e}") from None
    with ledger.write() as c:
        c.execute("INSERT INTO social_reads(time,job,grok_call_id,result,valid,evidence,note) VALUES(?,?,?,?,?,?,?)",
                  (time.time(), "scan", cid, json.dumps([l["mint"] for l in leads]), 1,
                   json.dumps([{"mint": l["mint"], "evidence": l["evidence"]} for l in leads]),
                   f"{len(leads)} leads" + (f"; {len(rejected)} dropped by scan rule: "
                                            + json.dumps(rejected)[:250] if rejected else "")))
    for r in rejected:
        print(f"{r['mint'][:8]}: dropped, {r['reason']}")
    done = 0
    if activation:
        for ld in leads:
            print(f"{ld['mint'][:8]}: recorded, not entered (activation scan; measured trial not active yet)")
        return (f"activation scan: {len(leads)} leads, {len(rejected)} dropped by rule; none entered "
                f"(research-only, before trial start)")
    for ld in leads[:settings.get("SCAN_MAX_LEADS")]:
        ok, why = enter.eligible(ld["mint"])
        if not ok:
            print(f"{ld['mint'][:8]}: skipped, {why}")
            continue
        r = enter.run(ld["mint"], source="scan")
        done += 1
        print(f"{r.get('symbol') or ld['mint'][:8]}: {r['verdict']} at {r['stage']}: {r['reason']}"
              + (f"\n  {r['action']}" if r.get("action") else ""))
        if r.get("reason", "").startswith(("xai_budget", "max_", "halted", "monitoring_unhealthy")):
            break
    return f"{len(leads)} leads, {len(rejected)} dropped by rule, {done} checked"


if __name__ == "__main__":
    a = jobs.cli()
    raise SystemExit(jobs.main("scan", run, trigger=a.trigger, routine_id=a.routine_id))
