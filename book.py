# book.py
# positions, fills and exit requests on top of ledger.py. signals never fill; only a fill does.
#   paper: watch.py's paper path quotes and calls apply_fill(ref="paper:<request id>")
#   live:  watch.py only writes an exit request; YOU sell in your wallet, then confirm:
#          python3 book.py fill <request_id> <qty_tokens> <price_usd> --ref <tx signature>
import argparse, json, sys, time
from decimal import Decimal
import config, settings, ledger
from config import (TICKET_USD, MAX_OPEN, MAX_ENTRIES_PER_DAY, DAILY_LOSS_HALT_USD, COOLDOWN_HOURS)
from ledger import q, q1, write, event
from util import day_bounds, dumps, risk_day


class DuplicateFill(Exception):
    pass


class FillRejected(Exception):
    pass


def mode():
    return "paper" if config.PAPER else "live"


# ---------------------------------------------------------------- reads
def open_positions(c=None):
    return q("SELECT * FROM positions WHERE status IN ('open','closing') ORDER BY id", c=c)


def position(pid, c=None):
    return q1("SELECT * FROM positions WHERE id=?", (pid,), c)


def realized_today(c=None, day=None) -> float:
    a, b = day_bounds(day or risk_day())
    r = q1("SELECT COALESCE(SUM(pnl),0) s FROM trades WHERE time>=? AND time<? AND action!='open'", (a, b), c)
    return float(r["s"])


def entries_today(c=None, day=None) -> int:
    a, b = day_bounds(day or risk_day())
    n = q1("SELECT COUNT(*) n FROM trades WHERE time>=? AND time<? AND action='open'", (a, b), c)["n"]
    n += q1("SELECT COUNT(*) n FROM entry_requests WHERE created_at>=? AND created_at<? AND status='pending'",
            (a, b), c)["n"]
    return n


