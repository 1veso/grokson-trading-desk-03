"""Guarded Go-Live readiness evaluation and 1-tap Emergency Pause / Force-PAPER controls."""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List

from db import DeskDB, KILL_FILE, SETTINGS_PATH, _env_value
from governor import RiskGovernor
from payouts import send_telegram_alert

REQUIRED_LIVE_ENV_KEYS = (
    "HL_API_WALLET_PRIVATE_KEY",
    "SOLANA_HOT_WALLET_PRIVATE_KEY",
    "HL_WALLET_ADDRESS",
    "SOLANA_HOT_WALLET_ADDRESS",
)


def build_go_live_guard(
    meta: Dict[str, str],
    settings: Dict[str, Any],
    open_positions_count: int,
    circuit_breakers: List[Dict[str, Any]],
    *,
    kill_file: Path = KILL_FILE,
) -> Dict[str, Any]:
    """Compute the 5-gate Go-Live readiness state and emergency pause status."""
    current_mode = str(settings.get("mode", "PAPER")).upper()
    kill_active = kill_file.exists() or meta.get("kill_switch", "0") == "1"
    all_lanes_paused = all(meta.get(f"lane_paused_{l}", "0") == "1" for l in ("perp", "spot", "meme"))
    paused = kill_active or meta.get("paused", "0") == "1" or all_lanes_paused

    paper_nights = int(meta.get("paper_nights_completed", "0") or 0)
    gate_nights = {
        "id": "clean_nights",
        "label": "7 CLEAN PAPER NIGHTS",
        "passed": paper_nights >= 7,
        "detail": f"{paper_nights} / 7 NIGHTS",
    }

    armed_env = _env_value("DESK_LIVE_ARMED") == "1"
    gate_armed = {
        "id": "live_armed_env",
        "label": "DESK_LIVE_ARMED=1",
        "passed": armed_env,
        "detail": "ARMED IN .ENV" if armed_env else "LOCKED IN .ENV",
    }

    present_keys = [k for k in REQUIRED_LIVE_ENV_KEYS if bool(_env_value(k))]
    all_keys = len(present_keys) == len(REQUIRED_LIVE_ENV_KEYS)
    gate_keys = {
        "id": "live_keys_present",
        "label": "LIVE KEYS PRESENT",
        "passed": all_keys,
        "detail": f"{len(present_keys)}/{len(REQUIRED_LIVE_ENV_KEYS)} SET",
    }

    active_breakers = [str(b.get("id") or b.get("label") or "unknown") for b in circuit_breakers if b.get("active")]
    gate_breakers = {
        "id": "breakers_clear",
        "label": "BREAKERS CLEAR",
        "passed": len(active_breakers) == 0,
        "detail": "CLEAR" if not active_breakers else f"{len(active_breakers)} ACTIVE",
    }

    gate_positions = {
        "id": "no_open_positions",
        "label": "0 OPEN POSITIONS",
        "passed": int(open_positions_count) == 0,
        "detail": "0 OPEN" if int(open_positions_count) == 0 else f"{int(open_positions_count)} OPEN",
    }

    gates = [gate_nights, gate_armed, gate_keys, gate_breakers, gate_positions]
    return {
        "current_mode": current_mode,
        "paused": paused,
        "kill_active": kill_active,
        "paper_nights_completed": paper_nights,
        "paper_nights_required": 7,
        "gates": gates,
        "all_gates_passed": all(g["passed"] for g in gates),
    }


def update_settings_mode(new_mode: str, settings_path: Path = SETTINGS_PATH) -> str:
    """Atomically rewrite the top-level `mode:` scalar in settings.yaml without touching other lines."""
    target = str(new_mode).strip().upper()
    if target not in ("PAPER", "LIVE"):
        raise ValueError(f"Unsupported mode: {target}")
    path = Path(settings_path)
    text = path.read_text(encoding="utf-8")
    new_text, count = re.subn(
        r"(?m)^mode:\s*\S+(.*)$",
        lambda m: f"mode: {target}{m.group(1)}",
        text,
        count=1,
    )
    if count == 0:
        new_text = f"mode: {target}\n" + text
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(new_text, encoding="utf-8")
    os.replace(tmp, path)
    return target


def handle_control_pause(
    db: DeskDB,
    gov: RiskGovernor,
    action: str,
    *,
    settings_path: Path = SETTINGS_PATH,
    send_telegram: bool = True,
) -> Dict[str, Any]:
    """Handle 1-tap emergency pause, resume, or force-PAPER controls."""
    act = str(action or "").strip().lower()
    if act == "paper":
        update_settings_mode("PAPER", settings_path=settings_path)
        db.log_event("hud", "MODE_FORCED_PAPER", "Mode forced to PAPER via HUD emergency control", level="WARN")
        if send_telegram:
            send_telegram_alert(db, "EMERGENCY CONTROL: Mode forced to PAPER via HUD.")
        return {"ok": True, "action": "paper", "mode": "PAPER"}

    if act == "pause":
        res = gov.engage_kill("hud_emergency_pause")
        db.set_meta("paused", "1")
        for lane in ("perp", "spot", "meme"):
            db.set_meta(f"lane_paused_{lane}", "1")
        if send_telegram:
            send_telegram_alert(db, "EMERGENCY PAUSE engaged via HUD. New entries halted; existing stops preserved.")
        return {"ok": True, "action": "pause", "paused": True, **res}

    if act == "resume":
        gov.clear_kill()
        db.set_meta("paused", "0")
        for lane in ("perp", "spot", "meme"):
            db.set_meta(f"lane_paused_{lane}", "0")
        db.log_event("hud", "DESK_RESUMED", "Desk resumed via HUD control deck", level="INFO")
        if send_telegram:
            send_telegram_alert(db, "DESK RESUMED via HUD. Scanning and entries re-enabled.")
        return {"ok": True, "action": "resume", "paused": False, "killed": False}

    return {"ok": False, "error": f"Unknown control action: {act}. Expected pause, resume, or paper."}


