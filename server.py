"""Local HTTP telemetry & Neon New-Wave Retro Desktop HUD server bound strictly to 127.0.0.1:8788."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qs, unquote, urlparse

import requests

from db import DATA_DIR, DESK_ROOT, KILL_FILE, DeskDB, apply_strategy_overrides, get_strategy_overrides, load_settings
DB_PATH = DATA_DIR / "desk.db"
from governor import RiskGovernor
from agents.monitor import MonitorAgent
from agents.reporter import ReporterAgent, group_closed_positions
from controls import ManualCloseError, build_go_live_guard, build_strategy_config, get_strategy_presets_list, handle_control_go_live, handle_control_lift_daily_loss, handle_control_pause, handle_control_strategy, manual_close_position
from payouts import execute_payout, get_payout_status
import tax

STATIC_INDEX = DESK_ROOT / "static" / "index.html"
SNAPSHOT_FILE = DATA_DIR / "live_snapshot.json"
HOST = os.getenv("DESK_HOST", "127.0.0.1")
PORT = int(os.environ.get("DESK_PORT", "8788"))
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_MIDS_TTL_S = 1.5
HL_MIDS_STALE_MS = 10000
PERP_TAPE_MAJORS = ("BTC", "ETH", "SOL", "HYPE")

AGENT_ORDER = ["scout", "verifier", "lab", "cost", "planner", "executor", "monitor", "reporter"]

_MIDS_LOCK = threading.Lock()
_MIDS_CACHE: Dict[str, Any] = {"mids": {}, "updated_at": 0.0, "ok": False}
_HL_SESSION = requests.Session()
_HL_SESSION.headers.update({"User-Agent": "grokson-hud/2.0", "Content-Type": "application/json"})


def _refresh_hl_mids_once() -> None:
    try:
        resp = _HL_SESSION.post(HL_INFO_URL, json={"type": "allMids"}, timeout=3.0)
        if resp.status_code == 200:
            raw = resp.json()
            if isinstance(raw, dict):
                parsed = {}
                for k, v in raw.items():
                    try:
                        parsed[str(k).upper()] = float(v)
                    except (TypeError, ValueError):
                        pass
                with _MIDS_LOCK:
                    _MIDS_CACHE["mids"] = parsed
                    _MIDS_CACHE["updated_at"] = time.time()
                    _MIDS_CACHE["ok"] = True
    except Exception:
        pass


def _mids_poller_loop() -> None:
    while True:
        _refresh_hl_mids_once()
        time.sleep(HL_MIDS_TTL_S)


def get_cached_mids() -> Dict[str, Any]:
    with _MIDS_LOCK:
        return {
            "mids": dict(_MIDS_CACHE["mids"]),
            "updated_at": _MIDS_CACHE["updated_at"],
            "ok": _MIDS_CACHE["ok"],
        }


def _ro_connect() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, timeout=2.0)
    conn.row_factory = sqlite3.Row
    return conn


def _normalize_fail_reason(reason: str) -> str:
    if not reason:
        return "unknown"
    head = reason.split(":", 1)[0].strip()
    return head or reason[:32]


def _signal_reason(s: sqlite3.Row, verdict: str, payload: Dict[str, Any]) -> str:
    base = str(s["first_fail"] or ("ALL_GATES_PASSED" if verdict == "PASS" else "BLOCKED"))
    outcome = payload.get("entry_outcome") if isinstance(payload, dict) else None
    if verdict == "PASS" and str(s["lane"] or "") == "meme" and isinstance(outcome, dict) and outcome.get("status"):
        st = str(outcome.get("status")).upper()
        why = str(outcome.get("reason") or "")
        if st == "EXECUTED":
            return f"{base} -> OPENED"
        return f"{base} -> NOT OPENED: {why or st}"
    return base


def _format_signal_row(s: sqlite3.Row) -> Dict[str, Any]:
    st = str(s["status"] or "NEAR_MISS").upper()
    verdict = "PASS" if st == "PASS" else "BLOCK"
    payload: Dict[str, Any] = {}
    if "payload_json" in s.keys() and s["payload_json"]:
        try:
            raw_payload = json.loads(s["payload_json"])
            if isinstance(raw_payload, dict):
                payload = raw_payload
        except Exception:
            payload = {}
    return {
        "id": int(s["id"]),
        "ts": float(s["ts"] or 0.0),
        "lane": str(s["lane"] or ""),
        "symbol": str(s["symbol"] or ""),
        "mint": s["mint"] or "",
        "close_price": float(s["close_price"] or 0.0),
        "rel_vol": round(float(s["rel_vol"] or 0.0), 2),
        "spread_bp": round(float(s["spread_bp"] or 0.0), 2),
        "rank_score": round(float(s["rank_score"] or 0.0), 2),
        "status": st,
        "verdict": verdict,
        "trigger_tag": payload.get("trigger_tag"),
        "copy_tag": payload.get("copy_tag"),
        "copy_signal_wallets": int(payload.get("copy_signal_wallets") or 0),
        "reason": _signal_reason(s, verdict, payload),
    }


def query_signals(
    limit: int = 100,
    offset: int = 0,
    verdict: str = "ALL",
    lane: str = "ALL",
    q: str = "",
) -> Dict[str, Any]:
    limit = max(1, min(500, int(limit)))
    offset = max(0, int(offset))
    verdict_up = str(verdict or "ALL").strip().upper()
    if verdict_up not in ("ALL", "PASS", "BLOCK"):
        verdict_up = "ALL"
    lane_up = str(lane or "ALL").strip().upper()
    if lane_up not in ("ALL", "PERP", "MEME"):
        lane_up = "ALL"
    q_clean = str(q or "").strip()

    where_clauses: List[str] = []
    params: List[Any] = []

    if verdict_up == "PASS":
        where_clauses.append("UPPER(COALESCE(status, '')) = 'PASS'")
    elif verdict_up == "BLOCK":
        where_clauses.append("UPPER(COALESCE(status, '')) != 'PASS'")

    if lane_up == "PERP":
        where_clauses.append("LOWER(COALESCE(lane, '')) = 'perp'")
    elif lane_up == "MEME":
        where_clauses.append("LOWER(COALESCE(lane, '')) = 'meme'")

    if q_clean:
        like = f"%{q_clean.lower()}%"
        where_clauses.append(
            "("
            "LOWER(COALESCE(symbol, '')) LIKE ? OR "
            "LOWER(COALESCE(mint, '')) LIKE ? OR "
            "LOWER(COALESCE(first_fail, '')) LIKE ? OR "
            "LOWER(CASE WHEN UPPER(COALESCE(status, '')) = 'PASS' THEN 'all_gates_passed' ELSE 'blocked' END) LIKE ?"
            ")"
        )
        params.extend([like, like, like, like])

    where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""

    with _ro_connect() as conn:
        total_all = int(conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0])
        total_filtered = int(
            conn.execute(f"SELECT COUNT(*) FROM signals{where_sql}", params).fetchone()[0]
        )
        rows = conn.execute(
            f"""
            SELECT id, ts, lane, symbol, mint, close_price, rel_vol, spread_bp, rank_score, status, first_fail, payload_json
            FROM signals{where_sql}
            ORDER BY id DESC
            LIMIT ? OFFSET ?
            """,
            [*params, limit, offset],
        ).fetchall()

    signals = [_format_signal_row(r) for r in rows]
    return {
        "total_all": total_all,
        "total_filtered": total_filtered,
        "offset": offset,
        "limit": limit,
        "has_more": (offset + len(signals)) < total_filtered,
        "signals": signals,
    }


def _meme_ab_summary() -> Dict[str, Any]:
    try:
        import ab_shadow
        with _ro_connect() as conn:
            return ab_shadow.summary(conn)
    except Exception as exc:
        return {"error": str(exc)[:120]}


def _smart_wallets_stats() -> Dict[str, Any]:
    try:
        import smart_wallets
        with _ro_connect() as conn:
            return smart_wallets.get_stats(conn)
    except Exception as exc:
        return {"error": str(exc)[:120]}


def _copy_signals_state(limit: int = 12) -> Dict[str, Any]:
    try:
        import copy_signals
        with _ro_connect() as conn:
            return copy_signals.get_copy_signals_state(conn, limit=limit)
    except Exception as exc:
        return {
            "watched_wallets": 0,
            "last_poll_ts": 0.0,
            "total_detections": 0,
            "kolscan_last_refresh_ts": 0.0,
            "recent": [],
            "error": str(exc)[:120],
        }


def _payout_status(settings: Dict[str, Any]) -> Dict[str, Any]:
    try:
        with _ro_connect() as conn:
            return get_payout_status(conn, settings, fetch_live_balance=False)
    except Exception as exc:
        return {
            "mode": str(settings.get("mode", "PAPER")).upper(),
            "solana_destination_configured": False,
            "solana_destination_masked": "NOT SET",
            "sol_reserve_sol": 1.0,
            "paper_equity": float(settings.get("paper_equity", 10000.0)),
            "paper_base_usd": float(settings.get("paper_equity", 10000.0)),
            "paper_swept_usd": 0.0,
            "paper_available_usd": 0.0,
            "recent_payouts": [],
            "error": str(exc)[:120],
        }


def compute_position_leverage(
    lane: str,
    notional_usd: float,
    equity_usd: float,
    perp_leverage: float = 20.0,
) -> Dict[str, float]:
    """Compute applied account leverage, exchange margin leverage, and margin used for a position."""
    is_perp = str(lane or "").lower() == "perp"
    margin_lev = float(perp_leverage) if is_perp else 1.0
    if margin_lev <= 0.0:
        margin_lev = 1.0
    notional = float(notional_usd or 0.0)
    eq = float(equity_usd or 0.0)
    margin_usd = round(notional / margin_lev, 2)
    applied_lev = round(notional / eq, 2) if eq > 0.0 else 0.0
    return {
        "applied_leverage": applied_lev,
        "margin_leverage": round(margin_lev, 2),
        "margin_usd": margin_usd,
    }


def _perp_scale_levels(r: Any, side: str, entry_px: float, r_unit: float, settings: Dict[str, Any], closed_leg_ids: set) -> Dict[str, Any]:
    """Scale-out levels (+0.75R, +1.5R) for an open perp and whether each leg is already sold."""
    pe = settings.get("perp_exit") or {}
    if not bool(pe.get("scale_out_enabled", False)) or r_unit <= 0:
        return {}
    sgn = -1.0 if side == "SHORT" else 1.0
    levels = []
    for lvl_r, frac, suffix in (
        (float(pe.get("scale_out_1_r", 0.75)), float(pe.get("scale_out_1_fraction", 0.30)), "P075"),
        (float(pe.get("scale_out_2_r", 1.5)), float(pe.get("scale_out_2_fraction", 0.50)), "P150"),
    ):
        levels.append({
            "r": lvl_r,
            "fraction": frac,
            "price": round(entry_px + sgn * lvl_r * r_unit, 6),
            "sold": f"{r['id']}-{suffix}" in closed_leg_ids,
        })
    return {"scale_out_levels": levels}


def compute_promotion_check(closed_rows: List[Any]) -> Dict[str, Any]:
    """Paper Week promotion robustness check: drop-best-3 winners and 2x slippage stress test."""
    net_pnls = [float(r["net_pnl_usd"] or 0.0) for r in closed_rows]
    slippages = [float((r["slippage_usd"] if "slippage_usd" in r.keys() else 0.0) or 0.0) if hasattr(r, "keys") else float(r.get("slippage_usd") or 0.0) for r in closed_rows]
    total_net = round(sum(net_pnls), 4)
    total_slip = round(sum(slippages), 4)
    wins_desc = sorted((p for p in net_pnls if p > 0.0), reverse=True)
    top3_sum = sum(wins_desc[:3])
    drop_best_3 = round(total_net - top3_sum, 4)
    stress_2x_slip = round(total_net - total_slip, 4)
    return {
        "closed_trades": len(closed_rows),
        "meaningful": len(closed_rows) >= 4,
        "total_net_usd": total_net,
        "total_slippage_usd": total_slip,
        "drop_best_3_net_usd": drop_best_3,
        "stress_2x_slippage_net_usd": stress_2x_slip,
    }


_TAX_BACKFILLED_DBS: set[str] = set()


def _ensure_tax_backfilled(db: DeskDB, settings: Dict[str, Any]) -> None:
    key = str(getattr(db, "db_path", DB_PATH))
    if key in _TAX_BACKFILLED_DBS:
        return
    try:
        tax.backfill_closed_positions(db, settings)
        _TAX_BACKFILLED_DBS.add(key)
    except Exception:
        pass


def _tax_summary_state(
    settings: Dict[str, Any],
    *,
    mode: Optional[str] = None,
    year: Optional[int] = None,
) -> Dict[str, Any]:
    try:
        db = DeskDB(DB_PATH)
        _ensure_tax_backfilled(db, settings)
        return tax.get_tax_summary(db, settings, mode=mode, year=year)
    except Exception as exc:
        eff_mode = str(mode or settings.get("mode", "PAPER")).upper()
        return {
            "disclaimer": tax.DISCLAIMER,
            "mode": eff_mode,
            "tax_year": int(year) if year is not None else tax.tax_year_berlin(),
            "usd_eur_rate": float((settings.get("tax") or {}).get("fallback_usd_eur_rate", 0.92)),
            "fx_source": "fallback",
            "buckets": {},
            "totals": {"trades": 0, "net_pnl_usd": 0.0, "net_pnl_eur": 0.0, "estimated_tax_eur": 0.0, "net_after_tax_eur": 0.0},
            "recent": [],
            "error": str(exc),
        }


def build_live_state() -> Dict[str, Any]:
    now = time.time()
    settings = load_settings()
    mids_info = get_cached_mids()
    mids = mids_info["mids"]

    start_equity = float(settings.get("paper_equity", 10000.0))
    mode = str(settings.get("mode", "PAPER")).upper()

    with _ro_connect() as conn:
        meta_rows = conn.execute("SELECT key, value FROM meta").fetchall()
        meta = {r["key"]: r["value"] for r in meta_rows}
        apply_strategy_overrides(settings, meta)

        # Open/active positions + stop order status (all non-CLOSED rows, newest first)
        pos_rows = conn.execute(
            """
            SELECT p.*, o.status AS stop_order_status, t.cost_bp AS ticket_cost_bp
            FROM positions p
            LEFT JOIN orders o ON o.cloid = p.stop_cloid
            LEFT JOIN tickets t ON t.id = p.ticket_id
            WHERE UPPER(COALESCE(p.status, '')) != 'CLOSED'
            ORDER BY p.opened_at DESC, p.rowid DESC
            """
        ).fetchall()

        closed_rows = conn.execute(
            """
            SELECT id, ticket_id, symbol, lane, venue, side, opened_at, closed_at,
                   entry_price, exit_price, stop_price, target_price, r_unit, qty,
                   notional_usd, risk_usd, bars_held, max_bars,
                   gross_pnl_usd, fees_usd, funding_usd, slippage_usd, net_pnl_usd, exit_reason
            FROM positions
            WHERE status = 'CLOSED'
            ORDER BY closed_at ASC
            """
        ).fetchall()

        hb_rows = conn.execute("SELECT agent, ts, status, detail FROM heartbeats").fetchall()
        hb_map = {r["agent"]: dict(r) for r in hb_rows}

        sig_count = int(conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0])
        evt_count = int(conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])

        sig_rows = conn.execute(
            """
            SELECT id, ts, lane, symbol, mint, close_price, rel_vol, spread_bp, rank_score, status, first_fail, payload_json
            FROM signals
            ORDER BY id DESC
            LIMIT 25
            """
        ).fetchall()

        pend_rows = conn.execute(
            "SELECT lane, risk_pct FROM tickets WHERE status IN ('APPROVED', 'PENDING')"
        ).fetchall()

        fail_rows = conn.execute(
            "SELECT first_fail FROM signals WHERE first_fail IS NOT NULL AND first_fail != ''"
        ).fetchall()

        evt_rows = conn.execute(
            """
            SELECT id, ts, agent, level, event_type, symbol, message
            FROM events
            ORDER BY id DESC
            LIMIT 12
            """
        ).fetchall()

        # Meme discovery & tripwire telemetry
        meme_total = int(conn.execute("SELECT COUNT(*) FROM signals WHERE lane='meme'").fetchone()[0])
        meme_unique = int(
            conn.execute("SELECT COUNT(DISTINCT COALESCE(mint, symbol)) FROM signals WHERE lane='meme'").fetchone()[0]
        )
        meme_last_row = conn.execute("SELECT MAX(ts) FROM signals WHERE lane='meme'").fetchone()
        meme_last_ts = float(meme_last_row[0]) if meme_last_row and meme_last_row[0] else 0.0
        meme_rug_blocks = int(
            conn.execute(
                "SELECT COUNT(*) FROM signals WHERE lane='meme' AND LOWER(COALESCE(first_fail,'')) LIKE '%rug%'"
            ).fetchone()[0]
        )
        meme_liq_blocks = int(
            conn.execute(
                "SELECT COUNT(*) FROM signals WHERE lane='meme' AND LOWER(COALESCE(first_fail,'')) LIKE '%liq%'"
            ).fetchone()[0]
        )
        meme_brk_blocks = int(
            conn.execute(
                "SELECT COUNT(*) FROM signals WHERE lane='meme' AND LOWER(COALESCE(first_fail,'')) LIKE '%breakout%'"
            ).fetchone()[0]
        )
        meme_pass = int(
            conn.execute("SELECT COUNT(*) FROM signals WHERE lane='meme' AND status='PASS'").fetchone()[0]
        )

        tripwire_counts = {"DEV_SOLD": 0, "HOLDERS_EXIT": 0, "LP_PULLED": 0, "POOL_GONE": 0}
        for key in list(tripwire_counts.keys()):
            c_pos = int(
                conn.execute(
                    "SELECT COUNT(*) FROM positions WHERE UPPER(COALESCE(exit_reason,'')) LIKE ?",
                    (f"%{key}%",),
                ).fetchone()[0]
            )
            c_evt = int(
                conn.execute(
                    "SELECT COUNT(*) FROM events WHERE UPPER(COALESCE(event_type,'')) LIKE ? OR UPPER(COALESCE(message,'')) LIKE ?",
                    (f"%{key}%", f"%{key}%"),
                ).fetchone()[0]
            )
            tripwire_counts[key] = max(c_pos, c_evt)

    # Compute live mark-to-market positions
    positions: List[Dict[str, Any]] = []
    total_unrealized_pnl = 0.0
    total_net_unrealized = 0.0
    total_open_risk_pct = 0.0
    try:
        meme_marks = json.loads(meta.get("meme_marks_json") or "{}")
    except Exception:
        meme_marks = {}
    pexit = settings.get("perp_exit") or {}
    perp_tp_r = float(pexit.get("take_profit_r", 0.0) or 0.0)
    any_unarmed_stop = False

    def _safe_copy_meta(raw: Any) -> Dict[str, Any]:
        if not raw:
            return {"copy_tag": None, "copy_signal_wallets": 0}
        try:
            d = json.loads(raw) if isinstance(raw, str) else raw
            if not isinstance(d, dict):
                return {"copy_tag": None, "copy_signal_wallets": 0}
            return {
                "copy_tag": d.get("copy_tag"),
                "copy_signal_wallets": int(d.get("copy_signal_wallets") or 0),
            }
        except Exception:
            return {"copy_tag": None, "copy_signal_wallets": 0}

    closed_leg_ids = {str(cr["id"]) for cr in closed_rows}
    for r in pos_rows:
        sym = str(r["symbol"] or "").upper()
        clean_sym = sym.replace("-PERP", "").replace("-USD", "")
        entry_px = float(r["entry_price"] or 0.0)
        stop_px = float(r["stop_price"] or 0.0)
        target_px = float(r["target_price"] or 0.0)
        qty = float(r["qty"] or 0.0)
        r_unit = float(r["r_unit"] or 0.0)
        side = str(r["side"] or "LONG").upper()
        pos_status = str(r["status"] or "OPEN").upper()
        # Hyperliquid perp mids apply ONLY to perp-lane positions; a Solana meme
        # sharing a ticker (WIF, PUMP, ...) must never be marked at the perp price.
        price_status = ""
        if str(r["lane"] or "").lower() == "perp":
            mark_px = mids.get(clean_sym, mids.get(sym, entry_px))
            is_live_mark = (clean_sym in mids) or (sym in mids)
        else:
            mm = meme_marks.get(r["id"]) or {}
            price_status = str(mm.get("price_status") or "")
            is_live_mark = (
                not price_status
                and float(mm.get("px") or 0.0) > 0
                and time.time() - float(mm.get("ts") or 0.0) < 60.0
            )
            mark_px = float(mm["px"]) if float(mm.get("px") or 0.0) > 0 else entry_px

        if side == "SHORT":
            unrl = (entry_px - mark_px) * qty
            r_mult = ((entry_px - mark_px) / r_unit) if r_unit > 0 else 0.0
            span = stop_px - target_px
            progress_pct = ((stop_px - mark_px) / span * 100.0) if span > 0 else 50.0
            entry_pct = ((stop_px - entry_px) / span * 100.0) if span > 0 else 33.3
        else:
            unrl = (mark_px - entry_px) * qty
            r_mult = ((mark_px - entry_px) / r_unit) if r_unit > 0 else 0.0
            span = target_px - stop_px
            progress_pct = ((mark_px - stop_px) / span * 100.0) if span > 0 else 50.0
            entry_pct = ((entry_px - stop_px) / span * 100.0) if span > 0 else 33.3

        stop_status = str(r["stop_order_status"] or "ARMED").upper()
        if stop_status != "ARMED":
            any_unarmed_stop = True

        # What closing now would book: price move minus both fees, funding and the estimated cost of crossing the book.
        is_perp = str(r["lane"] or "").lower() == "perp"
        fee_bp = float(settings.get("hl_taker_fee_bp", 4.5)) if is_perp else 25.0
        cross_bp = max(0.0, (float(r["ticket_cost_bp"] or 0.0) - 2.0 * fee_bp) / 2.0) if (is_perp and is_live_mark) else 0.0
        close_cost = float(r["fees_usd"] or 0.0) + mark_px * qty * (fee_bp + cross_bp) / 10000.0
        net_unrl = unrl - close_cost - float(r["funding_usd"] or 0.0) - float(r["slippage_usd"] or 0.0)
        total_net_unrealized += net_unrl

        total_unrealized_pnl += unrl
        total_open_risk_pct += float(r["risk_pct"] or 0.0)

        positions.append({
            "id": r["id"],
            "ticket_id": r["ticket_id"],
            "symbol": sym,
            "lane": r["lane"],
            "venue": r["venue"],
            "group_name": r["group_name"],
            "side": side,
            "entry_price": round(entry_px, 6),
            "mark_price": round(mark_px, 6),
            "mark_live": is_live_mark,
            "price_status": price_status,
            "stop_price": round(stop_px, 6),
            "target_price": round(target_px, 6),
            "peak_price": (round(float(r["peak_price"]), 8) if ("peak_price" in r.keys() and r["peak_price"] is not None) else None),
            "trailing_active": bool(r["trailing_active"]) if "trailing_active" in r.keys() else False,
            "partial_taken": bool(r["partial_taken"]) if "partial_taken" in r.keys() else False,
            "r_unit": round(r_unit, 6),
            "qty": round(qty, 6),
            "notional_usd": round(float(r["notional_usd"] or 0.0), 2),
            "risk_usd": round(float(r["risk_usd"] or 0.0), 2),
            "risk_pct": round(float(r["risk_pct"] or 0.0) * 100.0, 3),
            "unrealized_pnl": round(unrl, 4),
            "net_unrealized_pnl": round(net_unrl, 4),
            "close_cost_usd": round(unrl - net_unrl, 4),
            "stop_r": (round(((entry_px - stop_px) if side == "SHORT" else (stop_px - entry_px)) / r_unit, 2) if r_unit > 0 else 0.0),
            "target_r": (round(((entry_px - target_px) if side == "SHORT" else (target_px - entry_px)) / r_unit, 2) if r_unit > 0 else 0.0),
            "target_active": bool(is_perp and perp_tp_r > 0),
            "r_multiple": round(r_mult, 3),
            "progress_pct": round(max(0.0, min(100.0, progress_pct)), 2),
            "entry_pct": round(max(0.0, min(100.0, entry_pct)), 2),
            "pct_to_stop": round(
                (((stop_px - mark_px) / mark_px * 100.0) if side == "SHORT" else ((mark_px - stop_px) / mark_px * 100.0))
                if (mark_px > 0 and stop_px > 0) else 0.0,
                2,
            ),
            "bars_held": int(r["bars_held"] or 0),
            "max_bars": (
                max(int(r["max_bars"] or 12), int((settings.get("perp_exit") or {}).get("extended_5m_time_bars", 48)))
                if (
                    r["lane"] == "perp"
                    and bool((settings.get("perp_exit") or {}).get("use_extended_5m_time_stop", False))
                    and str((settings.get("scout") or {}).get("perp_timeframe", "5m")).strip().lower() == "5m"
                )
                else int(r["max_bars"] or 12)
            ),
            "status": pos_status,
            "stop_status": stop_status,
            **(_perp_scale_levels(r, side, entry_px, r_unit, settings, closed_leg_ids) if is_perp else {}),
            "opened_at": float(r["opened_at"] or 0.0),
            **_safe_copy_meta(r["wallet_snap_json"] if "wallet_snap_json" in r.keys() else ""),
        })

    realized_equity = float(meta.get("paper_equity", str(start_equity)))
    equity = round(realized_equity + total_net_unrealized, 4)
    perp_lev_cfg = float(settings.get("perp_leverage", 20))
    for p in positions:
        lev_info = compute_position_leverage(p["lane"], p["notional_usd"], equity, perp_leverage=perp_lev_cfg)
        p["applied_leverage"] = lev_info["applied_leverage"]
        p["margin_leverage"] = lev_info["margin_leverage"]
        p["margin_usd"] = lev_info["margin_usd"]
    open_notional_usd = round(sum(float(p["notional_usd"]) for p in positions), 2)
    open_risk_usd = round(sum(float(p["risk_usd"]) for p in positions), 2)
    total_applied_leverage = round(open_notional_usd / equity, 2) if equity > 0 else 0.0
    mids_updated_at = float(mids_info.get("updated_at") or 0.0)
    mids_age_ms = int(round(max(0.0, (now - mids_updated_at) * 1000.0))) if mids_updated_at > 0 else None
    mids_fresh_ok = bool(mids_info.get("ok")) and (mids_age_ms is not None and mids_age_ms <= HL_MIDS_STALE_MS)
    open_perp_syms: List[str] = []
    for p in positions:
        if str(p.get("lane") or "").lower() == "perp":
            cs = str(p.get("symbol") or "").upper().replace("-PERP", "").replace("-USD", "")
            if cs and cs not in open_perp_syms:
                open_perp_syms.append(cs)
    tape_syms: List[str] = []
    for s in list(PERP_TAPE_MAJORS) + open_perp_syms:
        if s not in tape_syms:
            tape_syms.append(s)
    perp_tape = [
        {"symbol": s, "price": round(float(mids[s]), 6), "is_open": s in open_perp_syms}
        for s in tape_syms
        if s in mids
    ]
    telemetry = {
        "server_ts": int(now * 1000),
        "mids_age_ms": mids_age_ms,
        "mids_ok": mids_fresh_ok,
        "open_notional_usd": open_notional_usd,
        "effective_leverage": total_applied_leverage,
        "open_risk_usd": open_risk_usd,
        "open_risk_pct": round(total_open_risk_pct * 100.0, 2),
        "perp_tape": perp_tape,
    }
    closed_trades = group_closed_positions(closed_rows)  # one position = one trade, all legs added up
    promotion_check = compute_promotion_check(closed_trades)
    try:
        monitor_telemetry = json.loads(meta.get("monitor_telemetry_json") or "{}") if meta.get("monitor_telemetry_json") else {}
    except Exception:
        monitor_telemetry = {}
    monitor_telemetry = {
        "stall_count": int(monitor_telemetry.get("stall_count") or 0),
        "longest_gap_s": round(float(monitor_telemetry.get("longest_gap_s") or 0.0), 3),
        "last_tick_ts": float(monitor_telemetry.get("last_tick_ts") or 0.0),
        "last_tick_duration_s": round(float(monitor_telemetry.get("last_tick_duration_s") or 0.0), 3),
    }
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    daily_date_utc = str(meta.get("daily_date_utc", "") or "")
    realized_daily_pnl = float(meta.get("daily_pnl_usd", "0.0") or 0.0) if (not daily_date_utc or daily_date_utc == today_utc) else 0.0
    override_day = str(meta.get("daily_loss_override_day", "") or "")
    daily_loss_baseline_usd = float(meta.get("daily_loss_baseline_usd", "0.0") or 0.0) if override_day == today_utc else 0.0
    daily_loss_lift_count_today = int(meta.get("daily_loss_lift_count", "0") or 0) if override_day == today_utc else 0
    daily_loss_last_lifted_ts = float(meta.get("daily_loss_last_lifted_ts", "0.0") or 0.0) if override_day == today_utc else 0.0
    effective_daily_pnl = round(realized_daily_pnl - daily_loss_baseline_usd, 4)
    daily_loss_limit_pct = round(float(settings.get("pause_at_daily_loss", 0.01)) * 100.0, 2)
    daily_loss_pct = round(max(0.0, -realized_daily_pnl / realized_equity) * 100.0, 4) if realized_equity > 0 else 0.0
    effective_daily_loss_pct = round(max(0.0, -effective_daily_pnl / realized_equity) * 100.0, 4) if realized_equity > 0 else 0.0
    daily_loss_halted = meta.get("breaker_daily_loss", "0") == "1"
    daily_pnl = round(realized_daily_pnl + total_net_unrealized, 4)
    daily_pnl_pct = round((daily_pnl / start_equity) * 100.0, 4) if start_equity > 0 else 0.0

    recent_closed_trades: List[Dict[str, Any]] = []
    for cr in reversed(closed_trades[-20:]):
        r_unit_c = float(cr["r_unit"] or 0.0)
        entry_c = float(cr["entry_price"] or 0.0)
        exit_c = float(cr["exit_price"] or entry_c)
        side_c = str(cr["side"] or "LONG").upper()
        risk_c = float(cr["risk_usd"] or 0.0)
        net_c = float(cr["net_pnl_usd"] or 0.0)
        if risk_c > 0:
            r_mult_c = net_c / risk_c
        elif r_unit_c > 0:
            r_mult_c = ((entry_c - exit_c) / r_unit_c) if side_c == "SHORT" else ((exit_c - entry_c) / r_unit_c)
        else:
            r_mult_c = 0.0
        lane_c = str(cr["lane"] or "perp").lower()
        recent_closed_trades.append({
            "id": cr["id"],
            "ticket_id": cr["ticket_id"],
            "symbol": cr["symbol"],
            "lane": lane_c,
            "venue": cr["venue"],
            "side": side_c,
            "opened_at": float(cr["opened_at"] or 0.0),
            "closed_at": float(cr["closed_at"] or 0.0),
            "entry_price": round(entry_c, 6),
            "exit_price": round(exit_c, 6),
            "stop_price": round(float(cr["stop_price"] or 0.0), 6),
            "target_price": round(float(cr["target_price"] or 0.0), 6),
            "qty": round(float(cr["qty"] or 0.0), 6),
            "notional_usd": round(float(cr["notional_usd"] or 0.0), 2),
            "risk_usd": round(risk_c, 2),
            "gross_pnl_usd": round(float(cr["gross_pnl_usd"] or 0.0), 4),
            "fees_usd": round(float(cr["fees_usd"] or 0.0), 4),
            "funding_usd": round(float(cr["funding_usd"] or 0.0), 4),
            "slippage_usd": round(float(cr["slippage_usd"] or 0.0), 4),
            "net_pnl_usd": round(net_c, 4),
            "r_multiple": round(r_mult_c, 3),
            "bars_held": int(cr["bars_held"] or 0),
            "max_bars": int(cr["max_bars"] or 12),
            "exit_reason": str(cr["exit_reason"] or "CLOSED"),
            "tax_bucket": "§ 20 EStG (Termingeschäft)" if lane_c == "perp" else "§ 23 EStG (Private Spot)",
        })

    strategy_config = build_strategy_config(settings, get_strategy_overrides(meta))
    strategy_presets = get_strategy_presets_list()

    # Equity curve: start -> closed trade realized steps -> live MTM point
    equity_curve: List[Dict[str, Any]] = []
    daemon_started = float(meta.get("daemon_started_at", "0") or 0)
    earliest_ts = daemon_started or (now - 1800.0)
    if closed_rows and closed_rows[0]["opened_at"]:
        earliest_ts = min(earliest_ts, float(closed_rows[0]["opened_at"]))
    if positions and positions[0]["opened_at"]:
        earliest_ts = min(earliest_ts, float(positions[0]["opened_at"]))

    running_eq = start_equity
    equity_curve.append({"ts": earliest_ts, "equity": round(running_eq, 4), "label": "START"})
    for cr in closed_rows:
        pnl = float(cr["net_pnl_usd"] or 0.0)
        running_eq += pnl
        equity_curve.append({
            "ts": float(cr["closed_at"] or now),
            "equity": round(running_eq, 4),
            "label": f"{cr['symbol']} {cr['exit_reason'] or 'CLOSED'}",
        })
    equity_curve.append({"ts": now, "equity": round(equity, 4), "label": "LIVE MTM"})

    # 8 Agents
    agents: List[Dict[str, Any]] = []
    for name in AGENT_ORDER:
        hb = hb_map.get(name)
        if hb:
            ts = float(hb["ts"] or 0.0)
            age_s = round(max(0.0, now - ts), 1)
            agents.append({
                "agent": name,
                "label": name.upper(),
                "ts": ts,
                "age_s": age_s,
                "status": str(hb["status"] or "OK"),
                "detail": str(hb["detail"] or ""),
            })
        else:
            agents.append({
                "agent": name,
                "label": name.upper(),
                "ts": 0.0,
                "age_s": 9999.0,
                "status": "MISSING",
                "detail": "No heartbeat",
            })

    # Recent signals (latest 25 for fast 2s delta detection)
    recent_signals: List[Dict[str, Any]] = [_format_signal_row(s) for s in sig_rows]
    latest_signal_id = int(recent_signals[0]["id"]) if recent_signals else 0

    # Block reason rollups
    reason_counts: Dict[str, int] = {}
    for fr in fail_rows:
        cat = _normalize_fail_reason(str(fr["first_fail"] or ""))
        reason_counts[cat] = reason_counts.get(cat, 0) + 1
    block_reasons = [
        {"reason": k, "count": v}
        for k, v in sorted(reason_counts.items(), key=lambda kv: kv[1], reverse=True)[:8]
    ]

    kill_switch = KILL_FILE.exists() or meta.get("kill_switch", "0") == "1"
    lanes_paused = {
        "perp": meta.get("lane_paused_perp", "0") == "1",
        "spot": meta.get("lane_paused_spot", "0") == "1",
        "meme": meta.get("lane_paused_meme", "0") == "1",
    }

    circuit_breakers = [
        {"id": "daily_loss", "label": f"DAILY LOSS {float(settings.get('pause_at_daily_loss', 0.01))*100:g}%", "active": meta.get("breaker_daily_loss", "0") == "1"},
        {"id": "rejects", "label": "3X REJECTS", "active": any(int(meta.get(f"consec_rejects_{l}", "0") or 0) >= 3 for l in ("perp", "spot", "meme"))},
        {"id": "stop_armed", "label": "STOP GUARD", "active": any_unarmed_stop},
        {"id": "dup_order", "label": "DUP ORDER", "active": meta.get("breaker_duplicate_order", "0") == "1"},
        {"id": "bal_reconcile", "label": "BAL RECONCILE", "active": float(meta.get("breaker_balance_mismatch", "0") or 0) > 1.0},
        {"id": "clock_drift", "label": "CLOCK >2S", "active": meta.get("breaker_clock_drift", "0") == "1"},
        {"id": "heartbeat", "label": "HB LOST 3X", "active": meta.get("breaker_heartbeat_lost", "0") == "1"},
        {"id": "solana_rpc", "label": "SOLANA RPC", "active": meta.get("lane_paused_meme_rpc", "0") == "1"},
    ]

    go_live_guard = build_go_live_guard(meta, settings, len(positions), circuit_breakers, kill_file=KILL_FILE)
    payout_state = _payout_status(settings)

    return {
        "ts": now,
        "server_ts_ms": int(round(now * 1000)),
        "signals_total": sig_count,
        "latest_signal_id": latest_signal_id,
        "mode": mode,
        "go_live_guard": go_live_guard,
        "payout": payout_state,
        "tax_summary": _tax_summary_state(settings),
        "meme_ab_test": _meme_ab_summary(),
        "smart_wallets_stats": _smart_wallets_stats(),
        "copy_signals": _copy_signals_state(limit=12),
        "macro_regime": (lambda raw, mcfg: {
            **(json.loads(raw) if raw else {"regime": "NEUTRAL", "btc_close": None, "sma20": None, "updated_at": 0.0}),
            "enabled": bool(mcfg.get("enabled", True)),
            "risk_off_long_mult": float(mcfg.get("risk_off_long_mult", 0.5)),
            "risk_off_meme_mult": float(mcfg.get("risk_off_meme_mult", 0.5)),
            "risk_off_short_mult": float(mcfg.get("risk_off_short_mult", 1.0)),
        })(meta.get("macro_regime_json", ""), settings.get("macro_regime") or {}),
        "velocity_tracker": {
            "tracked_pools": int(meta.get("velocity_tracked_pools", "0") or 0),
            "ready_pools": int(meta.get("velocity_ready_pools", "0") or 0),
            "last_sample_ts": float(meta.get("velocity_last_sample_ts", "0") or 0.0),
            "meme_1m_breakout_pct": float(settings.get("scout", {}).get("meme_1m_breakout_pct", 1.5)),
            "meme_max_5m_chase_pct": float(settings.get("scout", {}).get("meme_max_5m_chase_pct", 25.0)),
            "meme_breakout_5m_min_pct": float(settings.get("scout", {}).get("meme_breakout_5m_min_pct", 1.5)),
        },
        "daemon_status": meta.get("daemon_status", "UNKNOWN"),
        "scan_cycles_completed": int(meta.get("scan_cycles_completed", "0") or 0),
        "last_scan_ts": float(meta.get("last_scan_ts", "0") or 0.0),
        "signals_logged": sig_count,
        "events_logged": evt_count,
        "equity": equity,
        "realized_equity": round(realized_equity, 4),
        "start_equity": start_equity,
        "daily_pnl": daily_pnl,
        "realized_daily_pnl": round(realized_daily_pnl, 4),
        "effective_daily_pnl": effective_daily_pnl,
        "unrealized_pnl": round(total_unrealized_pnl, 4),
        "net_unrealized_pnl": round(total_net_unrealized, 4),
        "daily_pnl_pct": daily_pnl_pct,
        "daily_loss_halted": daily_loss_halted,
        "daily_loss_pct": daily_loss_pct,
        "effective_daily_loss_pct": effective_daily_loss_pct,
        "daily_loss_limit_pct": daily_loss_limit_pct,
        "daily_loss_lifted_today": daily_loss_lift_count_today > 0,
        "daily_loss_lift_count_today": daily_loss_lift_count_today,
        "daily_loss_baseline_usd": round(daily_loss_baseline_usd, 4),
        "daily_loss_last_lifted_ts": daily_loss_last_lifted_ts,
        "halt_reason": ("Daily loss limit reached (" + f"{effective_daily_loss_pct:.2f}% >= {daily_loss_limit_pct:.2f}%" + ")") if daily_loss_halted else ("Kill switch engaged" if kill_switch else None),
        "can_lift_daily_loss": mode == "PAPER",
        "strategy_config": strategy_config,
        "strategy_presets": strategy_presets,
        "recent_closed_trades": recent_closed_trades,
        "open_risk_pct": round(total_open_risk_pct * 100.0, 4),
        "total_open_risk_cap_pct": round(float(settings.get("total_open_risk_cap", 0.0075)) * 100.0, 4),
        "peak_open_risk_pct": round(float(meta.get("peak_open_risk_pct", "0.0") or 0.0), 4),
        "open_positions_max": int(settings.get("open_positions_max", 3)),
        "by_lane": {
            ln: {
                "open_positions": sum(1 for r in pos_rows if str(r["lane"] or "") == ln),
                "pending_tickets": sum(1 for r in pend_rows if str(r["lane"] or "") == ln),
                "max_positions": int((settings.get("open_positions_max_by_lane") or {}).get(ln, settings.get("open_positions_max", 8))),
                "open_risk_pct": round(
                    (
                        sum(float(r["risk_pct"] or 0.0) for r in pos_rows if str(r["lane"] or "") == ln)
                        + sum(float(r["risk_pct"] or 0.0) for r in pend_rows if str(r["lane"] or "") == ln)
                    ) * 100.0,
                    4,
                ),
                "risk_cap_pct": round(
                    float((settings.get("open_risk_cap_by_lane") or {}).get(ln, settings.get("total_open_risk_cap", 0.02))) * 100.0,
                    2,
                ),
            }
            for ln in ("perp", "meme")
        },
        "clock_drift_s": round(float(meta.get("last_clock_drift_s", "0.0") or 0.0), 3),
        "kill_switch": kill_switch,
        "lanes_paused": lanes_paused,
        "hl_feed_ok": mids_info["ok"],
        "hl_feed_age_s": round(max(0.0, now - mids_info["updated_at"]), 1) if mids_info["updated_at"] else -1.0,
        "telemetry": telemetry,
        "positions": positions,
        "open_positions": positions,
        "total_applied_leverage": total_applied_leverage,
        "monitor_telemetry": monitor_telemetry,
        "promotion_check": promotion_check,
        "closed_trades_count": len(closed_trades),
        "agents": agents,
        "recent_signals": recent_signals,
        "block_reasons": block_reasons,
        "equity_curve": equity_curve,
        "meme_tripwires": {
            "total_scans": meme_total,
            "unique_mints": meme_unique,
            "last_scan_ts": meme_last_ts,
            "rug_blocks": meme_rug_blocks,
            "liq_blocks": meme_liq_blocks,
            "breakout_blocks": meme_brk_blocks,
            "passed": meme_pass,
            "helius_rpc_status": "DEGRADED" if meta.get("lane_paused_meme_rpc", "0") == "1" else "ONLINE",
            "tripwire_hits": tripwire_counts,
            "thresholds": settings.get("meme_tripwires", {}),
        },
        "circuit_breakers": circuit_breakers,
        "recent_events": [dict(e) for e in evt_rows],
    }


class DeskHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        # Keep logs quiet for high-frequency /api/state polling
        if args and "/api/state" in str(args[0]):
            return
        super().log_message(format, *args)

    def _send_json(self, payload: dict, status: int = 200) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self, max_bytes: int = 16384) -> Dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0") or "0"
        try:
            length = int(raw_len)
        except ValueError:
            raise ValueError("Invalid Content-Length header")
        if length < 0:
            raise ValueError("Negative Content-Length")
        if length > max_bytes:
            raise ValueError(f"Request body too large (max {max_bytes} bytes)")
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:
            raise ValueError("Malformed JSON body")
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html") and STATIC_INDEX.exists():
            size = STATIC_INDEX.stat().st_size
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            return
        self.send_response(404)
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/favicon.ico":
            self.send_response(204)
            self.end_headers()
            return

        if parsed.path in ("/", "/index.html"):
            if STATIC_INDEX.exists():
                html = STATIC_INDEX.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(html)))
                self.end_headers()
                self.wfile.write(html)
            else:
                self._send_json({"error": "static/index.html not built yet"}, 404)
            return

        if parsed.path == "/api/state":
            try:
                self._send_json(build_live_state(), 200)
            except Exception as exc:
                self._send_json({"error": "state_error", "detail": str(exc)}, 500)
            return

        if parsed.path == "/api/signals":
            try:
                qs = parse_qs(parsed.query)
                def _int_param(name: str, default: int) -> int:
                    raw = (qs.get(name) or [str(default)])[0]
                    try:
                        return int(raw)
                    except (TypeError, ValueError):
                        return default
                limit = _int_param("limit", 100)
                offset = _int_param("offset", 0)
                verdict = (qs.get("verdict") or ["ALL"])[0]
                lane = (qs.get("lane") or ["ALL"])[0]
                q = (qs.get("q") or [""])[0]
                self._send_json(query_signals(limit=limit, offset=offset, verdict=verdict, lane=lane, q=q), 200)
            except Exception as exc:
                self._send_json({"error": "signals_error", "detail": str(exc)}, 500)
            return

        if parsed.path == "/api/tax/summary":
            try:
                qs = parse_qs(parsed.query)
                settings = load_settings()
                raw_mode = (qs.get("mode") or [""])[0].strip().upper() or None
                if raw_mode and raw_mode not in ("PAPER", "LIVE"):
                    self._send_json({"error": "invalid_mode"}, 400)
                    return
                raw_year = (qs.get("year") or [""])[0].strip()
                year_val: Optional[int] = None
                if raw_year:
                    try:
                        year_val = int(raw_year)
                    except ValueError:
                        self._send_json({"error": "invalid_year"}, 400)
                        return
                self._send_json(_tax_summary_state(settings, mode=raw_mode, year=year_val), 200)
            except Exception as exc:
                self._send_json({"error": "tax_summary_error", "detail": str(exc)}, 500)
            return

        if parsed.path == "/api/tax/export.csv":
            try:
                qs = parse_qs(parsed.query)
                settings = load_settings()
                db = DeskDB(DB_PATH)
                _ensure_tax_backfilled(db, settings)
                raw_mode = (qs.get("mode") or [""])[0].strip().upper()
                eff_mode = raw_mode if raw_mode in ("PAPER", "LIVE") else str(settings.get("mode", "PAPER")).upper()
                raw_year = (qs.get("year") or [""])[0].strip()
                eff_year = int(raw_year) if raw_year else tax.tax_year_berlin()
                csv_text = tax.export_tax_csv(db, settings, mode=eff_mode, year=eff_year)
                raw_bytes = csv_text.encode("utf-8")
                fname = f"grokson-tax-DE-{eff_mode}-{eff_year}.csv"
                self.send_response(200)
                self.send_header("Content-Type", "text/csv; charset=utf-8")
                self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(raw_bytes)))
                self.end_headers()
                self.wfile.write(raw_bytes)
            except Exception as exc:
                self._send_json({"error": "tax_export_error", "detail": str(exc)}, 500)
            return

        if parsed.path == "/api/status":
            db = DeskDB(DB_PATH)
            settings = load_settings()
            gov = RiskGovernor(db, settings)
            rep = ReporterAgent(db, gov, settings)
            with db.connect() as conn:
                hbs = [dict(r) for r in conn.execute("SELECT agent, ts, status, detail FROM heartbeats").fetchall()]
                sig_cnt = conn.execute("SELECT COUNT(*) FROM signals").fetchone()[0]
                evt_cnt = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
                open_pos = [
                    dict(r)
                    for r in conn.execute(
                        "SELECT id, symbol, lane, entry_price, stop_price, target_price, qty, bars_held, status, peak_price, trailing_active, partial_taken FROM positions WHERE UPPER(COALESCE(status, '')) != 'CLOSED' ORDER BY opened_at DESC, rowid DESC"
                    ).fetchall()
                ]
            snapshot = json.loads(SNAPSHOT_FILE.read_text(encoding="utf-8")) if SNAPSHOT_FILE.exists() else {}
            self._send_json({
                "daemon_status": db.get_meta("daemon_status", "UNKNOWN"),
                "scan_cycles_completed": int(db.get_meta("scan_cycles_completed", "0") or 0),
                "last_scan_ts": int(db.get_meta("last_scan_ts", "0") or 0),
                "signals_logged": sig_cnt,
                "events_logged": evt_cnt,
                "open_positions_detail": open_pos,
                "heartbeats": hbs,
                "governor": gov.status_snapshot(),
                "exit_reasons": rep.exit_reason_breakdown(),
                "meme_tripwires": settings.get("meme_tripwires", {}),
                "step15_checklist": rep.step15_checklist(),
                "snapshot": snapshot,
            })
            return

        self._send_json({"error": "not_found"}, 404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        db = DeskDB(DB_PATH)
        settings = load_settings()
        gov = RiskGovernor(db, settings)

        if parsed.path == "/api/action":
            body = self._read_json_body()
            action = str(body.get("action", "")).strip().lower()
            if action == "pause_all":
                for lane in ("perp", "spot", "meme"):
                    db.set_meta(f"lane_paused_{lane}", "1")
                db.log_event("hud", "LANES_PAUSED", "All lanes paused via HUD (stops preserved)", level="WARN")
                self._send_json({"ok": True, "action": action, "lanes_paused": {"perp": True, "spot": True, "meme": True}})
                return
            if action == "resume_all":
                if gov.is_killed():
                    self._send_json({"ok": False, "error": "Cannot resume while KILL SWITCH is active"}, 409)
                    return
                for lane in ("perp", "spot", "meme"):
                    db.set_meta(f"lane_paused_{lane}", "0")
                db.log_event("hud", "LANES_RESUMED", "All lanes resumed via HUD", level="INFO")
                self._send_json({"ok": True, "action": action, "lanes_paused": {"perp": False, "spot": False, "meme": False}})
                return
            if action == "kill":
                res = gov.engage_kill("hud_kill_button")
                self._send_json({"ok": True, "action": action, **res})
                return
            if action == "clear_kill":
                gov.clear_kill()
                self._send_json({"ok": True, "action": action, "killed": False})
                return
            self._send_json({"ok": False, "error": f"unknown_action:{action}"}, 400)
            return

        if parsed.path == "/api/kill":
            res = gov.engage_kill("dashboard_kill_button")
            self._send_json({"ok": True, **res})
            return
        if parsed.path == "/api/clear-kill":
            gov.clear_kill()
            self._send_json({"ok": True, "killed": False})
            return
        if parsed.path in ("/api/breaker/reset", "/api/control/reset-rpc"):
            was = gov.reset_rpc_breaker("hud")
            self._send_json({"ok": True, "breaker": "solana_rpc", "was_tripped": was})
            return
        if parsed.path in ("/api/control/lift-daily-loss", "/api/control/lift_daily_loss"):
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            status_code, res = handle_control_lift_daily_loss(db, gov, body.get("ack"))
            self._send_json(res, status_code)
            return

        if parsed.path == "/api/control/strategy":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            status_code, res = handle_control_strategy(db, body)
            self._send_json(res, status_code)
            return

        if parsed.path == "/api/control/pause":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            action = str(body.get("action", "")).strip().lower()
            res = handle_control_pause(db, gov, action)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if parsed.path == "/api/control/go_live":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            confirm = str(body.get("confirm", ""))
            state = build_live_state()
            guard = state.get("go_live_guard") or {}
            res = handle_control_go_live(db, confirm, guard)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        if parsed.path == "/api/payout":
            try:
                body = self._read_json_body()
            except ValueError as exc:
                self._send_json({"ok": False, "error": str(exc)}, 400)
                return
            for forbidden in ("destination", "to", "address", "recipient"):
                if forbidden in body and body.get(forbidden) not in (None, ""):
                    self._send_json(
                        {
                            "ok": False,
                            "error": "Payout destination cannot be set or overridden via API; configure PAYOUT_SOLANA_ADDRESS in .env",
                        },
                        400,
                    )
                    return
            venue = str(body.get("venue", "")).strip().upper()
            amount = body.get("amount")
            confirm = str(body.get("confirm", ""))
            res = execute_payout(db, settings, venue, amount, confirm)
            self._send_json(res, 200 if res.get("ok") else 400)
            return

        m = re.match(r"^/api/positions/([^/]+)/close/?$", parsed.path)
        if m:
            try:
                body = self._read_json_body()
            except ValueError:
                body = {}
            override = body.get("exit_price_override") if isinstance(body, dict) else None
            try:
                res = manual_close_position(db, settings, unquote(m.group(1)),
                                            exit_price_override=float(override) if override not in (None, "") else None)
            except ManualCloseError as exc:
                self._send_json({"ok": False, "error": exc.message}, exc.status)
                return
            except Exception as exc:
                self._send_json({"ok": False, "error": f"manual_close_failed: {exc}"}, 500)
                return
            self._send_json(res, 200)
            return

        if parsed.path == "/api/flatten":
            mon = MonitorAgent(db, gov, settings)
            closed = mon.flatten_all()
            self._send_json({"ok": True, "closed_count": len(closed), "closed": closed})
            return
        self._send_json({"error": "not_found"}, 404)


def run_server() -> None:
    DeskDB(DB_PATH).init_schema()
    _refresh_hl_mids_once()
    t = threading.Thread(target=_mids_poller_loop, name="hl-mids-poller", daemon=True)
    t.start()
    httpd = ThreadingHTTPServer((HOST, PORT), DeskHandler)
    print(f"Grokson Desk HUD server listening on http://{HOST}:{PORT}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    run_server()
