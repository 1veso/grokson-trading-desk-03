"""Guarded Go-Live readiness evaluation and 1-tap Emergency Pause / Force-PAPER controls."""
from __future__ import annotations

import json
import threading
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List

from db import (
    DeskDB,
    KILL_FILE,
    SETTINGS_PATH,
    STRATEGY_OVERRIDES_META_KEY,
    STRATEGY_OVERRIDE_SCHEMA,
    _coerce_override_value,
    _env_value,
    apply_strategy_overrides,
    get_strategy_overrides,
    load_settings,
)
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
    """Live exit price for the full size: HL order book (perps) or DexScreener (memes, re-quoted on Jupiter at close).
    Returns (0.0, "no_live_price") when no source answers. Never falls back to the entry price."""
    for _ in range(2):
        try:
            if pos.get("lane") == "meme":
                from agents.monitor import MonitorAgent
                from feeds import dexscreener_token, jupiter_sell_price
                mint = MonitorAgent._mint_of(pos) or pos.get("symbol")
                decimals = MonitorAgent._decimals_of(pos)
                qty_ui = float(pos.get("qty") or 0.0)
                if mint and qty_ui > 0:
                    try:
                        q = jupiter_sell_price(str(mint), qty_ui, decimals=decimals, timeout=3.5)
                        if q and float(q.get("price") or 0.0) > 0.0:
                            return float(q["price"]), "jupiter_live"
                    except Exception:
                        pass
                pairs = dexscreener_token(str(mint), timeout=3.0).get("pairs") or []
                px = float((pairs[0] or {}).get("priceUsd") or 0.0) if pairs else 0.0
                if px > 0:
                    return px, "dexscreener"
            else:
                from agents.monitor import MonitorAgent
                from feeds import hl_l2_book
                px = MonitorAgent._exit_vwap(pos, lambda c: hl_l2_book(c, timeout=3.0))
                if px:
                    return px, "hl_l2_book"
        except Exception:
            pass
    return 0.0, "no_live_price"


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
    evt = mon._close_position(pos, float(px), "MANUAL_CLOSE", int(pos.get("bars_held") or 0), px_is_fill=True, px_is_override=(src == "override"))
    if evt.get("no_reliable_price"):
        raise ManualCloseError(502, "no reliable price")
    if evt.get("already_closed"):
        raise ManualCloseError(409, "position_already_closed")
    equity = round(gov.get_equity(), 2)
    side = str(pos.get("side") or "LONG").upper()
    msg = "[%s] MANUAL CLOSE %s %s (%s) @ %.6g net=%+.2f USD | equity %.2f USD" % (
        mode, side, pos["symbol"], pos["lane"], float(evt["exit_price"]), float(evt["net_pnl_usd"]), equity)
    try:
        if notify_fn:
            notify_fn(msg)
        else:  # do not make the HUD wait for Telegram
            threading.Thread(target=_send_telegram_best_effort, args=(db, msg), daemon=True).start()
    except Exception:
        pass
    return {"ok": True, "position_id": pos["id"], "symbol": pos["symbol"], "lane": pos["lane"], "side": side,
            "exit_price": evt["exit_price"], "net_pnl_usd": evt["net_pnl_usd"], "equity": equity,
            "exit_reason": "MANUAL_CLOSE", "price_source": src, "mode": mode}


# ---------------------------------------------------------------------------
# Live HUD Strategy Presets & Toggle Controls (persisted in desk.db meta)
# ---------------------------------------------------------------------------
FORBIDDEN_STRATEGY_KEYS = frozenset({
    "mode",
    "use_rugcheck_no_danger",
    "use_token2022_extension_filter",
    "pause_at_daily_loss",
    "risk_per_trade",
    "size_caps",
    "total_open_risk_cap",
    "open_risk_cap_by_lane",
    "open_positions_max",
    "open_positions_max_by_lane",
    "max_same_side_perps",
    "perp_leverage",
    "cost_gate",
    "tax",
    "hl_address",
    "solana_hot_wallet_address",
    "paper_equity",
})

