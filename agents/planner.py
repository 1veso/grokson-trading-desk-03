"""Agent 5 — Planner: conditional trade plans, invalidation below breakout, one reason to wait, fill recalculation."""
from __future__ import annotations

import uuid
from typing import Any, Dict, Optional

from db import DeskDB, load_settings
from governor import RiskGovernor, group_for_symbol


class PlannerAgent:
    def __init__(self, db: DeskDB, governor: RiskGovernor, settings: Optional[Dict[str, Any]] = None):
        self.db = db
        self.governor = governor
        self.settings = settings or load_settings()

    def build_ticket(
        self,
        symbol: str,
        lane: str,
        trigger_price: float,
        worst_entry: float,
        stop_price: float,
        signal_bar_ts: int,
        cost_bp: float,
        rule_hash: str = "v1",
        breakout_level: Optional[float] = None,
        reason_to_wait: str = "Wait for 5m bar close confirmation & bounded IOC fill <= worst_entry",
        equity_override: Optional[float] = None,
        side: str = "LONG",
        max_notional_usd: Optional[float] = None,
    ) -> Dict[str, Any]:
        target_r = float(self.settings["exits"]["target_r"])
        time_bars = int(self.settings["exits"]["time_bars"])
        sizing = self.governor.size_for_trade(lane, worst_entry, stop_price, equity_usd=equity_override)
        r_unit = sizing["r_unit"]
        side = str(side or "LONG").upper()
        sgn = -1.0 if side == "SHORT" else 1.0
        target_price = round(worst_entry + sgn * target_r * r_unit, 8) if r_unit > 0 else 0.0
        expiry_bar_ts = int(signal_bar_ts) + 300_000
        invalidate_below = round(breakout_level if breakout_level is not None else trigger_price * 0.999, 8)

        qty = float(sizing["qty"])
        notional_usd = float(sizing["notional_usd"])
        risk_usd = float(sizing["risk_usd"])
        risk_pct = float(sizing["risk_pct"])
        if max_notional_usd is not None and float(max_notional_usd) > 0.0 and notional_usd > float(max_notional_usd):
            cap_usd = float(max_notional_usd)
            scale = cap_usd / notional_usd
            notional_usd = round(cap_usd, 4)
            qty = round(notional_usd / worst_entry, 6) if worst_entry > 0 else round(qty * scale, 6)
            risk_usd = round(r_unit * qty, 4)
            eq = float(equity_override) if equity_override is not None else self.governor.get_equity()
            risk_pct = round(risk_usd / eq, 6) if eq > 0 else round(risk_pct * scale, 6)

        ticket = {
            "id": f"TKT-{uuid.uuid4().hex[:10].upper()}",
            "lane": lane,
            "symbol": symbol,
            "group_name": group_for_symbol(symbol, lane),
            "side": side,
            "trigger_price": round(trigger_price, 8),
            "worst_entry": round(worst_entry, 8),
            "invalidate_below": invalidate_below,
            "stop_price": round(stop_price, 8),
            "target_price": target_price,
            "r_unit": r_unit,
            "qty": qty,
            "notional_usd": notional_usd,
            "risk_usd": risk_usd,
            "risk_pct": risk_pct,
            "cost_bp": round(cost_bp, 4),
            "rule_hash": rule_hash,
            "max_bars": time_bars,
            "expiry_bar_ts": expiry_bar_ts,
            "reason_to_wait": reason_to_wait,
        }
        self.db.heartbeat("planner", "OK", f"Built {ticket['id']} for {symbol} qty={ticket['qty']}")
        return ticket

    @staticmethod
    def is_expired_or_invalidated(ticket: Dict[str, Any], current_price: float, now_ms: int) -> Optional[str]:
        if now_ms > int(ticket.get("expiry_bar_ts", now_ms + 1)):
            return "EXPIRED:next_bar_window_closed"
        side = str(ticket.get("side") or "LONG").upper()
        stop_px = float(ticket.get("stop_price") or 0.0)
        worst_entry = float(ticket.get("worst_entry") or 0.0)
        if side == "SHORT":
            if stop_px > 0.0 and current_price >= stop_px:
                return f"INVALIDATED:short_price={current_price}>=stop={stop_px}"
            if worst_entry > 0.0 and current_price < worst_entry:
                return f"INVALIDATED:short_price={current_price}<worst_entry={worst_entry}"
            return None
        if current_price < float(ticket.get("invalidate_below", 0.0)):
            return f"INVALIDATED:price={current_price}<breakout={ticket['invalidate_below']}"
        if stop_px > 0.0 and current_price <= stop_px:
            return f"INVALIDATED:price={current_price}<=stop={stop_px}"
        return None

    def recalculate_from_fill(self, ticket: Dict[str, Any], actual_fill_price: float, filled_qty: float) -> Dict[str, Any]:
        target_r = float(self.settings["exits"]["target_r"])
        stop_px = float(ticket["stop_price"])
        short = str(ticket.get("side") or "LONG").upper() == "SHORT"
        r_unit = max(1e-9, (stop_px - actual_fill_price) if short else (actual_fill_price - stop_px))
        target_px = round(actual_fill_price + (-1.0 if short else 1.0) * target_r * r_unit, 8)
        notional = round(actual_fill_price * filled_qty, 4)
        risk_usd = round(r_unit * filled_qty, 4)
        eq = self.governor.get_equity()
        risk_pct = round(risk_usd / eq, 6) if eq > 0 else 0.0
        return {
            **ticket,
            "entry_price": round(actual_fill_price, 8),
            "r_unit": round(r_unit, 8),
            "target_price": target_px,
            "qty": round(filled_qty, 6),
            "notional_usd": notional,
            "risk_usd": risk_usd,
            "risk_pct": risk_pct,
        }
