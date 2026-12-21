# grok.py
# the only file that reads the xAI key, and the only place the desk talks to Grok.
# every call is written to the ledger BEFORE it is sent (status 'started') so an uncertain outcome
# can be reconciled by request id. missing billing is NULL (unknown), never $0.
import datetime, json, math, os, re, time
import requests
import config, settings, ledger, funding
from util import redact, risk_day, day_bounds, timeout, BASE58

URL = "https://api.x.ai/v1/responses"


class BudgetError(Exception):
    pass


class ModelOutputError(ValueError):
    pass


class AwaitingFunding(BudgetError):
    """paid research gate closed (funding.py). raised before the key is read, before any reservation or
    grok_calls row and before any HTTP request. a BudgetError, so every caller already treats it as 'no call'."""


def gate():
    if (why := funding.blocker()):
        raise AwaitingFunding(why)


def _text(resp: dict) -> str:
    if isinstance(resp.get("output_text"), str):
        return resp["output_text"]
    return "\n".join(c.get("text") or "" for item in resp.get("output") or []
                     if isinstance(item, dict) and item.get("type") == "message"
                     for c in item.get("content") or [] if c.get("type") in ("output_text", "text"))


def _lease_end_sql():
    return f"COALESCE(lease_until, time + {float(settings.get('XAI_LEASE_SEC'))})"


def spent_today(c=None, now=None, day=None) -> dict:
    """the cap ledger for one day (Europe/Berlin, default today).
    known    : calls whose response carried cost ticks, at actual cost.
    executing: 'started' calls whose execution lease has not expired. the count is GLOBAL (any day, any
               process, survives midnight and restarts) because it is the concurrency limit; the reserve is
               counted toward the day the call started.
    unresolved: calls that ended without a reported cost (HTTP/network/parse errors, or a lease that expired
               with no answer). billing unknown: counted at their reserve for their own day, forever; never
               resubmitted. nothing unknown is ever counted as $0."""
    now = now or time.time()
    a, b = day_bounds(day or risk_day(now))
    lease = _lease_end_sql()
    rows = ledger.q(f"SELECT status, cost_ticks, reserve_usd, {lease} AS lease_end FROM grok_calls "
                    "WHERE time>=? AND time<?", (a, b), c)
    legacy = settings.get("XAI_UNKNOWN_COST_RESERVE_USD")
    res = lambda r: r["reserve_usd"] if r["reserve_usd"] is not None else legacy
    known = sum(r["cost_ticks"] for r in rows if r["cost_ticks"] is not None) / 1e10
    open_rows = [r for r in rows if r["cost_ticks"] is None and r["status"] != "refused"]
    executing_day = [r for r in open_rows if r["status"] == "started" and r["lease_end"] > now]
    unresolved = [r for r in open_rows if not (r["status"] == "started" and r["lease_end"] > now)]
    g = ledger.q1(f"SELECT COUNT(*) AS n FROM grok_calls WHERE status='started' AND cost_ticks IS NULL "
                  f"AND {lease} > ?", (now,), c)
    ex_usd, un_usd = sum(map(res, executing_day)), sum(map(res, unresolved))
    return {"known_usd": known, "executing_usd": ex_usd, "unresolved_usd": un_usd,
            "executing_today": len(executing_day), "unresolved_calls": len(unresolved),
            "in_flight": g["n"] if g else 0,                       # global, for the concurrency limit
            "unknown_calls": len(open_rows), "reserved_usd": ex_usd + un_usd,
            "committed_usd": known + ex_usd + un_usd}


def expire_leases(c, now=None):
    """inside a write transaction: a call started but never finished stops counting as executing once its
    lease ends; it becomes 'unresolved' (billing unknown, still counted at reserve) and is never resent."""
    now = now or time.time()
    return c.execute(f"UPDATE grok_calls SET status='unresolved', error=COALESCE(error || ' | ', '') || "
                     f"'lease expired without a result; billing unknown, counted at reserve; not resubmitted' "
                     f"WHERE status='started' AND cost_ticks IS NULL AND {_lease_end_sql()} <= ?", (now,)).rowcount