def watcher_running() -> bool:
    """the watchd flock is the truth: held = a watcher process is alive right now."""
    import fcntl, os
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), settings.get("RUN_DIR"), "watchd.lock")
    try:
        with open(p, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
    except BlockingIOError:
        return True
    except FileNotFoundError:
        return False


def monitoring_problem(c=None, now=None) -> str | None:
    """new entries need a live watcher and a recent wallet read (and market read when holding)."""
    now = now or time.time()
    if not watcher_running():                       # blocks at once on a crash, before the heartbeat ages
        return "monitoring_unhealthy:watcher_down"
    h = {r["source"]: r for r in q("SELECT * FROM health", c=c)}
    w = h.get("watcher")
    if not w or not w["last_ok"] or now - w["last_ok"] > settings.get("HEARTBEAT_STALE_SEC"):
        return "monitoring_unhealthy:watcher"
    r = h.get("rpc")
    if not r or not r["last_ok"] or now - r["last_ok"] > settings.get("RPC_HEALTH_MAX_AGE_SEC"):
        return "monitoring_unhealthy:rpc"
    if open_positions(c):
        m = h.get("market")
        if not m or not m["last_ok"] or now - m["last_ok"] > settings.get("MARKET_HEALTH_MAX_AGE_SEC"):
            return "monitoring_unhealthy:market"
    return None


def entry_gate(c=None) -> str | None:
    """new paper entries need paid research enabled (run/funding.json FUNDED) AND an active measured trial,
    so the trial always starts before its first counted fill. exits never pass through here."""
    import funding
    if funding.blocker():
        return "entries_gated:awaiting_funding"
    if not q1("SELECT 1 x FROM meta WHERE key='trial_start'", (), c):
        return "entries_gated:trial_not_active"
    return None


def guard(mint: str, c=None, now=None) -> str | None:
    """limits. called before any network work AND again inside the entry transaction."""
    now = now or time.time()
    if (g := entry_gate(c)):                                            return g
    if realized_today(c) <= -DAILY_LOSS_HALT_USD:                       return "halted_daily_loss"
    if q1("SELECT 1 FROM positions WHERE mint=? AND status!='closed'", (mint,), c):  return "already_open"
    if q1("SELECT 1 FROM entry_requests WHERE mint=? AND status='pending'", (mint,), c): return "already_pending"
    n_open = len(open_positions(c)) + q1("SELECT COUNT(*) n FROM entry_requests WHERE status='pending'", (), c)["n"]
    if n_open >= MAX_OPEN:                                              return "max_open"
    if entries_today(c) >= MAX_ENTRIES_PER_DAY:                         return "max_entries_today"
    last = q1("SELECT MAX(closed_at) t FROM positions WHERE mint=? AND status='closed'", (mint,), c)
    if last and last["t"] and now - last["t"] < COOLDOWN_HOURS * 3600: return "cooldown"
    if (m := monitoring_problem(c, now)):                               return m
    return None


# ---------------------------------------------------------------- coverage
def coverage(p: dict, now=None, health=None) -> list[dict]:
    """which tripwires can actually fire for this position right now, and why the others can't.
    an inactive rule is listed as inactive: it is never described as protecting the position."""
    now = now or time.time()
    if health is None:
        health = {r["source"]: r for r in q("SELECT * FROM health")}

    def fresh(src, age):
        h = health.get(src)
        return bool(h and h["last_ok"] and now - h["last_ok"] <= age and not h["failures"])
    wallet_ok = fresh("rpc", settings.get("RPC_HEALTH_MAX_AGE_SEC"))
    market_ok = fresh("market", settings.get("MARKET_HEALTH_MAX_AGE_SEC"))
    arm = config.WATCH["dev_arm_pct"]
    cohort = json.loads(p["cohort"]) if p.get("cohort") else {}
    n_coh = sum(1 for v in cohort.values() if int(v["raw0"]) > 0)
    pulse_ok = bool(p.get("pulse_valid_until") and p["pulse_valid_until"] > now)
    out = []

    def add(rule, active, why, source):
        live = active and {"wallet": wallet_ok, "market": market_ok, "x": pulse_ok, "time": True}[source]
        out.append({"rule": rule, "armed": bool(active), "source": source, "live": bool(live),
                    "why": why, "state": "active" if live else ("degraded: " + source + " data stale"
                                                                               if active else "INACTIVE")})
    add("dev_balance_drop", bool(p["dev_armed"]),
        f"dev held {p['dev0_pct']:.3f}% at entry vs arm threshold {arm}%"
        + ("" if p["dev_armed"] else ": rule inactive, does NOT protect this position"), "wallet")
    add("holder_balance_drop", n_coh > 0, f"{n_coh} entry top-10 owners tracked", "wallet")
    add("holders_emptied", n_coh >= config.WATCH["holders_gone"], f"{n_coh} owners tracked, fires at {config.WATCH['holders_gone']}", "wallet")
    add("liq_value_drop", p["liq0"] > 0, f"pinned pool {p['pool_address'][:8]} liq ${p['liq0']:,.0f} at entry", "market")
    add("pinned_pool_missing", True, "pinned pool must stay listed", "market")
    add("stop", True, f"{config.EXIT['stop_pct']}% from entry", "market")
    add("take_profit", not p["took"], "already taken" if p["took"] else f"+{config.EXIT['take_pct']}%", "market")
    add("trailing_stop", bool(p["took"]), f"{config.EXIT['trail_pct']}% below peak"
        + ("" if p["took"] else ": only after take_profit fills"), "market")
    add("time_stop", True, f"{config.EXIT['time_stop_hours']}h and < +{config.EXIT['time_stop_min_pct']}%", "market")
    add("x_dead", pulse_ok, "valid X pulse" if pulse_ok else "no valid X read (pulse off: no xAI budget)", "x")
    add("x_fading", pulse_ok and not p["trimmed_on_fade"], "valid X pulse" if pulse_ok else "no valid X read", "x")
    return out


def coverage_line(p, now=None, health=None) -> str:
    cov = coverage(p, now, health)
    act = [c["rule"] for c in cov if c["live"]]
    off = [f"{c['rule']} ({c['why'] if not c['armed'] else c['state']})" for c in cov if not c["live"]]
    return f"active tripwires: {', '.join(act) or 'NONE'}; not active: {'; '.join(off) or 'none'}"


# ---------------------------------------------------------------- entries
def _insert_position(c, p: dict, qty_raw: int, cost_usd: float, fill_ref: str, method: str,
                     assumptions=None, quote=None, opened=None) -> int:
    if q1("SELECT 1 FROM trades WHERE fill_ref=?", (fill_ref,), c):
        raise DuplicateFill(f"fill {fill_ref} already recorded")
    opened = opened or time.time()
    snap, pin = p["snap"], p["pool"]
    dec = p["decimals"]
    entry_price = cost_usd / (qty_raw / 10 ** dec)
    cur = c.execute(
        "INSERT INTO positions(mint,symbol,mode,status,opened_at,decimals,qty0_raw,qty_raw,cost_usd,entry_price,"
        "peak,mark_price,mark_at,pool_address,pool_dex,pool_quote,liq0,creator,dev_armed,dev0_raw,dev0_pct,"
        "dev_accounts,cohort,cohort0_sum,supply_raw,snapshot_slot,snapshot_at,commitment,last_wallet_slot,"
        "last_wallet_ok,last_market_ok,x_read,entry_check_id,entry_evidence)"
        " VALUES(?,?,?,'open',?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (p["mint"], p["symbol"], mode(), opened, dec, str(qty_raw), str(qty_raw), cost_usd, entry_price,
         entry_price, p.get("price"), p.get("price_at"), pin["pair"], pin.get("dex"), pin.get("quote"),
         pin["liq_usd"], snap["creator"], int(snap["dev0_pct"] >= config.WATCH["dev_arm_pct"]),
         str(snap["dev0_raw"]), snap["dev0_pct"], dumps(snap["dev_accounts"]), dumps(snap["cohort"]),
         str(snap["cohort0_sum"]), str(snap["supply_raw"]), snap["slot_max"], snap.get("at"),
         snap["commitment"], snap["slot_max"], snap.get("at"), p.get("price_at"), p.get("x_read"),
         p.get("check_id"), dumps(p.get("evidence"))))
    pid = cur.lastrowid
    cov = coverage(q1("SELECT * FROM positions WHERE id=?", (pid,), c), health={})
    c.execute("UPDATE positions SET coverage=? WHERE id=?",
              (dumps([{k: x[k] for k in ("rule", "armed", "why")} for x in cov]), pid))
    c.execute("INSERT INTO trades(position_id,mint,symbol,time,action,qty_raw,usd,price,pnl,reason,fill_ref,mode,"
              "method,assumptions,quote,exec_cost_usd) VALUES(?,?,?,?,'open',?,?,?,0,'entry',?,?,?,?,?,?)",
              (pid, p["mint"], p["symbol"], opened, str(qty_raw), cost_usd, entry_price, fill_ref, mode(),
               method, dumps(assumptions), dumps(quote),
               (cost_usd - (qty_raw / 10 ** dec) * p["price"]) if p.get("price") else None))
    event(c, "entry", f"{p['symbol']}: {mode().upper()} BUY ${cost_usd:.2f} @ {entry_price:.10g} "
                      f"(pool {pin['pair']}). dev rule """
                      + (f"ARMED (dev held {snap['dev0_pct']:.3f}% >= {config.WATCH['dev_arm_pct']}%)"
                         if snap['dev0_pct'] >= config.WATCH['dev_arm_pct'] else
                         f"INACTIVE (dev held {snap['dev0_pct']:.3f}% < {config.WATCH['dev_arm_pct']}%): it does not protect "
                         f"this position") + ". armed tripwires: " + ", ".join(x["rule"] for x in cov if x["armed"]),
          position_id=pid, mint=p["mint"])
    return pid


