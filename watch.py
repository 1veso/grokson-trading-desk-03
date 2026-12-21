# watch.py
# every open position, every 20 seconds. wallets and market are read independently, in parallel,
# with hard deadlines: a dexscreener outage never hides a dev move, an RPC outage never hides a price stop.
# signals create exit REQUESTS. only the paper execution path (fresh quote) or a manual confirmed fill
# (book.py fill) changes holdings. run continuously via watchd.py; `python3 watch.py --once` for one cycle.
import argparse, concurrent.futures as cf, json, time
import config, settings, ledger
from config import WATCH, PULSE, EXIT
import book, facts, rpc, quote
from ledger import q, q1, write, event
from util import SourceError, dumps, redact

FULL_ORDER = ["dev_balance_drop", "holder_balance_drop", "holders_emptied", "pinned_pool_missing",
              "liq_value_drop", "x_dead", "stop", "trailing_stop", "time_stop"]
PARTIAL_ORDER = ["x_fading", "take_profit"]


# ---------------------------------------------------------------- health
def health(c, source, ok, err=None, now=None):
    """one row per source. outage start/end are events exactly once each (deduplicated)."""
    now = now or time.time()
    h = q1("SELECT * FROM health WHERE source=?", (source,), c)
    if ok:
        if h and h["failures"] and source != "watcher":
            dur = now - (h["degraded_since"] or now)
            event(c, "recovered", f"{source} recovered after {h['failures']} failed reads ({dur:.0f}s)", "info",
                  data={"source": source})
        c.execute("INSERT INTO health(source,last_ok,failures,degraded_since) VALUES(?,?,0,NULL) ON CONFLICT(source) "
                  "DO UPDATE SET last_ok=excluded.last_ok, failures=0, degraded_since=NULL", (source, now))
    else:
        if not h or not h["failures"]:
            event(c, "degraded", f"{source} unavailable: {redact(err)[:200]}", "warn", data={"source": source})
        c.execute("INSERT INTO health(source,last_err,err_msg,failures,degraded_since) VALUES(?,?,?,1,?) "
                  "ON CONFLICT(source) DO UPDATE SET last_err=excluded.last_err, err_msg=excluded.err_msg, "
                  "failures=health.failures+1, degraded_since=COALESCE(health.degraded_since, excluded.last_err)",
                  (source, now, redact(err)[:300], now))


# ---------------------------------------------------------------- wallet side
def _wallet_state(p):
    cohort = json.loads(p["cohort"])
    dev = json.loads(p["dev_accounts"])
    if isinstance(dev, list):
        dev = {"accounts": dev, "last": p["dev0_raw"]}
    return cohort, dev


def wallet_task(positions: list[dict]) -> dict:
    """one getMultipleAccounts for every tracked account of every position, plus bounded refreshes
    of owners whose balance fell (so a move to their own new token account is not a departure)."""
    accts, min_slot = set(), 0
    for p in positions:
        cohort, dev = _wallet_state(p)
        accts.update(dev["accounts"])
        for o in cohort.values():
            accts.update(o["accounts"])
        min_slot = max(min_slot, p["last_wallet_slot"] or 0)
    multi = rpc.multiple(sorted(accts), min_slot or None)
    budget = [settings.get("MAX_OWNER_REFRESH_PER_CYCLE")]
    out = {}
    for p in positions:
        try:
            out[p["id"]] = _wallet_for(p, multi, budget)
        except SourceError as e:
            out[p["id"]] = {"ok": False, "err": redact(e)}
    return {"slot": multi["slot"], "positions": out}


