# enter.py
# one contract address in, one verdict out. limits, door, Grok, snapshot, fresh quote, commit.
# first "no" ends it. every outcome is logged with a reason class that decides when it may be retried.
import json, sys, time
import config, settings, ledger
from config import MIN_CONFIDENCE, PAPER, TICKET_USD, ENTRY
import book, facts, rpc, quote
import srchealth
from grok import ask, validate_entry, scan_rule, BudgetError, ModelOutputError
from prompts import ENTRY_PROMPT
from util import BASE58, SourceError, dumps, redact

TERMINAL = ("already_rugged", "too_old", "not_a_token_mint", "unsupported_extension", "transfer_fee",
            "danger:", "report_mint_mismatch", "token_program_mismatch", "not_a_base58_address")
CAPACITY = ("max_open", "max_entries_today", "halted_daily_loss", "already_open", "already_pending")
TRANSIENT = ("source_down", "grok_failed", "xai_budget", "invalid_model_output", "snapshot_failed",
             "quote_unavailable", "stale_entry_quote", "monitoring_unhealthy", "no_report", "not_found_on_chain",
             "entries_gated")


def classify(reason: str, ev: dict | None = None, mint=None, now=None) -> tuple[str, float | None]:
    """reason -> (class, retry_after). nothing is excluded forever."""
    now = now or time.time()
    r = reason or ""
    if r.startswith("cooldown"):
        last = ledger.q1("SELECT MAX(closed_at) t FROM positions WHERE mint=? AND status='closed'", (mint,))
        return "cooldown", ((last or {}).get("t") or now) + config.COOLDOWN_HOURS * 3600
    if r == "too_fresh":
        wait = settings.get("RETRY_TOO_FRESH_MIN") * 60
        if ev and ev.get("age_min") is not None:
            wait = max(wait, (ENTRY["min_age_min"] - ev["age_min"]) * 60)
        return "too_fresh", now + wait
    if r.startswith(CAPACITY):
        return "capacity", now + settings.get("RETRY_CAPACITY_MIN") * 60
    if r.startswith(TRANSIENT):
        return "transient", now + settings.get("RETRY_TRANSIENT_MIN") * 60
    if r.startswith(TERMINAL):
        return "terminal", now + settings.get("RETRY_TERMINAL_HOURS") * 3600
    return "threshold", now + settings.get("RETRY_THRESHOLD_HOURS") * 3600


def eligible(mint: str, now=None) -> tuple[bool, str | None]:
    now = now or time.time()
    r = ledger.q1("SELECT reason, retry_after FROM checks WHERE mint=? ORDER BY id DESC LIMIT 1", (mint,))
    if r and r["retry_after"] and r["retry_after"] > now:
        return False, f"retry after {time.strftime('%H:%M', time.localtime(r['retry_after']))} ({r['reason']})"
    return True, None


def _log(mint, v, source):
    cls, retry = (None, None) if v["verdict"] == "BUY" else classify(v.get("reason"), v.get("ev"), mint)
    with ledger.write() as c:
        return c.execute("INSERT INTO checks(time,mint,symbol,stage,verdict,confidence,reason,reason_class,retry_after,"
                         "source,grok_call_id,detail) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                         (time.time(), mint, v.get("symbol"), v.get("stage"), v["verdict"], v.get("confidence"),
                          redact(v.get("reason"))[:300], cls, retry, source, v.get("grok_call_id"),
                          dumps({k: v.get(k) for k in ("ev", "evidence", "x_read", "why", "snap_summary")}))).lastrowid


def _skip(stage, reason, **kw):
    return {"stage": stage, "verdict": "SKIP", "reason": reason, **kw}