def paper_open(p: dict, fill: dict) -> tuple[int | None, str | None]:
    """commit a paper entry. limits are re-checked under the write lock first."""
    with write() as c:
        if (g := guard(p["mint"], c)):
            return None, g
        if (s := __import__("quote").fresh(fill["quote"], p["decided_at"])):
            return None, "stale_entry_quote:" + s
        pid = _insert_position(c, p, fill["qty_raw"], fill["cost_usd"], f"paper-entry:{p['check_id']}",
                               fill["assumptions"]["method"], fill["assumptions"], fill["quote"])
        return pid, None


def live_entry_request(p: dict) -> tuple[int | None, str | None]:
    with write() as c:
        if (g := guard(p["mint"], c)):
            return None, g
        cur = c.execute("INSERT INTO entry_requests(mint,symbol,created_at,status,payload) VALUES(?,?,?,'pending',?)",
                        (p["mint"], p["symbol"], time.time(), dumps(p)))
        event(c, "entry_request", f"APPROVAL NEEDED: buy ${TICKET_USD} of {p['symbol']} ({p['mint']}) in your own wallet",
              "action", mint=p["mint"])
        return cur.lastrowid, None


def live_add(mint: str, usd: float, price: float, ref: str, qty_ui=None) -> int:
    """you bought by hand. records the actual fill against the pending entry request."""
    with write() as c:
        r = q1("SELECT * FROM entry_requests WHERE mint=? AND status='pending' ORDER BY id DESC", (mint,), c)
        if not r:
            raise FillRejected("no pending entry request for this mint. run enter.py on it first.")
        p = json.loads(r["payload"])
        qty_raw = int(Decimal(str(qty_ui if qty_ui is not None else usd / price)) * 10 ** p["decimals"])
        if qty_raw <= 0 or usd <= 0 or price <= 0:
            raise FillRejected("qty, usd and price must be positive")
        pid = _insert_position(c, p, qty_raw, float(usd), f"manual-entry:{ref}", "manual_fill")
        c.execute("UPDATE entry_requests SET status='filled' WHERE id=?", (r["id"],))
        return pid