def reserve_for(job: str) -> float:
    return float(settings.get("XAI_CALL_RESERVE_USD").get(job, settings.get("XAI_UNKNOWN_COST_RESERVE_USD")))


def _budget_ok(job: str, c=None) -> float:
    """admission control, run inside the same write transaction that inserts the 'started' row.
    refuse if spent + reserved + this call's reserve > cap, or too many calls are already in flight."""
    budget = settings.get("XAI_DAILY_BUDGET_USD")
    if budget is None:
        raise BudgetError("no approved xAI budget (XAI_DAILY_BUDGET_USD unset)")
    reserve = reserve_for(job)
    expire_leases(c)
    s = spent_today(c)
    if s["in_flight"] >= settings.get("XAI_MAX_IN_FLIGHT"):
        raise BudgetError(f"{s['in_flight']} xAI calls already in flight (max {settings.get('XAI_MAX_IN_FLIGHT')})")
    if s["known_usd"] + s["reserved_usd"] + reserve > float(budget):
        raise BudgetError(f"xAI budget ${budget}/day reached: spent ${s['known_usd']:.2f} + reserved "
                          f"${s['reserved_usd']:.2f} ({s['unknown_calls']} calls without a final cost) "
                          f"+ next reserve ${reserve} > cap")
    return reserve


def parse_json(text: str) -> dict:
    """strict: the whole answer must be one JSON object (a ```json fence is tolerated). prose is an error."""
    t = text.strip()
    m = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", t, re.S)
    if m:
        t = m.group(1)
    try:
        v = json.loads(t)
    except ValueError:
        raise ModelOutputError(f"answer is not JSON: {t[:120]!r}") from None
    if not isinstance(v, dict):
        raise ModelOutputError("answer is not a JSON object")
    return v


def ask(job: str, system: str, payload: dict, days_back=2, effort="medium", turns=2, tools=True,
        _verify=False) -> tuple[dict, int]:
    """one call, JSON in, JSON out. returns (answer, grok_call_id). raises on anything else."""
    gate()                             # AWAITING_FUNDING: nothing below runs (no key, no row, no reserve, no HTTP)
    key = os.environ.get("XAI_API_KEY") or config.env("XAI_API_KEY")
    if not key:
        raise RuntimeError("no XAI_API_KEY in environment")
    since = (datetime.date.today() - datetime.timedelta(days=days_back)).isoformat()
    body = {"model": config.MODEL, "max_turns": turns,
            "input": [{"role": "system", "content": system}, {"role": "user", "content": json.dumps(payload)}]}
    if effort:
        body["reasoning"] = {"effort": effort}
    if tools:
        body["tools"] = [{"type": "x_search", "from_date": since}]
    with ledger.write() as c:          # budget check and 'started' row are one transaction
        gate()                         # re-checked under the write lock: a 'hold' issued meanwhile wins
        # only desk.py verify (one tiny no-tools call) skips the cap check; it still records its reserve
        reserve = reserve_for(job) if _verify else _budget_ok(job, c)
        t0 = time.time()
        cid = c.execute("INSERT INTO grok_calls(time,job,status,model,reserve_usd,pid,lease_until) "
                        "VALUES(?,?,'started',?,?,?,?)",
                        (t0, job, config.MODEL, reserve, os.getpid(), t0 + float(settings.get("XAI_LEASE_SEC")))
                        ).lastrowid
    status, http, rid, resp_id, ticks, usage, posts, err = "network_error", None, None, None, None, None, None, None
    try:
        r = requests.post(URL, json=body, timeout=timeout("XAI_TIMEOUT_SEC"),
                          headers={"Authorization": f"Bearer {key}"})
        http = r.status_code
        rid = r.headers.get("x-request-id") or r.headers.get("x-xai-request-id")
        if http != 200:
            status, err = "http_error", redact(r.text[:300])
            raise RuntimeError(f"xAI HTTP {http}: {err}")
        resp = r.json()
        resp_id = resp.get("id")
        u = resp.get("usage") if isinstance(resp.get("usage"), dict) else None
        usage = json.dumps(u) if u is not None else None
        t = (u or {}).get("cost_in_usd_ticks")
        ticks = t if isinstance(t, int) and not isinstance(t, bool) else None
        det = (u or {}).get("server_side_tool_usage_details") or {}
        p = det.get("x_posts_fetched") if isinstance(det, dict) else None   # posts, never calls
        posts = p if isinstance(p, int) else None
        status = "ok"
        return parse_json(_text(resp)), cid
    except ModelOutputError as e:
        status, err = "parse_error", redact(e)
        raise
    except requests.RequestException as e:
        err = redact(f"{type(e).__name__}: {e}")
        raise RuntimeError(f"xAI request failed: {err}") from None
    finally:
        with ledger.write() as c:
            c.execute("UPDATE grok_calls SET status=?, http_status=?, request_id=?, response_id=?, cost_ticks=?, "
                      "usage=?, x_posts=?, error=?, finished_at=? WHERE id=?",
                      (status, http, rid, resp_id, ticks, usage, posts, err, time.time(), cid))
            try:
                import srchealth
                srchealth.record("xai", status in ("ok", "parse_error"), error=err, http_status=http,
                                 context=f"grok:{job}", c=c)
            except Exception:
                pass


