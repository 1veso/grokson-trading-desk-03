# srchealth.py
# per-provider source health. every probe and every candidate lookup leaves a row in source_checks
# (provider, time, ok, http status, sanitized error). state() turns rows + the watcher's health table into
# NOT CHECKED / HEALTHY / FAILED / STALE. a provider that has never been checked is never shown as healthy,
# and a token-specific rugcheck refusal ("unable to generate report") is NOT a provider outage.
import time
import ledger, settings
from util import redact, SourceError

PROVIDERS = ("rpc", "rugcheck", "dexscreener", "jupiter", "xai")
HEALTH_ALIAS = {"rpc": "rpc", "dexscreener": "market", "jupiter": "quote"}   # watcher health-table names
NOT_CHECKED, HEALTHY, FAILED, STALE = "NOT CHECKED", "HEALTHY", "FAILED", "STALE"


def record(provider, ok, *, error=None, http_status=None, scope="provider", context=None, mint=None,
           retry_until=None, latency_ms=None, now=None, c=None):
    row = (now or time.time(), provider, 1 if ok else 0, scope, http_status,
           redact(str(error))[:300] if error else None, context, mint, retry_until, latency_ms)
    sql = ("INSERT INTO source_checks(time,provider,ok,scope,http_status,error,context,mint,retry_until,"
           "latency_ms) VALUES(?,?,?,?,?,?,?,?,?,?)")
    if c is not None:
        c.execute(sql, row)
        return
    try:
        with ledger.write() as w:
            w.execute(sql, row)
    except Exception:
        pass   # health bookkeeping must never break the caller


def record_exc(provider, e, *, context=None, mint=None, now=None, c=None):
    """classify a SourceError: token-specific refusal vs provider failure vs rate limit."""
    import facts
    scope = "token" if isinstance(e, facts.ReportUnavailable) else "provider"
    record(provider, False, error=e, http_status=getattr(e, "http_status", None), scope=scope,
           context=context, mint=mint, retry_until=getattr(e, "retry_until", None), now=now, c=c)


def retry_until(provider, c=None, now=None):
    """persisted Retry-After: honored across processes."""
    now = now or time.time()
    c = c or ledger.connect()
    r = ledger.q1("SELECT MAX(retry_until) AS u FROM source_checks WHERE provider=? AND retry_until>?",
                  (provider, now), c)
    return r["u"] if r and r["u"] else None


def _has(c, table):
    return bool(c.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone())


def state(provider, c=None, now=None) -> dict:
    """read-only. combines source_checks (provider-scope rows; token-scope successes also prove the provider
    answered), the watcher health table, and for xai the grok_calls ledger."""
    now = now or time.time()
    c = c or ledger.connect()
    stale_after = (settings.get("SOURCE_STALE_SEC") or {}).get(provider, 1800)
    events = []   # (time, ok, err, http, basis)
    if _has(c, "source_checks"):
        for r in ledger.q("SELECT time,ok,error,http_status,scope,context FROM source_checks WHERE provider=? "
                          "AND (scope='provider' OR ok=1) ORDER BY time DESC LIMIT 1", (provider,), c):
            events.append((r["time"], bool(r["ok"]), r["error"], r["http_status"], r["context"] or "check"))
    alias = HEALTH_ALIAS.get(provider)
    if alias and _has(c, "health"):
        h = ledger.q1("SELECT * FROM health WHERE source=?", (alias,), c)
        if h:
            if h["last_ok"]:
                events.append((h["last_ok"], True, None, None, "watcher"))
            if h["last_err"] and (not h["last_ok"] or h["last_err"] > h["last_ok"]):
                events.append((h["last_err"], False, h["err_msg"], None, "watcher"))
    if provider == "xai":
        g = ledger.q1("SELECT time,finished_at,status,http_status,error FROM grok_calls "
                      "WHERE status NOT IN ('started') ORDER BY id DESC LIMIT 1", (), c)
        if g:
            ok = g["status"] in ("ok", "parse_error")    # parse_error: the API answered, the model output was bad
            events.append((g["finished_at"] or g["time"], ok, g["error"] if not ok else None, g["http_status"],
                           f"grok_calls:{g['status']}"))
    tok_fail = None
    if _has(c, "source_checks"):
        tok_fail = ledger.q1("SELECT COUNT(*) n, MAX(time) t FROM source_checks WHERE provider=? AND scope='token' "
                             "AND ok=0 AND time>?", (provider, now - 86400), c)
    out = {"provider": provider, "stale_after_sec": stale_after,
           "token_refusals_24h": (tok_fail["n"] if tok_fail else 0) or 0,
           "retry_until": retry_until(provider, c, now) if _has(c, "source_checks") else None}
    if not events:
        return {**out, "state": NOT_CHECKED, "checked_at": None, "age_sec": None, "error": None,
                "http_status": None, "basis": None}
    t, ok, err, http, basis = max(events, key=lambda e: e[0])
    last_ok = max((e[0] for e in events if e[1]), default=None)
    st = FAILED if not ok else (STALE if now - t > stale_after else HEALTHY)
    return {**out, "state": st, "checked_at": t, "age_sec": round(now - t, 1), "error": err, "http_status": http,
            "basis": basis, "last_ok": last_ok}


def all_states(c=None, now=None):
    return {p: state(p, c, now) for p in PROVIDERS}


def probe(provider, context="probe"):
    """one free probe of a provider, recorded. returns (ok, error)."""
    import facts, rpc
    t0 = time.time()
    if (until := retry_until(provider)):
        return False, f"{provider}: rate limited (Retry-After) until {until:.0f}"
    try:
        if provider == "rpc":
            rpc.call("getSlot", [{"commitment": settings.get("RPC_COMMITMENT")}])
        elif provider == "rugcheck":
            facts.token(settings.get("RUGCHECK_PROBE_MINT"))
        elif provider == "dexscreener":
            facts.pools(settings.get("RUGCHECK_PROBE_MINT"))
        elif provider == "jupiter":        # read-only quote, $1 USDC -> SOL; no wallet, no swap
            import quote
            quote._get(settings.USDC, settings.WSOL, 1_000_000)
        else:
            raise ValueError(provider)
    except SourceError as e:
        record_exc(provider, e, context=context, mint=None)
        return False, redact(str(e))
    record(provider, True, context=context, latency_ms=int((time.time() - t0) * 1000))
    return True, None


def screening_problem(context="scan-preflight"):
    """None if every mandatory screening source answers a fresh probe now; else the reason.
    a paid scan must not run when its candidates could not be screened."""
    bad = []
    for p in settings.get("SCAN_MANDATORY_SOURCES"):
        ok, err = probe(p, context)
        if not ok:
            bad.append(f"{p}: {err}")
    return "; ".join(bad) or None