API_TOGGLABLE_KEYS = frozenset({
    "perp_allow_shorts",
    "perp_htf_trend_filter",
    "use_btc_htf_trend_gate",
    "use_short_pullback_ema",
    "use_perp_adx_chop_filter",
    "use_perp_anti_wick_filter",
    "use_perp_tight_slippage",
    "profit_aware_time_exit",
    "use_extended_5m_time_stop",
    "use_fee_covered_breakeven",
    "use_midway_risk_reduction",
    "use_failed_breakout_exit",
    "use_early_stall_exit",
    "perp_timeframe",
})

STRATEGY_PRESETS: Dict[str, Dict[str, Any]] = {
    "g1_hybrid": {
        "id": "g1_hybrid",
        "name": "G1 Hybrid S8",
        "badge": "UNTESTED ON 5M",
        "stats": "No valid 5m score (old number was from 15m)",
        "summary": "5m LONG 20-bar breakouts + 5m SHORT EMA20 pullbacks · Closed 1h Coin & BTC gate · S8 exits (0% partial, BE +1.25R/+0.10R, 1.5R trail, 24b profit-aware time stop) · 3 same-side / 6 max perps",
        "settings": {
            "perp_timeframe": "5m",
            "preceding_bars": 20,
            "time_bars": 24,
            "perp_stop_min_pct": 0.010,
            "perp_stop_max_pct": 0.030,
            "perp_atr_stop_mult": 1.5,
            "breakeven_r": 1.25,
            "trail_activation_r": 1.5,
            "early_trail_r": 0.60,
            "runner_trail_r": 0.50,
            "tight_trail_distance_r": 0.35,
            "stop_loss_r": 1.0,
            "take_profit_r": 0.0,
            "perp_allow_shorts": True,
            "perp_htf_trend_filter": True,
            "use_btc_htf_trend_gate": True,
            "use_short_pullback_ema": True,
            "use_perp_adx_chop_filter": True,
            "use_perp_anti_wick_filter": True,
            "use_perp_tight_slippage": True,
            "profit_aware_time_exit": True,
            "use_extended_5m_time_stop": True,
            "use_fee_covered_breakeven": True,
            "use_midway_risk_reduction": False,
            "use_failed_breakout_exit": False,
            "use_early_stall_exit": False,
        },
    },
    "g1_long_only": {
        "id": "g1_long_only",
        "name": "G1 Long-Only S8",
        "badge": "FAILED TEST",
        "stats": "Test 2020 to May 2025 on 5m: -0.15R/trade · PF 0.74",
        "summary": "5m LONG 20-bar breakouts only (perp SHORTs OFF) · Closed 1h Coin & BTC gate · S8 exits (0% partial, BE +1.25R/+0.10R, 1.5R trail, 24b profit-aware time stop) · 3 same-side / 6 max perps",
        "settings": {
            "perp_timeframe": "5m",
            "preceding_bars": 20,
            "time_bars": 24,
            "perp_stop_min_pct": 0.010,
            "perp_stop_max_pct": 0.030,
            "perp_atr_stop_mult": 1.5,
            "breakeven_r": 1.25,
            "trail_activation_r": 1.5,
            "early_trail_r": 0.60,
            "runner_trail_r": 0.50,
            "tight_trail_distance_r": 0.35,
            "stop_loss_r": 1.0,
            "take_profit_r": 0.0,
            "perp_allow_shorts": False,
            "perp_htf_trend_filter": True,
            "use_btc_htf_trend_gate": True,
            "use_short_pullback_ema": True,
            "use_perp_adx_chop_filter": True,
            "use_perp_anti_wick_filter": True,
            "use_perp_tight_slippage": True,
            "profit_aware_time_exit": True,
            "use_extended_5m_time_stop": True,
            "use_fee_covered_breakeven": True,
            "use_midway_risk_reduction": False,
            "use_failed_breakout_exit": False,
            "use_early_stall_exit": False,
        },
    },
    "baseline_10spec": {
        "id": "baseline_10spec",
        "name": "10-Spec Baseline",
        "badge": "HIGH FLOW",
        "stats": "High Trade Flow · Core Safety Only",
        "summary": "5m breakouts with optional entry filters OFF · S8 runner exits & 24b profit-aware time stop · Keeps hard stops, Risk Governor, Cost Gate & RugCheck ON",
        "settings": {
            "perp_timeframe": "5m",
            "preceding_bars": 20,
            "time_bars": 24,
            "perp_stop_min_pct": 0.010,
            "perp_stop_max_pct": 0.030,
            "perp_atr_stop_mult": 1.5,
            "breakeven_r": 1.25,
            "trail_activation_r": 1.5,
            "early_trail_r": 0.60,
            "runner_trail_r": 0.50,
            "tight_trail_distance_r": 0.35,
            "stop_loss_r": 1.0,
            "take_profit_r": 0.0,
            "perp_allow_shorts": True,
            "perp_htf_trend_filter": False,
            "use_btc_htf_trend_gate": False,
            "use_short_pullback_ema": False,
            "use_perp_adx_chop_filter": False,
            "use_perp_anti_wick_filter": False,
            "use_perp_tight_slippage": False,
            "profit_aware_time_exit": True,
            "use_extended_5m_time_stop": False,
            "use_fee_covered_breakeven": False,
            "use_midway_risk_reduction": False,
            "use_failed_breakout_exit": False,
            "use_early_stall_exit": False,
        },
    },
}