def verify() -> str:
    """one minimal call without X search, run by hand (python3 desk.py verify) to see if xAI accepts us."""
    from prompts import VERIFY_PROMPT
    gate()
    a, cid = ask("verify", VERIFY_PROMPT, {}, effort=None, turns=1, tools=False, _verify=True)
    r = ledger.q1("SELECT request_id, cost_ticks FROM grok_calls WHERE id=?", (cid,))
    return f"model {config.MODEL} answered {a}; request_id {r['request_id']}; cost_ticks {r['cost_ticks']}"


# ---------------------------------------------------------------- schemas
def _conf(x):
    if isinstance(x, bool) or not isinstance(x, (int, float)) or not math.isfinite(x) or not 0 <= x <= 1:
        raise ModelOutputError(f"confidence must be a finite number in 0..1, got {x!r}")
    return float(x)


def _ts(s):
    if not isinstance(s, str):
        return None
    try:
        d = datetime.datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=datetime.timezone.utc)
    return d.timestamp()


POST_URL = re.compile(r"^https://(x|twitter)\.com/[A-Za-z0-9_]{1,15}/status/(\d{5,25})")


def evidence(items) -> list[dict]:
    """keeps only posts we can point to: an id or a status URL, a parseable time and an author."""
    out = []
    for e in items if isinstance(items, list) else []:
        if not isinstance(e, dict):
            continue
        pid = str(e.get("post_id") or "")
        url = e.get("url") if isinstance(e.get("url"), str) else ""
        m = POST_URL.match(url)
        if not (pid.isdigit() or m):
            continue
        ts = _ts(e.get("created_at"))
        author = e.get("author")
        if ts is None or not isinstance(author, str) or not author:
            continue
        out.append({"post_id": pid or m.group(2), "url": url or None, "created_at": e.get("created_at"), "ts": ts,
                    "author": author.lstrip("@").lower(),
                    "author_created_at": e.get("author_created_at"), "author_followers": e.get("author_followers"),
                    "contains_mint": e.get("contains_mint") is True})
    return out


def validate_entry(a: dict, mint: str, now=None) -> dict:
    """BUY survives only with a valid schema AND enough pointable evidence. everything else is SKIP."""
    now = now or time.time()
    v = a.get("verdict")
    if v not in ("BUY", "SKIP"):
        raise ModelOutputError(f"verdict must be BUY or SKIP, got {v!r}")
    conf = _conf(a.get("confidence"))
    for k in ("why", "x_read"):
        if not isinstance(a.get(k), str):
            raise ModelOutputError(f"{k} must be a string")
    plh = a.get("posts_last_hour")
    if isinstance(plh, bool) or not isinstance(plh, int) or plh < 0:
        raise ModelOutputError("posts_last_hour must be a non-negative integer")
    if not isinstance(a.get("contract_matches"), bool):
        raise ModelOutputError("contract_matches must be true/false")
    ev = [e for e in evidence(a.get("evidence")) if now - 48 * 3600 <= e["ts"] <= now + 300]
    out = {"verdict": v, "confidence": conf, "why": a["why"], "x_read": a["x_read"], "sample_posts_last_hour": plh,
           "contract_matches": a["contract_matches"], "evidence": ev}
    if v == "BUY":
        authors = {e["author"] for e in ev}
        if not a["contract_matches"]:
            out.update(verdict="SKIP", why="contract address not matched on X")
        elif len(ev) < settings.get("ENTRY_MIN_EVIDENCE_POSTS") or \
                len(authors) < settings.get("ENTRY_MIN_DISTINCT_AUTHORS") or not any(e["contains_mint"] for e in ev):
            out.update(verdict="SKIP", why=f"insufficient evidence ({len(ev)} posts, {len(authors)} authors)")
    return out


