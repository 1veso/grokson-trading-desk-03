# report.py
# the day (Europe/Berlin) and the trial to date, from desk.db only. no ROI, no "saved by the guard" claims.
# usage: python3 report.py [YYYY-MM-DD]       (scheduled 21:30 Europe/Berlin)
import json, sys, time
from collections import Counter
import config, settings, ledger, book, grok
from util import day_bounds, fmt, risk_day

q, q1 = ledger.q, ledger.q1


def _x_costs(a, b):
    rows = q("SELECT job,status,cost_ticks FROM grok_calls WHERE time>=? AND time<?", (a, b))
    known = sum(r["cost_ticks"] for r in rows if r["cost_ticks"] is not None) / 1e10
    unk = [r for r in rows if r["cost_ticks"] is None]
    st = Counter(r["status"] for r in rows)
    return known, len(unk), len(rows), dict(st)


def section(title, a, b, now):
    L = [f"== {title} =="]
    opened = q("SELECT * FROM trades WHERE action='open' AND time>=? AND time<?", (a, b))
    exits = q("SELECT * FROM trades WHERE action!='open' AND time>=? AND time<?", (a, b))
    buys = q("SELECT COUNT(*) n FROM checks WHERE verdict='BUY' AND time>=? AND time<?", (a, b))[0]["n"]
    checks = q("SELECT reason, reason_class FROM checks WHERE verdict!='BUY' AND time>=? AND time<?", (a, b))
    L.append(f"BUY recommendations {buys}; positions opened {len(opened)}; exit fills {len(exits)} "
             f"({config.PAPER and 'paper' or 'live'} mode)")
    realized = sum(t["pnl"] for t in exits)
    ec = [t["exec_cost_usd"] for t in exits + opened if t["exec_cost_usd"] is not None]
    L.append(f"realized pnl ${realized:+.2f}; execution cost vs mark ${sum(ec):.2f} over {len(ec)} fills "
             f"({len(exits) + len(opened) - len(ec)} fills without a fresh mark)")
    for t in exits:
        L.append(f"  {fmt(t['time'])} {t['symbol']} {t['action']} ${t['usd']:.2f} pnl ${t['pnl']:+.2f} ({t['reason']}, {t['method']})")
    known, unk, n, st = _x_costs(a, b)
    L.append(f"X research: {n} xAI calls {st}; known cost ${known:.4f}; {unk} calls with UNKNOWN cost (not counted as $0)")
    cls = Counter(c["reason_class"] for c in checks)
    top = Counter((c["reason"] or "").split(":")[0] for c in checks).most_common(8)
    L.append(f"rejections {len(checks)} by class {dict(cls)}; top reasons {top}")
    er = Counter(r["reason"] for r in q("SELECT reason FROM exit_requests WHERE created_at>=? AND created_at<?", (a, b)))
    L.append(f"exit requests by signal {dict(er)}")
    obs = q("SELECT * FROM post_exit_obs WHERE exit_time>=? AND exit_time<?", (a, b))
    if obs:
        L.append(f"post-exit +{settings.get('POST_EXIT_OBS_MIN')} min observations (pinned pool price; NOT proven savings, "
                 f"price after we left says nothing about what holding would have done to an actual fill):")
        for o in obs:
            if o["status"] == "observed" and o["exit_price"]:
                L.append(f"  {o['mint'][:8]} exit {o['exit_price']:.6g} -> {o['price']:.6g} "
                         f"({(o['price'] / o['exit_price'] - 1) * 100:+.0f}%)")
            else:
                L.append(f"  {o['mint'][:8]} {o['status']} {o['note'] or ''}")
    return L