# ---------------------------------------------------------------- exits
def create_exit(c, pos: dict, reason: str, kind: str, frac: float, detail: str = "", slot=None) -> int | None:
    """a persistent request to exit. it never changes holdings, pnl or exit flags."""
    if pos["status"] == "closed":
        return None
    qty, qty0 = int(pos["qty_raw"]), int(pos["qty0_raw"])
    want = qty if kind == "full" else min(qty, int(qty0 * frac))
    if want <= 0:
        return None
    if kind == "full":   # one pending full at a time; a cancelled/finished one doesn't block a later one
        if q1("SELECT 1 FROM exit_requests WHERE position_id=? AND kind='full' AND status IN ('pending','partially_filled')",
              (pos["id"],), c):
            return None
        n = q1("SELECT COUNT(*) n FROM exit_requests WHERE position_id=? AND kind='full'", (pos["id"],), c)["n"]
        key = f"{pos['id']}:full:{n}"
    else:                # each partial reason fires at most once per position
        key = f"{pos['id']}:partial:{reason}"
    cur = c.execute("INSERT OR IGNORE INTO exit_requests(position_id,mint,symbol,created_at,reason,kind,frac,"
                    "qty_req_raw,status,mode,decision_slot,detail,dedupe_key) VALUES(?,?,?,?,?,?,?,?,'pending',?,?,?,?)",
                    (pos["id"], pos["mint"], pos["symbol"], time.time(), reason, kind, frac, str(want), mode(),
                     slot, detail, key))
    if not cur.rowcount:
        return None
    rid = cur.lastrowid
    if kind == "full":
        c.execute("UPDATE exit_requests SET status='superseded' WHERE position_id=? AND kind='partial' "
                  "AND status IN ('pending','partially_filled')", (pos["id"],))
        c.execute("UPDATE positions SET status='closing' WHERE id=? AND status='open'", (pos["id"],))
    ui = want / 10 ** pos["decimals"]
    if config.PAPER:
        msg = f"{pos['symbol']}: {reason.upper()} {detail} -> paper exit request #{rid} ({kind}, {ui:.6g} tokens)"
    else:
        msg = (f"{pos['symbol']}: {reason.upper()} {detail} -> SELL NOW in your wallet: {ui:.6g} tokens ({kind}). "
               f"then: python3 book.py fill {rid} <qty_sold> <price_usd> --ref <tx signature>")
    event(c, "exit_request", msg, "action", pos["id"], pos["mint"], {"request_id": rid})
    return rid


