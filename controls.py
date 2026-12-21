"""Guarded Go-Live readiness evaluation and 1-tap Emergency Pause / Force-PAPER controls."""
from __future__ import annotations

import os
import re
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