def _wallet_for(p, multi, budget):
    mint, cohort, dev = p["mint"], *_wallet_state(p)
    skew = settings.get("MAX_SLOT_SKEW")
    slots = [multi["slot"]]

    def resolve(owner, accounts, last):
        s = rpc.owner_sum(multi["values"], accounts, mint, owner)
        if s < int(last):
            if budget[0] <= 0:
                return None, accounts
            budget[0] -= 1
            r = rpc.owner_accounts(owner, mint, min_slot=multi["slot"])
            if r["slot"] - multi["slot"] > skew:
                raise SourceError("owner refresh too far from batch slot")
            slots.append(r["slot"])
            return r["raw"], sorted(set(accounts) | set(r["accounts"]))
        return s, accounts

    dev_now, dev_accts = resolve(p["creator"], dev["accounts"], dev["last"])
    owners, new_cohort, complete = {}, {}, dev_now is not None
    for o, v in cohort.items():
        now_raw, accs = resolve(o, v["accounts"], v.get("last", v["raw0"]))
        owners[o] = now_raw
        complete &= now_raw is not None
        new_cohort[o] = {**v, "accounts": accs, "last": str(now_raw if now_raw is not None else v.get("last", v["raw0"]))}
    return {"ok": complete, "partial": not complete, "slot": max(slots), "dev_raw": dev_now, "owners": owners,
            "cohort": new_cohort, "dev_state": {"accounts": dev_accts, "last": str(dev_now if dev_now is not None else dev["last"])},
            "err": None if complete else "owner refresh budget exhausted"}


def wallet_signals(p, w) -> list[tuple[str, str]]:
    sig = []
    if not w or not w.get("ok"):
        return sig
    dev0 = int(p["dev0_raw"])
    if p["dev_armed"] and dev0 > 0:
        drop = (1 - w["dev_raw"] / dev0) * 100
        if drop >= WATCH["dev_sell_pct"]:
            sig.append(("dev_balance_drop", f"(dev balance -{drop:.0f}% vs entry, balance-only signal)"))
    cohort = json.loads(p["cohort"])
    before = int(p["cohort0_sum"])
    after = sum(w["owners"].values())
    gone = sum(1 for o, v in cohort.items() if int(v["raw0"]) > 0 and w["owners"].get(o) == 0)
    peel = (1 - after / before) * 100 if before else 0
    if peel >= WATCH["holders_peel_pct"]:
        sig.append(("holder_balance_drop", f"(entry top-10 owners -{peel:.0f}%, {gone} emptied)"))
    if gone >= WATCH["holders_gone"]:
        sig.append(("holders_emptied", f"({gone} of the entry top-10 owners at zero)"))
    return sig


# ---------------------------------------------------------------- market side
def market_task(positions: list[dict]) -> dict:
    return facts.pools_batch(sorted({p["mint"] for p in positions}))


def market_view(p, pairs):
    """only the pinned pool counts. another pool appearing is reported, never silently adopted."""
    pin = next((x for x in pairs if x["pair"] == p["pool_address"]), None)
    others = [x["pair"] for x in pairs if x["pair"] != p["pool_address"]]
    return {"pin": pin, "others": others}


def market_signals(p, mv, now) -> list[tuple[str, str]]:
    sig = []
    if mv["pin"] is None:
        if p["pool_missing_ticks"] + 1 >= settings.get("POOL_MISSING_CONFIRM_TICKS"):
            sig.append(("pinned_pool_missing", f"(pinned pool {p['pool_address'][:8]} absent; "
                                               f"{'other pools listed: migration suspected' if mv['others'] else 'no pool listed'})"))
        return sig
    price, liq = mv["pin"]["price"], mv["pin"]["liq_usd"]
    if liq < p["liq0"] * (1 - WATCH["liq_drop_pct"] / 100):
        sig.append(("liq_value_drop", f"(pinned pool liquidity value ${liq:,.0f} vs ${p['liq0']:,.0f} at entry)"))
    pct = (price / p["entry_price"] - 1) * 100
    peak = max(p["peak"], price)
    hours = (now - p["opened_at"]) / 3600
    if pct <= EXIT["stop_pct"]:
        sig.append(("stop", f"({pct:+.0f}%)"))
    if not p["took"] and pct >= EXIT["take_pct"]:
        sig.append(("take_profit", f"({pct:+.0f}%)"))
    if p["took"] and price <= peak * (1 - EXIT["trail_pct"] / 100):
        sig.append(("trailing_stop", f"({pct:+.0f}%, {(1 - price / peak) * 100:.0f}% below peak)"))
    if hours >= EXIT["time_stop_hours"] and pct < EXIT["time_stop_min_pct"]:
        sig.append(("time_stop", f"({hours:.1f}h, {pct:+.0f}%)"))
    return sig