STRATEGY_PRESETS_ORDER = ("g1_hybrid", "g1_long_only", "baseline_10spec")


def _extract_effective_strategy_values(settings: Dict[str, Any]) -> Dict[str, Any]:
    scout_cfg = settings.get("scout") or {}
    exits_cfg = settings.get("exits") or {}
    opt_cfg = settings.get("optional_entry_filters") or {}
    pexit_cfg = settings.get("perp_exit") or {}
    return {
        "perp_timeframe": str(scout_cfg.get("perp_timeframe", "5m")),
        "preceding_bars": int(scout_cfg.get("preceding_bars", 20)),
        "time_bars": int(exits_cfg.get("time_bars", 24)),
        "perp_stop_min_pct": round(float(scout_cfg.get("perp_stop_min_pct", 0.010)), 6),
        "perp_stop_max_pct": round(float(scout_cfg.get("perp_stop_max_pct", 0.030)), 6),
        "perp_atr_stop_mult": float(scout_cfg.get("perp_atr_stop_mult", 1.5)),
        "stop_loss_r": float(pexit_cfg.get("stop_loss_r", 1.0)),
        "take_profit_r": float(pexit_cfg.get("take_profit_r", 0.0)),
        "breakeven_r": float(pexit_cfg.get("breakeven_r", 1.25)),
        "trail_activation_r": float(pexit_cfg.get("trail_activation_r", 1.5)),
        "early_trail_r": float(pexit_cfg.get("early_trail_r", 0.60)),
        "runner_trail_r": float(pexit_cfg.get("runner_trail_r", 0.50)),
        "tight_trail_distance_r": float(pexit_cfg.get("tight_trail_distance_r", 0.35)),
        "perp_allow_shorts": bool(scout_cfg.get("perp_allow_shorts", True)),
        "perp_htf_trend_filter": bool(opt_cfg.get("perp_htf_trend_filter", True)),
        "use_btc_htf_trend_gate": bool(opt_cfg.get("use_btc_htf_trend_gate", True)),
        "use_short_pullback_ema": bool(opt_cfg.get("use_short_pullback_ema", True)),
        "use_perp_adx_chop_filter": bool(opt_cfg.get("use_perp_adx_chop_filter", True)),
        "use_perp_anti_wick_filter": bool(opt_cfg.get("use_perp_anti_wick_filter", True)),
        "use_perp_tight_slippage": bool(opt_cfg.get("use_perp_tight_slippage", True)),
        "profit_aware_time_exit": bool(pexit_cfg.get("profit_aware_time_exit", True)),
        "use_extended_5m_time_stop": bool(pexit_cfg.get("use_extended_5m_time_stop", True)),
        "use_fee_covered_breakeven": bool(pexit_cfg.get("use_fee_covered_breakeven", True)),
        "use_midway_risk_reduction": bool(pexit_cfg.get("use_midway_risk_reduction", False)),
        "use_failed_breakout_exit": bool(pexit_cfg.get("use_failed_breakout_exit", False)),
        "use_early_stall_exit": bool(pexit_cfg.get("use_early_stall_exit", False)),
    }