def pending_requests(c=None, position_id=None):
    sql = "SELECT * FROM exit_requests WHERE status IN ('pending','partially_filled')"
    args = ()
    if position_id:
        sql += " AND position_id=?"
        args = (position_id,)
    return q(sql + " ORDER BY id", args, c)


def apply_fill(request_id: int, qty_raw: int, usd: float, ref: str, method: str,
               assumptions=None, quote=None, mark=None, decided_at=None) -> dict:
    """the ONLY place holdings, realized pnl and exit flags change after entry. idempotent on ref."""
    with write() as c:
        if q1("SELECT 1 FROM trades WHERE fill_ref=?", (ref,), c):
            raise DuplicateFill(f"fill {ref} already recorded")
        r = q1("SELECT * FROM exit_requests WHERE id=?", (request_id,), c)
        if not r:
            raise FillRejected(f"no exit request {request_id}")
        if r["status"] not in ("pending", "partially_filled"):
            raise FillRejected(f"request {request_id} is {r['status']}")
        pos = position(r["position_id"], c)
        if not pos or pos["status"] == "closed":
            raise FillRejected("position already closed")
        if quote is not None and decided_at is not None:
            if (s := __import__("quote").fresh(quote, decided_at)):
                raise FillRejected("stale quote: " + s)
        remaining = int(r["qty_req_raw"]) - int(r["qty_filled_raw"])
        qty_raw = int(qty_raw)
        if qty_raw <= 0 or qty_raw > remaining or qty_raw > int(pos["qty_raw"]):
            raise FillRejected(f"qty {qty_raw} outside 1..{min(remaining, int(pos['qty_raw']))}")
        if usd < 0:
            raise FillRejected("negative proceeds")
        basis = pos["cost_usd"] * qty_raw / int(pos["qty0_raw"])
        pnl = usd - basis
        left = int(pos["qty_raw"]) - qty_raw
        action = "close" if left == 0 else "partial"
        ui = qty_raw / 10 ** pos["decimals"]
        price = usd / ui
        now = time.time()
        cur = c.execute(
            "INSERT INTO trades(position_id,mint,symbol,time,action,qty_raw,usd,price,pnl,reason,request_id,fill_ref,"
            "mode,method,assumptions,quote,exec_cost_usd) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (pos["id"], pos["mint"], pos["symbol"], now, action, str(qty_raw), usd, price, pnl, r["reason"],
             request_id, ref, pos["mode"], method, dumps(assumptions), dumps(quote),
             (ui * mark - usd) if mark else None))
        filled = int(r["qty_filled_raw"]) + qty_raw
        rstatus = "filled" if filled >= int(r["qty_req_raw"]) else "partially_filled"
        c.execute("UPDATE exit_requests SET qty_filled_raw=?, status=? WHERE id=?", (str(filled), rstatus, request_id))
        sets = {"qty_raw": str(left)}
        if action == "close":
            sets.update(status="closed", closed_at=now)
        elif rstatus == "filled" and r["kind"] == "full":
            sets["status"] = "open"   # a full request filled but tokens remain (manual): keep guarding
        if rstatus == "filled" and r["reason"] == "take_profit":
            sets["took"] = 1
        if rstatus == "filled" and r["reason"] == "x_fading":
            sets["trimmed_on_fade"] = 1
        c.execute(f"UPDATE positions SET {', '.join(k + '=?' for k in sets)} WHERE id=?", (*sets.values(), pos["id"]))
        if action == "close":
            c.execute("UPDATE exit_requests SET status='cancelled', last_error='position closed' "
                      "WHERE position_id=? AND status IN ('pending','partially_filled')", (pos["id"],))
        c.execute("INSERT OR IGNORE INTO post_exit_obs(trade_id,position_id,mint,exit_time,exit_price,due_at,pool_address)"
                  " VALUES(?,?,?,?,?,?,?)", (cur.lastrowid, pos["id"], pos["mint"], now, price,
                                             now + settings.get("POST_EXIT_OBS_MIN") * 60, pos["pool_address"]))
        event(c, "fill", f"{pos['symbol']}: {pos['mode'].upper()} {action} {ui:.6g} tokens for ${usd:.2f} "
                         f"({r['reason']}), pnl ${pnl:+.2f}", "action", pos["id"], pos["mint"])
        return {"trade_id": cur.lastrowid, "pnl": pnl, "action": action, "left_raw": left}