def holdings(now):
    L = ["== holdings now =="]
    unreal, unpriced = 0.0, []
    for p in book.open_positions():
        fresh = p["mark_at"] and now - p["mark_at"] <= settings.get("PRICE_STALE_SEC")
        ui = int(p["qty_raw"]) / 10 ** p["decimals"]
        basis = p["cost_usd"] * int(p["qty_raw"]) / int(p["qty0_raw"])
        if fresh and p["mark_price"]:
            u = ui * p["mark_price"] - basis
            unreal += u
            val = f"marked {p['mark_price']:.6g} ({fmt(p['mark_at'])}) unrealized ${u:+.2f} (mark, not an executable quote)"
        else:
            unpriced.append(p["symbol"])
            val = f"{p['valuation'].upper()}: last mark {fmt(p['mark_at']) if p['mark_at'] else 'never'}"
        pulse = p["pulse"] if p["pulse_valid_until"] and p["pulse_valid_until"] > now else "unknown (no valid read)"
        L.append(f"  #{p['id']} {p['symbol']} {p['status']} {ui:.6g} tokens, basis ${basis:.2f}; {val}; X {pulse}; "
                 f"pool {p['pool_status']}; gaps wallet {p['wallet_gaps']} (max {p['max_wallet_gap']:.0f}s) "
                 f"market {p['market_gaps']} (max {p['max_market_gap']:.0f}s)")
        L.append(f"     dev rule {'ARMED' if p['dev_armed'] else 'INACTIVE (does not protect this position)'}: "
                 f"dev {p['dev0_pct']:.3f}% at entry vs {config.WATCH['dev_arm_pct']}% threshold")
        L.append(f"     {book.coverage_line(p, now)}")
    L.append(f"unrealized ${unreal:+.2f} on priced holdings; stale/unpriced: {unpriced or 'none'}")
    pend = book.pending_requests()
    L.append(f"unresolved exit requests: {len(pend)}" + "".join(
        f"\n  #{r['id']} {r['symbol']} {r['reason']} {r['kind']} attempts {r['attempts']} last error {r['last_error']}"
        for r in pend))
    return L


def run(day=None):
    now = time.time()
    day = day or risk_day()
    a, b = day_bounds(day)
    first = q1("SELECT MIN(t) t FROM (SELECT MIN(time) t FROM trades UNION SELECT MIN(time) FROM checks "
               "UNION SELECT MIN(time) FROM grok_calls)")["t"]
    L = [f"DEV WATCH report {day} (Europe/Berlin day), generated {fmt(now)}; mode {'PAPER' if config.PAPER else 'LIVE'}"]
    import desk
    L.append(desk.trial_line(now))
    L.append(desk.xai_line())
    mp = book.monitoring_problem()
    L.append(f"monitoring: {'entries BLOCKED (' + mp + ')' if mp else 'healthy'}")
    s = grok.spent_today()
    bud = settings.get("XAI_DAILY_BUDGET_USD")
    L.append(f"xAI budget: {'not approved, all paid research refused' if bud is None else f'${bud}/day'}; "
             f"committed today ${s['committed_usd']:.2f} = known billed ${s['known_usd']:.2f} + reserved for "
             f"{s['executing_today']} executing ${s['executing_usd']:.2f} + unresolved (no reported cost, counted at "
             f"reserve) {s['unresolved_calls']} calls ${s['unresolved_usd']:.2f}")
    L += section("today", a, b, now)
    tr = desk.trial_info()
    if tr:
        L += section(f"measured 7-day trial to date (since activation {fmt(tr['start'])})", tr["start"], now + 1, now)
    if first:
        co = desk.commissioning_info()
        L += section(f"all history incl. commissioning/monitoring (since first record {fmt(first)})"
                     if co else f"all history (since first record {fmt(first)})", first, now + 1, now)
    L += holdings(now)
    L.append("no ROI or profitability figure is reported: sample too small and paper fills are modelled, not executed.")
    out = "\n".join(L)
    print(out)
    return out


if __name__ == "__main__":
    import jobs
    a = jobs.cli(extra=lambda ap: ap.add_argument("day", nargs="?", default=None, help="YYYY-MM-DD (Europe/Berlin)"))
    raise SystemExit(jobs.main("report", lambda: (run(a.day), "report printed")[1],
                               trigger=a.trigger, routine_id=a.routine_id))