def pulse_signals(p, now) -> list[tuple[str, str]]:
    if not p["pulse_valid_until"] or p["pulse_valid_until"] < now:
        return []           # expired or never read: unknown, not dead, not steady
    if p["pulse"] == "dead":
        return [("x_dead", "(last valid X pulse: dead)")]
    if p["pulse"] == "fading" and not p["trimmed_on_fade"]:
        return [("x_fading", "(last valid X pulse: fading)")]
    return []


def choose(signals) -> tuple[str, str, str] | None:
    """full exit beats partial trim. at most one action."""
    d = dict(signals)
    for r in FULL_ORDER:
        if r in d:
            return r, "full", d[r]
    for r in PARTIAL_ORDER:
        if r in d:
            return r, "partial", d[r]
    return None


# ---------------------------------------------------------------- one cycle
class Watcher:
    def __init__(self):
        self.pool = cf.ThreadPoolExecutor(max_workers=2, thread_name_prefix="src")
        self.inflight = {}

    def _submit(self, name, fn, arg):
        f = self.inflight.get(name)
        if f is not None and not f.done():
            return None              # previous read still hung: don't stack another
        f = self.pool.submit(fn, arg)
        self.inflight[name] = f
        return f

    def _result(self, f, deadline):
        if f is None:
            return None, "previous read still in flight"
        try:
            return f.result(timeout=max(0.1, deadline - time.monotonic())), None
        except cf.TimeoutError:
            return None, "deadline exceeded"
        except Exception as e:
            return None, redact(f"{type(e).__name__}: {e}")

    def cycle(self, now=None) -> list[str]:
        now = now or time.time()
        positions = book.open_positions()
        deadline = time.monotonic() + settings.get("SOURCE_DEADLINE_SEC")
        if positions:
            fw = self._submit("wallet", wallet_task, positions)
            fm = self._submit("market", market_task, positions)
            wres, werr = self._result(fw, deadline)
            mres, merr = self._result(fm, deadline)
        else:
            fw = self._submit("wallet", lambda _: rpc.slot(), None)
            wres, werr = self._result(fw, deadline)
            mres, merr = None, None
        with write() as c:
            health(c, "rpc", werr is None, werr, now)
            if positions:
                health(c, "market", merr is None, merr, now)
        for p in positions:
            self._position(p, wres, werr, mres, merr, now)
        if config.PAPER:
            self.execute_paper(now)
        self.post_exit(now)
        with write() as c:
            health(c, "watcher", True, now=now)
        return self.drain_log()

    def _position(self, p, wres, werr, mres, merr, now):
        w = (wres or {}).get("positions", {}).get(p["id"]) if wres else None
        if w is None and werr is None and wres is not None:
            w = {"ok": False, "err": "position missing from wallet batch"}
        pairs = (mres or {}).get(p["mint"]) if mres is not None else None
        mv = market_view(p, pairs) if pairs is not None else None
        sig = wallet_signals(p, w)
        if mv is not None:
            sig += market_signals(p, mv, now)
        sig += pulse_signals(p, now)
        with write() as c:
            cur = q1("SELECT * FROM positions WHERE id=?", (p["id"],), c)
            if not cur or cur["status"] == "closed":
                return
            sets = {}
            # wallet bookkeeping
            if w and (w.get("ok") or w.get("partial")):
                sets.update(cohort=dumps(w["cohort"]), dev_accounts=dumps(w["dev_state"]))
                if w.get("slot"):
                    sets["last_wallet_slot"] = max(w["slot"], cur["last_wallet_slot"] or 0)
            if w and w.get("ok"):
                gap = now - (cur["last_wallet_ok"] or cur["opened_at"])
                sets.update(last_wallet_ok=now, max_wallet_gap=max(cur["max_wallet_gap"], gap))
                if gap > settings.get("GAP_ALERT_SEC"):
                    sets["wallet_gaps"] = cur["wallet_gaps"] + 1
            c.execute("INSERT INTO observations(time,position_id,kind,ok,slot,data) VALUES(?,?,?,?,?,?)",
                      (now, p["id"], "wallet", int(bool(w and w.get("ok"))), (w or {}).get("slot"),
                       dumps({"dev_raw": (w or {}).get("dev_raw"), "owners": (w or {}).get("owners"),
                              "err": werr or (w or {}).get("err"), "commitment": settings.get("RPC_COMMITMENT")})))
            # market bookkeeping
            if mv is not None:
                gap = now - (cur["last_market_ok"] or cur["opened_at"])
                sets.update(last_market_ok=now, max_market_gap=max(cur["max_market_gap"], gap))
                if gap > settings.get("GAP_ALERT_SEC"):
                    sets["market_gaps"] = cur["market_gaps"] + 1
                if mv["pin"]:
                    pr = mv["pin"]["price"]
                    sets.update(mark_price=pr, mark_at=now, peak=max(cur["peak"], pr), valuation="priced",
                                pool_status="ok", pool_missing_ticks=0)
                else:
                    sets.update(pool_missing_ticks=cur["pool_missing_ticks"] + 1,
                                pool_status="migration_suspected" if mv["others"] else "missing",
                                valuation="unpriced" if mv["others"] else "impaired")
                    if cur["pool_status"] == "ok":
                        event(c, "pool", f"{p['symbol']}: pinned pool {p['pool_address']} not listed "
                                         f"({len(mv['others'])} other pools). not switching pools.", "warn",
                              p["id"], p["mint"], {"others": mv["others"]})
                c.execute("INSERT INTO observations(time,position_id,kind,ok,slot,data) VALUES(?,?,?,?,?,?)",
                          (now, p["id"], "market", int(bool(mv["pin"])), None,
                           dumps({"pin": mv["pin"], "others": mv["others"][:10]})))
            else:
                c.execute("INSERT INTO observations(time,position_id,kind,ok,slot,data) VALUES(?,?,?,?,?,?)",
                          (now, p["id"], "market", 0, None, dumps({"err": merr})))
                if cur["mark_at"] and now - cur["mark_at"] > settings.get("PRICE_STALE_SEC") and cur["valuation"] == "priced":
                    sets["valuation"] = "stale"
            if sets:
                c.execute(f"UPDATE positions SET {', '.join(k + '=?' for k in sets)} WHERE id=? AND status!='closed'",
                          (*sets.values(), p["id"]))
            # decide: one action at most, full beats partial, nothing new while a request is open
            act = choose(sig)
            if not act:
                return
            reason, kind, detail = act
            pend = book.pending_requests(c, p["id"])
            if any(r["kind"] == "full" for r in pend):
                return
            if pend and kind == "partial":
                return
            pos = q1("SELECT * FROM positions WHERE id=?", (p["id"],), c)
            book.create_exit(c, pos, reason, kind,
                             1.0 if kind == "full" else (PULSE["fading_sells"] if reason == "x_fading" else EXIT["take_frac"]),
                             detail, (w or {}).get("slot"))

    def execute_paper(self, now):
        """paper fills ONLY here: fresh quote for the exact remaining size, fetched after the decision."""
        for r in book.pending_requests():
            if r["mode"] != "paper":
                continue
            pos = book.position(r["position_id"])
            qty = min(int(r["qty_req_raw"]) - int(r["qty_filled_raw"]), int(pos["qty_raw"]))
            if qty <= 0:
                continue
            try:
                fill = quote.sell(r["mint"], qty)
            except SourceError as e:
                book.note_attempt(r["id"], f"quote unavailable: {e}")
                with write() as c:
                    health(c, "quote", False, str(e), now)
                continue
            with write() as c:
                health(c, "quote", True, now=now)
            mark = pos["mark_price"] if pos["mark_at"] and now - pos["mark_at"] <= settings.get("PRICE_STALE_SEC") else None
            try:
                book.apply_fill(r["id"], qty, fill["usd"], f"paper:{r['id']}", fill["assumptions"]["method"],
                                fill["assumptions"], fill["quote"], mark, decided_at=r["created_at"])
            except (book.DuplicateFill, book.FillRejected) as e:
                book.note_attempt(r["id"], f"fill rejected: {e}")

    def post_exit(self, now):
        """the article's 'fell after we left' claim, observed honestly: pinned pool price at +60 min."""
        win = settings.get("POST_EXIT_OBS_WINDOW_MIN") * 60
        due = q("SELECT * FROM post_exit_obs WHERE status='pending' AND due_at<=?", (now,))
        if not due:
            return
        try:
            data = facts.pools_batch(sorted({d["mint"] for d in due}))
        except SourceError as e:
            data, err = None, str(e)
        with write() as c:
            for d in due:
                pin = next((x for x in (data or {}).get(d["mint"], []) if x["pair"] == d["pool_address"]), None)
                if pin:
                    c.execute("UPDATE post_exit_obs SET status='observed', observed_at=?, price=?, attempts=attempts+1, "
                              "note=? WHERE id=?", (now, pin["price"], "pinned pool, dexscreener priceUsd", d["id"]))
                elif now > d["due_at"] + win:
                    c.execute("UPDATE post_exit_obs SET status='missing', attempts=attempts+1, note=? WHERE id=?",
                              ("source down" if data is None else "pinned pool not listed", d["id"]))
                else:
                    c.execute("UPDATE post_exit_obs SET attempts=attempts+1 WHERE id=?", (d["id"],))

    def drain_log(self) -> list[str]:
        """new events since the last cycle, for the daemon log (alerts are delivered by desk.py alerts)."""
        last = int(ledger.meta("log_cursor", 0))
        rows = q("SELECT id,time,severity,message FROM events WHERE id>? ORDER BY id", (last,))
        if rows:
            with write() as c:
                ledger.set_meta(c, "log_cursor", rows[-1]["id"])
        return [f"[{r['severity']}] {r['message']}" for r in rows]


if __name__ == "__main__":
    # there is NO loop here. the article's 9-minute watch.py run every 10 minutes is retired:
    # the only continuous watcher is watchd.py (bash start.sh / ensure.sh).
    ap = argparse.ArgumentParser(description="watch logic. continuous watching is watchd.py, not this file.")
    ap.add_argument("--once", action="store_true", help="one diagnostic cycle, only when watchd is NOT running")
    a = ap.parse_args()
    if not a.once:
        print("watch.py does not loop. the watcher is watchd.py: cd /workspace/desk && bash start.sh "
              "(status: bash status.sh). for one diagnostic cycle with watchd stopped: python3 watch.py --once")
        raise SystemExit(2)
    import fcntl, os
    lock = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), settings.get("RUN_DIR"), "watchd.lock"), "a+")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)   # hold watchd's lock so it can't start mid-cycle
    except BlockingIOError:
        print("watchd is running; not running a second watcher. use: bash status.sh")
        raise SystemExit(3)
    w = Watcher()
    for e in w.cycle():
        print(time.strftime("%H:%M:%S"), e, flush=True)
    w.pool.shutdown(wait=False, cancel_futures=True)