def handle_control_lift_daily_loss(
    db: DeskDB,
    gov: RiskGovernor,
    ack: Any,
    *,
    send_telegram: bool = True,
) -> tuple[int, Dict[str, Any]]:
    """Explicitly lift today's daily-loss halt in PAPER mode after operator acknowledgement."""
    mode = str(gov.settings.get("mode", "PAPER")).upper()
    if mode != "PAPER":
        return 403, {"ok": False, "error": "Daily loss limit lift is restricted to PAPER mode only"}
    if ack is not True:
        return 400, {"ok": False, "error": "Explicit operator acknowledgement (ack: true) is required"}
    try:
        res = gov.lift_daily_loss(ack=True)
    except PermissionError as exc:
        return 403, {"ok": False, "error": str(exc)}
    except ValueError as exc:
        return 400, {"ok": False, "error": str(exc)}
    if send_telegram:
        try:
            send_telegram_alert(
                db,
                (
                    f"[PAPER] DAILY LOSS LIMIT LIFTED (#{res['daily_loss_lift_count_today']} today): "
                    f"baseline reset to {res['daily_loss_baseline_usd']:+.2f} USD. "
                    f"Hard stops & Cost Gate remain active."
                ),
            )
        except Exception:
            pass
    return 200, res


def handle_control_go_live(
    db: DeskDB,
    confirm_text: str,
    guard_state: Dict[str, Any],
    *,
    settings_path: Path = SETTINGS_PATH,
    send_telegram: bool = True,
) -> Dict[str, Any]:
    """Switch mode to LIVE ONLY if all 5 readiness gates pass AND confirm == 'LIVE'."""
    failing = [g for g in guard_state.get("gates", []) if not g.get("passed")]
    if failing:
        return {
            "ok": False,
            "error": "Go-Live blocked: readiness gates not satisfied",
            "failing_gates": [{"id": g["id"], "label": g["label"], "detail": g["detail"]} for g in failing],
        }
    if str(confirm_text) != "LIVE":
        return {
            "ok": False,
            "error": "Go-Live blocked: exact confirmation text 'LIVE' is required",
            "failing_gates": [],
        }

    update_settings_mode("LIVE", settings_path=settings_path)
    db.log_event("hud", "MODE_SWITCHED_LIVE", "All 5 Go-Live gates passed; mode switched to LIVE via HUD", level="CRITICAL")
    if send_telegram:
        send_telegram_alert(db, "GO-LIVE ARMED: All 5 gates passed and LIVE confirmed via HUD. Desk is now in LIVE mode.")
    return {"ok": True, "mode": "LIVE", "all_gates_passed": True}


# ---------------------------------------------------------------------------
# Manual immediate close (HUD "CLOSE NOW")
# ---------------------------------------------------------------------------
class ManualCloseError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = int(status)
        self.message = message


def _manual_monitor(db, gov, settings):
    """A MonitorAgent sharing the exact close accounting, without rebuilding/logging state."""
    from agents.monitor import MonitorAgent
    from feeds import jupiter_sell_price
    mon = MonitorAgent.__new__(MonitorAgent)
    mon.db, mon.governor, mon.settings = db, gov, settings
    mon.active_positions, mon.missed_beats = {}, {}
    mon._meme_partial_evt = None
    mon._jupiter_sell_quote_fn = jupiter_sell_price
    try:
        import ab_shadow
        with db.connect() as conn:
            ab_shadow.ensure_schema(conn)
    except Exception:
        pass
    return mon


def fetch_manual_exit_price(pos):
    """Live exit price: HL best bid (LONG) / best ask (SHORT) for perps, DexScreener for memes; falls back to entry."""
    short = str(pos.get("side") or "LONG").upper() == "SHORT"
    fallback = float(pos.get("entry_price") or 0.0)
    try:
        if pos.get("lane") == "meme":
            from agents.monitor import MonitorAgent
            from feeds import dexscreener_token
            mint = MonitorAgent._mint_of(pos) or pos.get("symbol")
            pairs = dexscreener_token(str(mint), timeout=4.0).get("pairs") or []
            px = float((pairs[0] or {}).get("priceUsd") or 0.0) if pairs else 0.0
            if px > 0:
                return px, "dexscreener"
        else:
            from feeds import hl_l2_book
            book = hl_l2_book(str(pos["symbol"]))
            px = float((book.get("best_ask") if short else book.get("best_bid")) or 0.0)
            if px > 0:
                return px, "hl_l2_book"
            mid = float(book.get("mid") or 0.0)
            if mid > 0:
                return mid, "hl_mid"
    except Exception:
        pass
    return fallback, "entry_fallback"