PULSE_STATES = ("rising", "steady", "fading", "dead", "unknown")


def validate_pulse(a: dict, now=None) -> dict:
    now = now or time.time()
    s = a.get("state")
    if s not in PULSE_STATES:
        raise ModelOutputError(f"state must be one of {PULSE_STATES}, got {s!r}")
    counts = {}
    for k in ("posts_last_hour", "posts_hour_before"):
        x = a.get(k)
        if x is not None and (isinstance(x, bool) or not isinstance(x, int) or x < 0):
            raise ModelOutputError(f"{k} must be a non-negative integer or null")
        counts[k] = x
    ev = [e for e in evidence(a.get("evidence")) if now - 3 * 3600 <= e["ts"] <= now + 300]
    warns = [w for w in a.get("warnings") or [] if isinstance(w, str)] if isinstance(a.get("warnings"), list) else []
    out = {"state": s, "evidence": ev, "warnings": warns, "note": a.get("note") if isinstance(a.get("note"), str) else "",
           "sample_posts_last_hour": counts["posts_last_hour"], "sample_posts_hour_before": counts["posts_hour_before"]}
    if s != "unknown" and (len(ev) < settings.get("PULSE_MIN_EVIDENCE_POSTS") or
                           counts["posts_last_hour"] is None or counts["posts_hour_before"] is None):
        out.update(state="unknown", note=f"insufficient evidence for '{s}' ({len(ev)} posts): treated as unknown")
    return out


def scan_rule(ld_evidence: list[dict], now=None) -> str | None:
    """article scanner rule on the evidence Grok returned: >= N distinct accounts posted the mint and >= M of
    them are older than D days. returns the reason a lead fails, or None. OFF (None) while unset in config.
    only tightens: a missing or unparseable account age never counts as aged."""
    n, m, days = (settings.get(k) for k in ("SCAN_MIN_DISTINCT_ACCOUNTS", "SCAN_MIN_AGED_ACCOUNTS",
                                            "SCAN_AGED_ACCOUNT_DAYS"))
    if n is None and m is None:
        return None
    now = now or time.time()
    with_mint = {}
    for e in ld_evidence:
        if e["contains_mint"]:
            with_mint.setdefault(e["author"], e)
    if n is not None and len(with_mint) < n:
        return f"scan_rule: {len(with_mint)} distinct accounts posted the mint (need {n})"
    if m is not None:
        if days is None:
            return "scan_rule: SCAN_AGED_ACCOUNT_DAYS unset"
        aged = sum(1 for e in with_mint.values()
                   if (t := _ts(e.get("author_created_at"))) is not None and t <= now - days * 86400)
        if aged < m:
            return f"scan_rule: {aged} accounts with known age >= {days}d (need {m})"
    return None


def validate_scan(a: dict, now=None, rejected: list | None = None) -> list[dict]:
    leads = a.get("leads")
    if not isinstance(leads, list):
        raise ModelOutputError("leads must be a list")
    out, seen = [], set()
    for ld in leads:
        if not isinstance(ld, dict):
            continue
        mint = str(ld.get("mint", "")).strip()
        if not BASE58.match(mint) or mint in seen:
            continue
        seen.add(mint)
        ev = evidence(ld.get("evidence"))
        if (why := scan_rule(ev, now)):
            if rejected is not None:
                rejected.append({"mint": mint, "reason": why})
            continue
        out.append({"mint": mint, "ticker": ld.get("ticker"), "accounts": ld.get("accounts"), "evidence": ev})
    return out