def detect_active_preset(settings: Dict[str, Any]) -> str:
    """Return the matching preset ID from STRATEGY_PRESETS, or 'custom'."""
    eff = _extract_effective_strategy_values(settings)
    for pid in STRATEGY_PRESETS_ORDER:
        preset_vals = STRATEGY_PRESETS[pid]["settings"]
        matched = True
        for k, expected in preset_vals.items():
            actual = eff.get(k)
            if isinstance(expected, float):
                if abs(float(actual or 0.0) - expected) > 1e-6:
                    matched = False
                    break
            elif actual != expected:
                matched = False
                break
        if matched:
            return pid
    return "custom"


def get_strategy_presets_list() -> List[Dict[str, Any]]:
    return [
        {
            "id": STRATEGY_PRESETS[pid]["id"],
            "name": STRATEGY_PRESETS[pid]["name"],
            "badge": STRATEGY_PRESETS[pid]["badge"],
            "stats": STRATEGY_PRESETS[pid]["stats"],
            "summary": STRATEGY_PRESETS[pid]["summary"],
            "settings": dict(STRATEGY_PRESETS[pid]["settings"]),
        }
        for pid in STRATEGY_PRESETS_ORDER
    ]


def build_strategy_config(
    settings: Dict[str, Any],
    overrides: Dict[str, Any] | None = None,
) -> Dict[str, Any]:
    """Build the HUD strategy_config payload reflecting live settings + DB overrides."""
    scout_cfg = settings.get("scout") or {}
    exits_cfg = settings.get("exits") or {}
    pexit_cfg = settings.get("perp_exit") or {}
    eff = _extract_effective_strategy_values(settings)
    active_preset = detect_active_preset(settings)
    name_map = {
        "g1_hybrid": "G1 Hybrid S8 (5m L:BO / S:Pullback + S8 Exits + 3/6 Cap)",
        "g1_long_only": "G1 Long-Only S8 (5m LONG Breakouts + S8 Exits + 3/6 Cap)",
        "baseline_10spec": "10-Spec High-Frequency Baseline (S8 Exits, Core Safety Only)",
        "custom": "Custom Strategy Configuration",
    }
    daily_loss_limit_pct = round(float(settings.get("pause_at_daily_loss", 0.01)) * 100.0, 2)
    ov = dict(overrides or {})
    return {
        "name": name_map.get(active_preset, "Custom Strategy Configuration"),
        "active_preset": active_preset,
        "has_overrides": bool(ov),
        "overrides": ov,
        "mode": str(settings.get("mode", "PAPER")).upper(),
        "timeframe": eff["perp_timeframe"],
        "perp_timeframe": eff["perp_timeframe"],
        "preceding_bars": eff["preceding_bars"],
        "time_bars": int(exits_cfg.get("time_bars", eff["time_bars"])),
        "atr_stop_mult": float(scout_cfg.get("perp_atr_stop_mult", 1.5)),
        "stop_min_pct": round(eff["perp_stop_min_pct"] * 100.0, 2),
        "stop_max_pct": round(eff["perp_stop_max_pct"] * 100.0, 2),
        "perp_allow_shorts": eff["perp_allow_shorts"],
        "perp_htf_trend_filter": eff["perp_htf_trend_filter"],
        "use_btc_htf_trend_gate": eff["use_btc_htf_trend_gate"],
        "use_short_pullback_ema": eff["use_short_pullback_ema"],
        "use_perp_adx_chop_filter": eff["use_perp_adx_chop_filter"],
        "use_perp_anti_wick_filter": eff["use_perp_anti_wick_filter"],
        "use_perp_tight_slippage": eff["use_perp_tight_slippage"],
        "perp_tight_max_spread_bp": float(scout_cfg.get("perp_tight_max_spread_bp", 6.0)),
        "perp_tight_max_book_loss_bp": float(scout_cfg.get("perp_tight_max_book_loss_bp", 8.0)),
        "short_pullback_ema_period": int(scout_cfg.get("short_pullback_ema_period", 20)),
        "htf_timeframe": str(scout_cfg.get("htf_timeframe", "1h")),
        "hl_taker_fee_bp": float(settings.get("hl_taker_fee_bp", 4.5)),
        "meme_stop_pct": round(float(scout_cfg.get("meme_stop_pct", 0.06)) * 100.0, 2),
        "max_same_side_perps": int(settings.get("max_same_side_perps", 3)),
        "max_open_perps": int((settings.get("open_positions_max_by_lane") or {}).get("perp", settings.get("open_positions_max", 6))),
        "pause_at_daily_loss_pct": daily_loss_limit_pct,
        "profit_aware_time_exit": eff["profit_aware_time_exit"],
        "time_exit_max_r": float(pexit_cfg.get("time_exit_max_r", 0.35)),
        "use_extended_5m_time_stop": eff["use_extended_5m_time_stop"],
        "extended_5m_time_bars": int(pexit_cfg.get("extended_5m_time_bars", 48)),
        "use_fee_covered_breakeven": eff["use_fee_covered_breakeven"],
        "fee_covered_breakeven_r": float(pexit_cfg.get("fee_covered_breakeven_r", 0.20)),
        "fee_covered_breakeven_min_bp": float(pexit_cfg.get("fee_covered_breakeven_min_bp", 15.0)),
        "use_midway_risk_reduction": eff["use_midway_risk_reduction"],
        "midway_reduce_r": float(pexit_cfg.get("midway_reduce_r", 0.65)),
        "midway_stop_r": float(pexit_cfg.get("midway_stop_r", -0.35)),
        "use_failed_breakout_exit": eff["use_failed_breakout_exit"],
        "use_early_stall_exit": eff["use_early_stall_exit"],
        "stop_loss_r": eff["stop_loss_r"],
        "take_profit_r": eff["take_profit_r"],
        "breakeven_r": float(pexit_cfg.get("breakeven_r", 1.25)),
        "breakeven_offset_r": float(pexit_cfg.get("breakeven_offset_r", 0.10)),
        "trail_activation_r": float(pexit_cfg.get("trail_activation_r", 1.5)),
        "early_trail_r": float(pexit_cfg.get("early_trail_r", 0.60)),
        "partial_r": float(pexit_cfg.get("partial_r", 2.0)),
        "partial_fraction": float(pexit_cfg.get("partial_fraction", 0.0)),
        "runner_trail_r": float(pexit_cfg.get("runner_trail_r", 0.50)),
        "tight_trail_r": float(pexit_cfg.get("tight_trail_r", 3.0)),
        "tight_trail_distance_r": float(pexit_cfg.get("tight_trail_distance_r", 0.35)),
    }