def _live_venue_close(db, gov, settings, pos, px):
    """Execute the real venue close (LIVE only). Returns the executed price or raises ManualCloseError."""
    from agents.executor import ExecutorAgent
    ex = ExecutorAgent(db, gov, planner=None, settings=settings)
    venue_name = "solana" if pos.get("lane") == "meme" else "hyperliquid"
    try:
        ex._ensure_live_venues(venue_name)
    except Exception as exc:
        raise ManualCloseError(400, "live_not_armed: %s" % exc)
    short = str(pos.get("side") or "LONG").upper() == "SHORT"
    cloid = "manual-close-%s-%d" % (pos["id"], int(time.time() * 1000))
    try:
        if venue_name == "hyperliquid":
            limit = px * (1.01 if short else 0.99)
            res = ex.live_hl_venue.submit_ioc(cloid, pos["symbol"], "BUY" if short else "SELL", limit, float(pos["qty"]), reduce_only=True)
        else:
            from agents.monitor import MonitorAgent
            snap = json.loads(pos["wallet_snap_json"]) if pos.get("wallet_snap_json") else {}
            mint = MonitorAgent._mint_of(pos)
            if not mint:
                raise ManualCloseError(400, "meme position has no mint recorded; close manually in wallet")
            dec = int(snap.get("decimals") or 6)
            res = ex.live_sol_venue.submit_swap(cloid, pos["symbol"], mint, "SELL", token_amount_raw=int(float(pos["qty"]) * 10 ** dec))
    except ManualCloseError:
        raise
    except Exception as exc:
        raise ManualCloseError(502, "venue_rejected: %s" % exc)
    status = str((res or {}).get("status") or "").upper()
    if not res or res.get("ok") is False or res.get("error") or status in ("REJECTED", "ERROR", "CANCELED", "FAILED"):
        raise ManualCloseError(502, "venue_rejected: %s" % (res,))
    for k in ("avg_px", "fill_price", "price", "exec_price"):
        try:
            v = float(res.get(k) or 0.0)
            if v > 0:
                return v
        except Exception:
            pass
    return px


def _send_telegram_best_effort(db, text):
    try:
        import requests
        token = os.environ.get("TELEGRAM_BOT_TOKEN")
        chat = db.get_meta("telegram_chat_id") or os.environ.get("TELEGRAM_CHAT_ID")
        if not token or not chat:
            return False
        r = requests.post("https://api.telegram.org/bot%s/sendMessage" % token, json={"chat_id": chat, "text": text}, timeout=4)
        return r.status_code == 200
    except Exception:
        return False


def manual_close_position(db, settings, position_id, exit_price_override=None,
                          price_fn=None, live_close_fn=None, notify_fn=None):
    from governor import RiskGovernor
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM positions WHERE id=?", (str(position_id),)).fetchone()
    if row is None:
        raise ManualCloseError(404, "position_not_found")
    if row["status"] not in ("OPEN", "UNPRICED"):
        raise ManualCloseError(409, "position_already_%s" % str(row["status"]).lower())
    pos = dict(row)
    gov = RiskGovernor(db, settings)
    mode = str(settings.get("mode", "PAPER")).upper()
    if exit_price_override is not None and float(exit_price_override) > 0:
        px, src = float(exit_price_override), "override"
    else:
        px, src = (price_fn or fetch_manual_exit_price)(pos)
    if not px or px <= 0:
        raise ManualCloseError(502, "no_exit_price")
    if mode == "LIVE":
        px = (live_close_fn or (lambda p, x: _live_venue_close(db, gov, settings, p, x)))(pos, px)
    mon = _manual_monitor(db, gov, settings)
    evt = mon._close_position(pos, float(px), "MANUAL_CLOSE", int(pos.get("bars_held") or 0))
    if evt.get("already_closed"):
        raise ManualCloseError(409, "position_already_closed")
    equity = round(gov.get_equity(), 2)
    side = str(pos.get("side") or "LONG").upper()
    msg = "[%s] MANUAL CLOSE %s %s (%s) @ %.6g net=%+.2f USD | equity %.2f USD" % (
        mode, side, pos["symbol"], pos["lane"], float(evt["exit_price"]), float(evt["net_pnl_usd"]), equity)
    try:
        (notify_fn or (lambda t: _send_telegram_best_effort(db, t)))(msg)
    except Exception:
        pass
    return {"ok": True, "position_id": pos["id"], "symbol": pos["symbol"], "lane": pos["lane"], "side": side,
            "exit_price": evt["exit_price"], "net_pnl_usd": evt["net_pnl_usd"], "equity": equity,
            "exit_reason": "MANUAL_CLOSE", "price_source": src, "mode": mode}
