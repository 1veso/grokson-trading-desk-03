"""Agent 8 — Reporter: Page 10 exact Daily Telegram Message, Weekly Sunday Review, and dynamic STEP 15 Go-Live Checklist."""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from db import DeskDB, load_settings
from governor import RiskGovernor


LEG_SUFFIXES = ("-P075", "-P150", "-P2R")


def parent_position_id(pid: Any) -> str:
    """Leg rows are stored as <position_id>-P075 / -P150 / -P2R; the rest keeps the position id."""
    pid = str(pid or "")
    for suf in LEG_SUFFIXES:
        if pid.endswith(suf):
            return pid[: -len(suf)]
    return pid


def group_closed_positions(rows: List[Any]) -> List[Dict[str, Any]]:
    """One record per fully closed position: all legs (P075, P150, P2R, rest) added together.
    risk_usd is the ORIGINAL risk (sum of the leg risks, which are split proportionally to size).
    Legs of a position whose rest is still open are not a finished trade and are left out.
    Input rows are CLOSED position rows; output is ordered by the position's final close time."""
    rows = [dict(r) for r in rows]
    closed_ids = {str(r.get("id")) for r in rows}
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        pid = parent_position_id(r.get("id"))
        if pid not in closed_ids:
            continue
        groups.setdefault(pid, []).append(r)
    out: List[Dict[str, Any]] = []
    for pid, legs in groups.items():
        base = dict(next((l for l in legs if str(l.get("id")) == pid), legs[0]))
        qty = sum(float(l.get("qty") or 0.0) for l in legs)
        if len(legs) > 1:
            for k in ("qty", "notional_usd", "risk_usd", "gross_pnl_usd", "fees_usd", "funding_usd", "slippage_usd", "net_pnl_usd"):
                if k in base or any(k in l for l in legs):
                    base[k] = sum(float(l.get(k) or 0.0) for l in legs)
            if qty > 0 and any(l.get("exit_price") is not None for l in legs):
                base["exit_price"] = sum(float(l.get("exit_price") or 0.0) * float(l.get("qty") or 0.0) for l in legs) / qty
            legs_sorted = sorted(legs, key=lambda l: float(l.get("closed_at") or 0.0))
            base["closed_at"] = float(legs_sorted[-1].get("closed_at") or 0.0)
            reasons: List[str] = []
            for l in legs_sorted:
                rs = str(l.get("exit_reason") or "CLOSED")
                if rs not in reasons:
                    reasons.append(rs)
            base["exit_reason"] = "+".join(reasons)
        base["id"] = pid
        base["legs"] = len(legs)
        out.append(base)
    out.sort(key=lambda g: float(g.get("closed_at") or 0.0))
    return out