def _fetch(provider, fn, mint, ctx):
    """one candidate lookup, recorded in source_checks. a token-specific rugcheck refusal is 'no_report'
    (provider up, token fails closed); anything else is source_down for that provider."""
    try:
        v = fn(mint)
    except facts.ReportUnavailable as e:
        srchealth.record_exc(provider, e, context=ctx, mint=mint)
        return None, f"no_report: {redact(e)}"
    except SourceError as e:
        srchealth.record_exc(provider, e, context=ctx, mint=mint)
        return None, f"source_down: {provider}: {redact(e)}"
    except (ValueError, KeyError, TypeError) as e:
        srchealth.record(provider, False, error=f"unusable response: {e}", context=ctx, mint=mint, scope="token")
        return None, f"source_down: {provider}: unusable response {redact(e)}"
    srchealth.record(provider, True, scope="token", context=ctx, mint=mint)
    return v, None


def check(mint: str, source: str = "manual") -> dict:
    if not BASE58.match(mint):
        return _skip("input", "not_a_base58_address")
    if (g := book.guard(mint)):
        return _skip("limits", g)
    ctx = f"candidate:{source}"
    vals = []
    for provider, fn in (("rugcheck", facts.token), ("dexscreener", facts.pools), ("rpc", rpc.mint_info)):
        v, why = _fetch(provider, fn, mint, ctx)
        if why:
            return _skip("door", why)
        vals.append(v)
    t, ps, mi = vals
    dev_raw = None
    if t.get("creator") and mi.get("exists") and not facts.mint_check(mint, mi):
        try:
            dev_raw = rpc.owner_accounts(t["creator"], mint, min_slot=mi["slot"])["raw"]
        except SourceError as e:
            return _skip("door", f"source_down: dev balance {redact(e)}")
    k, ev = facts.door(t, ps, mi, dev_raw)
    sym = (ev.get("pool") or {}).get("symbol") or t.get("symbol")
    if k:
        return _skip("door", k, symbol=sym, ev=ev)
    pin = ev["pool"]
    payload = {"token": {"mint": mint, "symbol": sym, "creator": t["creator"], "risk_score": t["risk_score"],
                         "warn": t["warn"], "top10_pct": round(ev["top10_pct"], 2), "dev_pct": round(ev["dev_pct"], 3),
                         "insiders": ev["insiders"], "lp_locked_pct": ev["lp_locked_pct"]},
               "pool": {k2: pin[k2] for k2 in ("pair", "dex", "price", "liq_usd", "buys_1h", "sells_1h")}
                       | {"age_min": round(ev["age_min"])}}
    try:
        raw, cid = ask("entry", ENTRY_PROMPT, payload)
    except BudgetError as e:
        return _skip("grok", f"xai_budget: {e}", symbol=sym, ev=ev)
    except ModelOutputError as e:
        return _skip("grok", f"invalid_model_output: {e}", symbol=sym, ev=ev)
    except Exception as e:
        return _skip("grok", f"grok_failed: {redact(e)}", symbol=sym, ev=ev)
    try:
        ans = validate_entry(raw, mint)
    except ModelOutputError as e:
        return _skip("grok", f"invalid_model_output: {e}", symbol=sym, ev=ev, grok_call_id=cid)
    verdict, conf = ans["verdict"], ans["confidence"]
    why = ans["why"]
    if verdict == "BUY" and conf < MIN_CONFIDENCE:
        verdict, why = "SKIP", f"low confidence {conf}"
    if verdict == "BUY" and source != "scan":
        # a manual (or any non-scan) submission must clear the same scanner rule a scan lead clears:
        # >= N distinct accounts posted the mint, >= M of them aged >= D days. only ever tightens.
        if (rule := scan_rule(ans["evidence"])):
            verdict, why = "SKIP", rule
    out = {"stage": "grok", "verdict": verdict, "confidence": conf, "symbol": sym, "reason": why, "ev": ev,
           "x_read": ans["x_read"], "evidence": ans["evidence"], "grok_call_id": cid, "why": why}
    if verdict != "BUY":
        return out
    decided_at = time.time()
    try:   # no snapshot, no trade. we can't guard what we can't see
        mi2 = rpc.mint_info(mint)
        if facts.mint_check(mint, mi2) or mi2["mint_authority"] or mi2["freeze_authority"]:
            return {**out, "verdict": "SKIP", "stage": "rpc", "reason": "mint_changed_before_entry"}
        snap = rpc.snapshot(mint, t["creator"], ev["top10_owners"], mi2)
        snap["at"] = time.time()
    except SourceError as e:
        return {**out, "verdict": "SKIP", "stage": "rpc", "reason": f"snapshot_failed: {redact(e)}"}
    top10_pct = snap["cohort0_sum"] * 100 / snap["supply_raw"]
    out["snap_summary"] = {"dev0_pct": snap["dev0_pct"], "top10_pct_onchain": top10_pct,
                           "slots": [snap["slot_min"], snap["slot_max"]]}
    if top10_pct > ENTRY["max_top10_pct"]:
        return {**out, "verdict": "SKIP", "stage": "rpc", "reason": "top10_heavy_onchain"}
    if snap["dev0_pct"] > ENTRY["max_dev_pct"]:
        return {**out, "verdict": "SKIP", "stage": "rpc", "reason": "dev_holds_onchain"}
    out["position"] = {"mint": mint, "symbol": sym, "decimals": mi2["decimals"], "pool": pin, "snap": snap,
                       "price": pin["price"], "price_at": decided_at, "x_read": ans["x_read"],
                       "evidence": ans["evidence"], "decided_at": decided_at}
    if PAPER:
        try:
            out["fill"] = quote.buy(mint, TICKET_USD)
            srchealth.record("jupiter", True, scope="token", context=ctx, mint=mint)
        except SourceError as e:
            srchealth.record_exc("jupiter", e, context=ctx, mint=mint)
            return {**out, "verdict": "SKIP", "stage": "quote", "reason": f"quote_unavailable: {redact(e)}"}
    return out