def handle_control_strategy(
    db: DeskDB,
    payload: Any,
    *,
    settings_path: Path = SETTINGS_PATH,
) -> tuple[int, Dict[str, Any]]:
    """Apply a recommended strategy preset, individual allowlisted toggles, or reset to defaults.

    Persists overrides in desk.db meta (never mutating settings.yaml) so updates
    apply live on the next cycle without Docker restart or dirtying git pull.
    """
    if not isinstance(payload, dict) or not payload:
        return 400, {"ok": False, "error": "JSON object with preset, toggles, or reset: true is required"}

    # Reject any attempt to sneak forbidden/safety keys at top level
    for k in payload.keys():
        if str(k) in FORBIDDEN_STRATEGY_KEYS:
            return 403, {"ok": False, "error": f"Safety key '{k}' is locked ON and cannot be modified via API"}

    allowed_top = {"preset", "toggles", "reset"}
    unknown_top = [str(k) for k in payload.keys() if str(k) not in allowed_top]
    if unknown_top:
        return 400, {"ok": False, "error": f"Unknown payload field(s): {', '.join(unknown_top)}"}

    # 1. Reset to settings.yaml defaults
    if payload.get("reset") is True:
        db.set_meta(STRATEGY_OVERRIDES_META_KEY, "{}")
        settings = load_settings(path=settings_path)
        cfg = build_strategy_config(settings, {})
        db.log_event(
            "hud",
            "STRATEGY_UPDATED",
            f"Strategy overrides reset to settings.yaml defaults (active_preset={cfg['active_preset']})",
            level="INFO",
        )
        return 200, {
            "ok": True,
            "action": "reset",
            "active_preset": cfg["active_preset"],
            "overrides": {},
            "strategy_config": cfg,
        }

    # 2. Apply recommended preset atomically
    if "preset" in payload:
        preset_id = str(payload.get("preset") or "").strip().lower()
        if preset_id not in STRATEGY_PRESETS:
            return 400, {
                "ok": False,
                "error": f"Unknown strategy preset '{preset_id}'. Valid presets: {', '.join(STRATEGY_PRESETS_ORDER)}",
            }
        preset_settings = dict(STRATEGY_PRESETS[preset_id]["settings"])
        db.set_meta(STRATEGY_OVERRIDES_META_KEY, json.dumps(preset_settings, sort_keys=True))
        settings = load_settings(path=settings_path)
        apply_strategy_overrides(settings, preset_settings)
        cfg = build_strategy_config(settings, preset_settings)
        db.log_event(
            "hud",
            "STRATEGY_UPDATED",
            f"Strategy preset activated: {preset_id} ({STRATEGY_PRESETS[preset_id]['name']})",
            level="INFO",
        )
        return 200, {
            "ok": True,
            "action": "preset",
            "preset": preset_id,
            "active_preset": cfg["active_preset"],
            "overrides": preset_settings,
            "strategy_config": cfg,
        }

    # 3. Update one or more allowlisted toggles
    if "toggles" in payload:
        toggles = payload.get("toggles")
        if not isinstance(toggles, dict) or not toggles:
            return 400, {"ok": False, "error": "'toggles' must be a non-empty JSON object"}

        validated: Dict[str, Any] = {}
        for raw_k, raw_v in toggles.items():
            k = str(raw_k)
            if k in FORBIDDEN_STRATEGY_KEYS:
                return 403, {"ok": False, "error": f"Safety key '{k}' is locked ON and cannot be modified via API"}
            if k not in API_TOGGLABLE_KEYS:
                return 400, {"ok": False, "error": f"Unknown or non-togglable strategy key: '{k}'"}
            ok, coerced = _coerce_override_value(k, raw_v)
            if not ok:
                expected_hint = "'15m' or '5m'" if k == "perp_timeframe" else "boolean true/false"
                return 400, {"ok": False, "error": f"Invalid value for '{k}': expected {expected_hint}"}
            validated[k] = coerced

        current = get_strategy_overrides(db)
        current.update(validated)
        db.set_meta(STRATEGY_OVERRIDES_META_KEY, json.dumps(current, sort_keys=True))
        settings = load_settings(path=settings_path)
        apply_strategy_overrides(settings, current)
        cfg = build_strategy_config(settings, current)
        changed_summary = ", ".join(f"{k}={v}" for k, v in sorted(validated.items()))
        db.log_event(
            "hud",
            "STRATEGY_UPDATED",
            f"Strategy toggles updated: {changed_summary} (active_preset={cfg['active_preset']})",
            level="INFO",
        )
        return 200, {
            "ok": True,
            "action": "toggles",
            "changed": validated,
            "active_preset": cfg["active_preset"],
            "overrides": current,
            "strategy_config": cfg,
        }

    return 400, {"ok": False, "error": "Expected 'preset', 'toggles', or 'reset': true"}