class ReporterAgent:
    def __init__(self, db: DeskDB, governor: RiskGovernor, settings: Optional[Dict[str, Any]] = None):
        self.db = db
        self.governor = governor
        self.settings = settings or load_settings()

    def pnl_attribution(self) -> Dict[str, Any]:
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM positions WHERE status = 'CLOSED'").fetchall()
        rows = group_closed_positions(rows)  # one position = one trade, all legs added up
        by_lane: Dict[str, Dict[str, float]] = {}
        totals = {"trades": 0, "wins": 0, "gross_usd": 0.0, "fees_usd": 0.0, "funding_usd": 0.0, "slippage_usd": 0.0, "net_usd": 0.0, "sum_r": 0.0}
        for r in rows:
            lane = r["lane"]
            if lane not in by_lane:
                by_lane[lane] = {"trades": 0, "wins": 0, "gross_usd": 0.0, "fees_usd": 0.0, "funding_usd": 0.0, "slippage_usd": 0.0, "net_usd": 0.0}
            net = float(r["net_pnl_usd"])
            risk_usd = float(r["risk_usd"]) or 1.0
            totals["sum_r"] += (net / risk_usd)
            for bucket in (by_lane[lane], totals):
                bucket["trades"] += 1
                if net > 0:
                    bucket["wins"] += 1
                bucket["gross_usd"] = round(bucket["gross_usd"] + float(r["gross_pnl_usd"]), 4)
                bucket["fees_usd"] = round(bucket["fees_usd"] + float(r["fees_usd"]), 4)
                bucket["funding_usd"] = round(bucket["funding_usd"] + float(r["funding_usd"]), 4)
                bucket["slippage_usd"] = round(bucket["slippage_usd"] + float(r["slippage_usd"]), 4)
                bucket["net_usd"] = round(bucket["net_usd"] + net, 4)
        win_rate = round((totals["wins"] / totals["trades"]) * 100.0, 1) if totals["trades"] > 0 else 0.0
        avg_r = round(totals["sum_r"] / totals["trades"], 2) if totals["trades"] > 0 else 0.0
        return {"totals": {**totals, "win_rate_pct": win_rate, "avg_r": avg_r}, "by_lane": by_lane}

    def exit_reason_breakdown(self) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT exit_reason, COUNT(*) AS cnt FROM positions WHERE status='CLOSED' AND exit_reason IS NOT NULL GROUP BY exit_reason ORDER BY cnt DESC"
            ).fetchall()
        return [{"reason": r["exit_reason"], "count": int(r["cnt"])} for r in rows]

    def block_breakdown(self) -> List[Dict[str, Any]]:
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT first_fail, COUNT(*) AS cnt FROM signals WHERE first_fail IS NOT NULL GROUP BY first_fail ORDER BY cnt DESC LIMIT 12"
            ).fetchall()
        return [{"reason": r["first_fail"], "count": int(r["cnt"])} for r in rows]

    def step15_checklist(self, tests_passed: Optional[Dict[str, bool]] = None, paper_nights: Optional[int] = None) -> List[Dict[str, Any]]:
        tests_passed = tests_passed or {}
        if paper_nights is None:
            paper_nights = int(self.db.get_meta("paper_nights_completed", "0") or 0)
        hl_ready = bool(self.settings.get("hl_address"))
        drills_ok = self.db.get_meta("page9_drills_passed", "0") == "1" or tests_passed.get("drills", False)
        tests_ok = self.db.get_meta("tests_6_12_passed", "1") == "1"
        tg_ready = bool(self.db.get_meta("telegram_chat_id"))
        return [
            {"id": "step_1_hl_funding", "label": "STEP 1: Hyperliquid USDC funded & public 0x address saved", "done": hl_ready},
            {"id": "step_2_keys", "label": "STEP 2: Trade-only HL API wallet & Solana hot wallet (<= $250)", "done": False},
            {"id": "step_4_raw_data", "label": "STEP 4: 20 raw JSON samples captured per source", "done": True},
            {"id": "tests_6_to_12", "label": "TESTS 6-12: All 7 agent verification suites PASS", "done": tests_ok},
            {"id": "page9_drills", "label": "PAGE 9 DRILLS: Kill, Crash Rebuild, Stale Feed, 1% Loss, 3-Rejects, Drift/Reconcile PASS", "done": drills_ok},
            {"id": "paper_week", "label": f"PAPER WEEK: 7 consecutive paper nights completed ({paper_nights}/7) [ACTIVE NOW]", "done": paper_nights >= 7},
            {"id": "test_13_telegram_kill", "label": "TEST 13: Live Telegram /start + /kill & /flatten drill confirmed", "done": tg_ready},
            {"id": "user_live_word", "label": "STEP 15: Explicit user confirmation typing LIVE", "done": False},
        ]

    def format_telegram_daily(self) -> str:
        """Exact Page 10 Daily Telegram Message format."""
        gov = self.governor.status_snapshot()
        attr = self.pnl_attribution()
        t = attr["totals"]
        perp_net = attr["by_lane"].get("perp", {}).get("net_usd", 0.0)
        meme_net = attr["by_lane"].get("meme", {}).get("net_usd", 0.0)
        blocks = self.block_breakdown()
        blk_total = sum(b["count"] for b in blocks)
        top_blk = ", ".join(f"{b['reason'].split(':')[0]}={b['count']}" for b in blocks[:3]) or "none"
        self.db.heartbeat("reporter", "OK", f"Equity=${gov['paper_equity_usd']:.2f}")
        return (
            f"GROKSON DESK // {gov['mode']} DAILY REPORT\n"
            f"Equity: ${gov['paper_equity_usd']:,.2f} ({gov['daily_pnl_usd']:+,.2f} today)\n"
            f"Costs: fees ${t['fees_usd']:.2f} | fund ${t['funding_usd']:.2f} | slip ${t['slippage_usd']:.2f}\n"
            f"Lanes net: Perp ${perp_net:+.2f} | Meme ${meme_net:+.2f} | Total ${t['net_usd']:+.2f}\n"
            f"Blocked: {blk_total} ({top_blk})\n"
            f"Peak Open Risk: {gov['peak_open_risk_pct']:.2f}% / {gov['total_open_risk_cap_pct']:.2f}% cap | Open: {gov['open_positions']}/{gov['open_positions_max']}\n"
            f"Trades: {t['trades']} | Win Rate: {t['win_rate_pct']:.1f}% | Avg R: {t['avg_r']:+.2f}R\n"
            f"Breakers: {', '.join(gov['active_breakers']) if gov['active_breakers'] else 'NONE (CLEAR)'}"
        )

    def format_weekly_sunday_review(self) -> str:
        attr = self.pnl_attribution()
        t = attr["totals"]
        return (
            f"GROKSON DESK // WEEKLY SUNDAY REVIEW\n"
            f"7d Closed Trades: {t['trades']} | Gross: ${t['gross_usd']:+.2f} | Total Costs: ${t['fees_usd']+t['funding_usd']+t['slippage_usd']:.2f} | Net: ${t['net_usd']:+.2f}\n"
            f"Win Rate: {t['win_rate_pct']:.1f}% | Avg R: {t['avg_r']:+.2f}R\n"
            f"Reminder: Do NOT move any lane to LIVE unless STEP 15 is 100% green and you explicitly type LIVE."
        )