def run(mint: str, source="manual") -> dict:
    mint = mint.strip()
    v = check(mint, source)
    pos, fill = v.pop("position", None), v.pop("fill", None)
    if v["verdict"] == "BUY":
        cid = _log(mint, v, source)
        pos["check_id"] = cid
        if PAPER:
            pid, why = book.paper_open(pos, fill)
            if pid:
                v["action"] = (f"PAPER BUY ${fill['cost_usd']:.2f} -> {fill['qty_raw'] / 10 ** pos['decimals']:.6g} "
                               f"tokens (fresh Jupiter quote, {fill['assumptions']['delay_haircut_bps']}bps delay haircut), "
                               f"position #{pid}, pool {pos['pool']['pair']}")
            else:
                v.update(verdict="SKIP", stage="commit", reason=why)
                _log(mint, v, source)
                v["action"] = f"not opened: {why}"
        else:
            rid, why = book.live_entry_request(pos)
            v["action"] = (f"APPROVAL NEEDED: buy ${TICKET_USD} of {v['symbol']} in your own wallet, then: "
                           f"python3 book.py add {mint} {TICKET_USD} <fill price> --ref <tx signature>"
                           if rid else f"not requested: {why}")
    else:
        _log(mint, v, source)
    v.pop("ev", None)
    return v


def cli_main(argv=None) -> int:
    """python3 enter.py <mint> [--trigger manual|routine|test] [--routine-id ID]. manual entries go through
    the same gates as scan leads (incl. the 3-account/2-aged rule). AWAITING_FUNDING: recorded as a skipped
    'enter' job_run and exits 0 without screening or calling xAI."""
    import jobs, funding
    a = jobs.cli(argv, extra=lambda ap: ap.add_argument("mint"))
    if (why := funding.blocker()):
        jobs.record("enter", "skipped", why, summary=f"mint {a.mint}", trigger=a.trigger, routine_id=a.routine_id)
        print(f"enter: skipped: {why}")
        return 0
    print(json.dumps(run(a.mint), indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(cli_main())