def note_attempt(request_id: int, err: str):
    with write() as c:
        c.execute("UPDATE exit_requests SET attempts=attempts+1, last_attempt=?, last_error=?, unresolved=1 "
                  "WHERE id=? AND status IN ('pending','partially_filled')", (time.time(), err[:300], request_id))


def cancel(request_id: int, why: str):
    with write() as c:
        r = q1("SELECT * FROM exit_requests WHERE id=?", (request_id,), c)
        if not r or r["status"] not in ("pending", "partially_filled"):
            raise FillRejected("nothing pending to cancel")
        c.execute("UPDATE exit_requests SET status='cancelled', last_error=? WHERE id=?", (why, request_id))
        c.execute("UPDATE positions SET status='open' WHERE id=? AND status='closing'", (r["position_id"],))
        event(c, "exit_cancelled", f"request #{request_id} cancelled: {why}", position_id=r["position_id"])


# ---------------------------------------------------------------- CLI
def _cli():
    ap = argparse.ArgumentParser(prog="book.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("add", help="live: you bought by hand")
    a.add_argument("mint"); a.add_argument("usd", type=float); a.add_argument("price", type=float)
    a.add_argument("--qty", type=float, help="tokens received, if you know it exactly")
    a.add_argument("--ref", required=True, help="tx signature or another unique id")
    f = sub.add_parser("fill", help="confirm an exit fill (live), supports partial fills")
    f.add_argument("request_id", type=int); f.add_argument("qty", type=str); f.add_argument("price", type=float)
    f.add_argument("--ref", required=True, help="tx signature; reused refs are rejected")
    f.add_argument("--fee", type=float, default=0.0, help="network/priority fee in USD")
    sub.add_parser("requests", help="pending exit and entry requests")
    sub.add_parser("positions")
    x = sub.add_parser("cancel"); x.add_argument("request_id", type=int); x.add_argument("--why", required=True)
    sub.add_parser("export")
    ns = ap.parse_args()
    if ns.cmd == "add":
        print(f"position {live_add(ns.mint, ns.usd, ns.price, ns.ref, ns.qty)} is in the book; the watcher guards it now")
    elif ns.cmd == "fill":
        r = q1("SELECT * FROM exit_requests WHERE id=?", (ns.request_id,))
        if not r:
            sys.exit("no such request")
        pos = position(r["position_id"])
        qty_raw = int(Decimal(ns.qty) * 10 ** pos["decimals"])
        usd = float(Decimal(ns.qty)) * ns.price - ns.fee
        print(json.dumps(apply_fill(ns.request_id, qty_raw, usd, f"manual:{ns.ref}", "manual_fill",
                                    {"price": ns.price, "fee_usd": ns.fee}), indent=2))
    elif ns.cmd == "requests":
        for r in pending_requests():
            print(json.dumps(r))
        for r in q("SELECT id,mint,symbol,created_at,status FROM entry_requests WHERE status='pending'"):
            print(json.dumps(r))
    elif ns.cmd == "positions":
        for p in open_positions():
            print(json.dumps({k: p[k] for k in ("id", "symbol", "mint", "status", "qty_raw", "cost_usd",
                                                "mark_price", "valuation", "pool_address", "pool_status", "pulse")}))
    elif ns.cmd == "cancel":
        cancel(ns.request_id, ns.why)
    elif ns.cmd == "export":
        print(ledger.export())


if __name__ == "__main__":
    try:
        _cli()
    except (DuplicateFill, FillRejected) as e:
        sys.exit(f"rejected: {e}")
