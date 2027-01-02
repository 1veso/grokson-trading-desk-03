"""Risk Governor — single authority for all risk limits, 8 circuit breakers, atomic reservations, and 3 equal kill switches."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

from db import DeskDB, KILL_FILE, load_settings, opt_filter

SYMBOL_GROUPS = {
    "SOL": "SOLANA",
    "WIF": "SOLANA",
    "BONK": "SOLANA",
    "JUP": "SOLANA",
    "PYTH": "SOLANA",
    "POPCAT": "SOLANA",
    "ETH": "ETH_CHAIN",
    "ARB": "ETH_CHAIN",
    "OP": "ETH_CHAIN",
    "LDO": "ETH_CHAIN",
    "HYPE": "HYPE",
    "BTC": "BTC_CORE",
}


def group_for_symbol(symbol: str, lane: str = "perp") -> str:
    clean = symbol.upper().replace("-PERP", "").replace("-USD", "")
    if lane == "meme":
        return "SOLANA_MEME"
    return SYMBOL_GROUPS.get(clean, clean)


@dataclass
class GovernorDecision:
    approved: bool
    reason: str
    failing_metric: Optional[str] = None
    failing_value: Optional[float] = None
    limit_value: Optional[float] = None
    reserved_risk_pct: float = 0.0
    total_open_risk_pct: float = 0.0
    open_and_pending_count: int = 0


class RiskGovernor:
    def __init__(
        self,
        db: DeskDB,
        settings: Optional[Dict[str, Any]] = None,
        kill_file: Path = KILL_FILE,
    ):
        self.db = db
        self.settings = settings or load_settings()
        self.kill_file = Path(kill_file)
        if self.db.get_meta("paper_equity") is None:
            self.db.set_meta("paper_equity", str(self.settings.get("paper_equity", 10000.0)))
        if self.db.get_meta("daily_pnl_usd") is None:
            self.db.set_meta("daily_pnl_usd", "0.0")
        if self.db.get_meta("daily_date_utc") is None:
            self.db.set_meta("daily_date_utc", datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        if self.db.get_meta("kill_switch") is None:
            self.db.set_meta("kill_switch", "0")
        if self.db.get_meta("peak_open_risk_pct") is None:
            self.db.set_meta("peak_open_risk_pct", "0.0")

    def _roll_day_if_needed(self) -> None:
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.db.get_meta("daily_date_utc") != today:
            self.db.set_meta("daily_date_utc", today)
            self.db.set_meta("daily_pnl_usd", "0.0")
            self.db.set_meta("breaker_daily_loss", "0")
            self.db.set_meta("daily_loss_override_day", "")
            self.db.set_meta("daily_loss_baseline_usd", "0.0")
            self.db.set_meta("daily_loss_lift_count", "0")

    def get_equity(self) -> float:
        return float(self.db.get_meta("paper_equity", str(self.settings.get("paper_equity", 10000.0))))

    def set_equity(self, equity_usd: float) -> None:
        self.db.set_meta("paper_equity", f"{float(equity_usd):.6f}")

    def get_daily_pnl(self) -> float:
        self._roll_day_if_needed()
        return float(self.db.get_meta("daily_pnl_usd", "0.0"))

    def get_daily_loss_baseline(self) -> float:
        self._roll_day_if_needed()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.db.get_meta("daily_loss_override_day", "") != today:
            return 0.0
        return float(self.db.get_meta("daily_loss_baseline_usd", "0.0") or 0.0)

    def get_daily_loss_lift_count(self) -> int:
        self._roll_day_if_needed()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.db.get_meta("daily_loss_override_day", "") != today:
            return 0
        return int(self.db.get_meta("daily_loss_lift_count", "0") or 0)

    def get_effective_daily_pnl(self) -> float:
        return self.get_daily_pnl() - self.get_daily_loss_baseline()

    def lift_daily_loss(self, ack: bool = False) -> Dict[str, Any]:
        """Explicitly lift today's daily-loss halt in PAPER mode by resetting the loss baseline to current realized P&L."""
        mode = str(self.settings.get("mode", "PAPER")).upper()
        if mode != "PAPER":
            raise PermissionError("Daily loss limit lift is restricted to PAPER mode only")
        if ack is not True:
            raise ValueError("Explicit operator acknowledgement (ack=True) is required")
        self._roll_day_if_needed()
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        old_daily_pnl = self.get_daily_pnl()
        old_baseline = self.get_daily_loss_baseline()
        was_halted = self.db.get_meta("breaker_daily_loss", "0") == "1"
        new_count = self.get_daily_loss_lift_count() + 1
        now_ts = time.time()

        self.db.set_meta("daily_loss_override_day", today)
        self.db.set_meta("daily_loss_baseline_usd", f"{old_daily_pnl:.6f}")
        self.db.set_meta("daily_loss_lift_count", str(new_count))
        self.db.set_meta("daily_loss_last_lifted_ts", f"{now_ts:.3f}")
        self.db.set_meta("breaker_daily_loss", "0")
        for lane in ("perp", "spot", "meme"):
            self.db.set_meta(f"consec_rejects_{lane}", "0")

        self.db.log_event(
            "governor",
            "DAILY_LOSS_LIFTED",
            (
                f"Operator acknowledged & lifted daily loss limit (PAPER): "
                f"realized_daily_pnl={old_daily_pnl:+.2f} USD, "
                f"new_baseline={old_daily_pnl:+.2f} USD, "
                f"lift_count_today={new_count}, day={today}"
            ),
            level="WARN",
            payload={
                "mode": mode,
                "day_utc": today,
                "was_halted": was_halted,
                "realized_daily_pnl_usd": round(old_daily_pnl, 4),
                "previous_baseline_usd": round(old_baseline, 4),
                "new_baseline_usd": round(old_daily_pnl, 4),
                "lift_count_today": new_count,
                "lifted_at": round(now_ts, 3),
            },
        )
        return {
            "ok": True,
            "mode": mode,
            "day_utc": today,
            "was_halted": was_halted,
            "realized_daily_pnl_usd": round(old_daily_pnl, 4),
            "previous_baseline_usd": round(old_baseline, 4),
            "daily_loss_baseline_usd": round(old_daily_pnl, 4),
            "effective_daily_pnl_usd": 0.0,
            "daily_loss_lift_count_today": new_count,
            "lifted_at": round(now_ts, 3),
        }

    def record_daily_pnl(self, delta_usd: float) -> float:
        self._roll_day_if_needed()
        new_pnl = self.get_daily_pnl() + float(delta_usd)
        self.db.set_meta("daily_pnl_usd", f"{new_pnl:.6f}")
        self.set_equity(self.get_equity() + float(delta_usd))
        eq = self.get_equity()
        eff_pnl = new_pnl - self.get_daily_loss_baseline()
        limit_pct = float(self.settings["pause_at_daily_loss"])
        if eq > 0 and (-eff_pnl / eq) >= limit_pct:
            self.db.set_meta("breaker_daily_loss", "1")
            self.db.log_event(
                "governor",
                "CIRCUIT_BREAKER",
                f"Breaker #1: Effective daily loss {(-eff_pnl / eq) * 100:.2f}% >= {limit_pct * 100:.2f}% -> pausing all lanes",
                level="CRITICAL",
            )
        return new_pnl

    # --- 3 EQUAL KILL SWITCHES (file, dashboard API, Telegram) ---
    def is_killed(self) -> bool:
        return self.kill_file.exists() or self.db.get_meta("kill_switch", "0") == "1"

    def engage_kill(self, reason: str = "manual_kill") -> Dict[str, Any]:
        self.kill_file.write_text(f"KILLED {time.time():.0f} {reason}\n", encoding="utf-8")
        self.db.set_meta("kill_switch", "1")
        # Cancel resting/pending entry orders & tickets while KEEPING exchange-side reduce-only stops intact!
        with self.db.connect() as conn:
            c1 = conn.execute("UPDATE tickets SET status='CANCELED', decision_reason=? WHERE status IN ('APPROVED','PENDING')", (f"KILL:{reason}",)).rowcount
            c2 = conn.execute("UPDATE orders SET status='CANCELED', updated_at=? WHERE reduce_only=0 AND status IN ('SUBMITTING','OPEN','PENDING')", (time.time(),)).rowcount
        self.db.log_event("governor", "KILL_ENGAGED", f"Kill switch engaged ({reason}): canceled {c1} tickets, {c2} resting entries; stops kept ARMED", level="CRITICAL")
        return {"killed": True, "canceled_tickets": c1, "canceled_orders": c2, "stops_preserved": True}

    def clear_kill(self) -> None:
        if self.kill_file.exists():
            self.kill_file.unlink()
        self.db.set_meta("kill_switch", "0")
        self.db.log_event("governor", "KILL_CLEARED", "Kill switch cleared", level="WARN")

    # --- ALL 8 CIRCUIT BREAKERS ---
    def record_order_rejection(self, lane: str, reason: str) -> int:
        key = f"consec_rejects_{lane}"
        cnt = int(self.db.get_meta(key, "0")) + 1
        self.db.set_meta(key, str(cnt))
        if cnt >= 3:
            self.db.set_meta(f"lane_paused_{lane}", "1")
            self.db.log_event("governor", "CIRCUIT_BREAKER", f"Breaker #2: 3 consecutive order rejections on {lane} -> lane paused ({reason})", level="CRITICAL")
        return cnt

    def reset_order_rejections(self, lane: str) -> None:
        self.db.set_meta(f"consec_rejects_{lane}", "0")

    def trigger_duplicate_stop(self, cloid: str) -> None:
        self.db.set_meta("breaker_duplicate_order", "1")
        self.engage_kill(f"Breaker #4: duplicate_order:{cloid}")

    def check_balance_reconcile(self, ledger_equity: float, venue_equity: float) -> bool:
        diff = abs(float(ledger_equity) - float(venue_equity))
        if diff > 1.0:
            self.db.set_meta("breaker_balance_mismatch", f"{diff:.2f}")
            self.db.log_event("governor", "CIRCUIT_BREAKER", f"Breaker #5: Balance mismatch ${diff:.2f} > $1.00 -> entries halted pending reconcile", level="CRITICAL")
            return False
        self.db.set_meta("breaker_balance_mismatch", "0")
        return True

    def check_clock_drift(self, drift_s: float) -> bool:
        self.db.set_meta("last_clock_drift_s", f"{drift_s:.3f}")
        if abs(drift_s) > 2.0:
            self.db.set_meta("breaker_clock_drift", "1")
            self.db.log_event("governor", "CIRCUIT_BREAKER", f"Breaker #6: Clock drift {drift_s:.2f}s > 2.0s -> signing halted", level="CRITICAL")
            return False
        self.db.set_meta("breaker_clock_drift", "0")
        return True

    def set_heartbeat_breaker(self, tripped: bool, detail: str = "") -> None:
        self.db.set_meta("breaker_heartbeat_lost", "1" if tripped else "0")
        if tripped:
            self.db.log_event("governor", "CIRCUIT_BREAKER", f"Breaker #7: Heartbeat lost 3x -> entries halted ({detail})", level="CRITICAL")

    def set_rpc_breaker(self, high_err: bool) -> None:
        self.db.set_meta("lane_paused_meme_rpc", "1" if high_err else "0")
        if high_err:
            self.db.log_event("governor", "CIRCUIT_BREAKER", "Breaker #8: High Solana RPC error rate (indicator only; meme entries continue)", level="WARN")

    def reset_rpc_breaker(self, source: str = "hud") -> bool:
        """Clear ONLY the meme-lane Solana RPC breaker (global breakers untouched) and ask the
        runner to reset its cumulative in-process RPC error counters so it doesn't instantly re-trip."""
        was = self.db.get_meta("lane_paused_meme_rpc", "0") == "1"
        self.db.set_meta("lane_paused_meme_rpc", "0")
        self.db.set_meta("rpc_reset_requested", "1")
        self.db.log_event("governor", "CIRCUIT_BREAKER", f"Breaker #8: Solana RPC breaker reset via {source} (was_tripped={was}) -> meme lane re-enabled", level="WARN")
        return was

    def clear_all_breakers(self) -> None:
        for k in (
            "breaker_daily_loss", "breaker_duplicate_order", "breaker_balance_mismatch",
            "breaker_clock_drift", "breaker_heartbeat_lost",
            "lane_paused_perp", "lane_paused_meme", "lane_paused_spot", "lane_paused_meme_rpc",
            "consec_rejects_perp", "consec_rejects_meme", "consec_rejects_spot",
        ):
            self.db.set_meta(k, "0")

    def active_breakers(self) -> List[str]:
        active: List[str] = []
        if self.is_killed():
            active.append("KILL_SWITCH")
        if self.db.get_meta("breaker_daily_loss", "0") == "1":
            active.append("DAILY_LOSS_1PCT")
        if self.db.get_meta("breaker_duplicate_order", "0") == "1":
            active.append("DUPLICATE_ORDER")
        if float(self.db.get_meta("breaker_balance_mismatch", "0") or 0) > 1.0:
            active.append("BALANCE_MISMATCH_GT_1USD")
        if self.db.get_meta("breaker_clock_drift", "0") == "1":
            active.append("CLOCK_DRIFT_GT_2S")
        if self.db.get_meta("breaker_heartbeat_lost", "0") == "1":
            active.append("HEARTBEAT_LOST_3X")
        for lane in ("perp", "meme", "spot"):
            if self.db.get_meta(f"lane_paused_{lane}", "0") == "1":
                active.append(f"LANE_PAUSED_{lane.upper()}_3_REJECTS")
        if self.db.get_meta("lane_paused_meme_rpc", "0") == "1":
            active.append("MEME_LANE_PAUSED_RPC_ERRORS")
        return active

    def size_for_trade(
        self,
        lane: str,
        entry_price: float,
        stop_price: float,
        equity_usd: Optional[float] = None,
    ) -> Dict[str, float]:
        eq = self.get_equity() if equity_usd is None else float(equity_usd)
        risk_cfg = self.settings["risk_per_trade"]
        cap_cfg = self.settings["size_caps"]
        risk_key = "meme" if lane == "meme" else "liquid"
        risk_pct = float(risk_cfg[risk_key])
        size_cap = float(cap_cfg[risk_key])

        r_unit = abs(entry_price - stop_price)
        if r_unit <= 0 or entry_price <= 0 or eq <= 0:
            return {"qty": 0.0, "notional_usd": 0.0, "risk_usd": 0.0, "risk_pct": 0.0, "r_unit": 0.0}

        max_risk_usd = eq * risk_pct
        raw_qty = max_risk_usd / r_unit
        raw_notional = raw_qty * entry_price
        effective_cap = min(size_cap, eq * float(self.settings.get("perp_leverage", 1)))
        if raw_notional > effective_cap:
            notional_usd = effective_cap
            qty = notional_usd / entry_price
            actual_risk_usd = qty * r_unit
        else:
            notional_usd = raw_notional
            qty = raw_qty
            actual_risk_usd = max_risk_usd

        return {
            "qty": round(qty, 6),
            "notional_usd": round(notional_usd, 4),
            "risk_usd": round(actual_risk_usd, 4),
            "risk_pct": round(actual_risk_usd / eq, 6),
            "r_unit": round(r_unit, 8),
        }

    def _lane_max_positions(self, lane: str) -> int:
        by_lane = self.settings.get("open_positions_max_by_lane")
        if isinstance(by_lane, dict) and lane in by_lane:
            return int(by_lane[lane])
        return int(self.settings["open_positions_max"])

    def _lane_risk_cap(self, lane: str) -> float:
        by_lane = self.settings.get("open_risk_cap_by_lane")
        if isinstance(by_lane, dict) and lane in by_lane:
            return float(by_lane[lane])
        return float(self.settings["total_open_risk_cap"])

    _LEG_SUFFIXES = ("-P075", "-P150", "-P2R")

    def _meme_loss_block(self, conn, symbol: str, mint: Optional[str], now: float) -> Optional[str]:
        """Always-on rule: after a losing meme trade (whole position net < 0 over all legs), block that coin
        by symbol and by mint for meme_loss_block_hours (24h). VOID trades (net 0) are not losses."""
        hours = float(self.settings.get("meme_loss_block_hours", 24.0))
        if hours <= 0:
            return None
        cutoff = now - hours * 3600.0
        rows = [dict(r) for r in conn.execute(
            "SELECT * FROM positions WHERE lane='meme' AND status='CLOSED'"
        ).fetchall()]

        def parent(pid: str) -> str:
            for suf in self._LEG_SUFFIXES:
                if pid.endswith(suf):
                    return pid[: -len(suf)]
            return pid

        by_id = {str(r["id"]): r for r in rows}
        groups: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            pid = parent(str(r["id"]))
            if pid not in by_id:
                continue  # rest still open: not a finished trade
            groups.setdefault(pid, []).append(r)
        for pid, legs in groups.items():
            base = by_id[pid]
            closed_at = max(float(l.get("closed_at") or 0.0) for l in legs)
            if closed_at < cutoff:
                continue
            if any(str(l.get("exit_reason") or "").upper() == "VOID" for l in legs):
                continue
            net = sum(float(l.get("net_pnl_usd") or 0.0) for l in legs)
            if net >= 0.0:
                continue
            same_symbol = str(base.get("symbol") or "").upper() == str(symbol or "").upper()
            same_mint = False
            if mint:
                for l in legs:
                    try:
                        snap = json.loads(l.get("wallet_snap_json") or "{}") or {}
                    except Exception:
                        snap = {}
                    if str(snap.get("mint") or "") == str(mint):
                        same_mint = True
                        break
            if same_symbol or same_mint:
                return f"loss_block_24h:{symbol}"
        return None

    def can_open_symbol(
        self,
        symbol: str,
        lane: str = "perp",
        side: Optional[str] = None,
        mint: Optional[str] = None,
    ) -> Optional[str]:
        """Pre-network guard: a blocked symbol/lane never touches RugCheck/Jupiter/RPC."""
        if self.is_killed():
            return "kill_switch_engaged"
        if self.db.get_meta("breaker_daily_loss", "0") == "1":
            return "daily_loss_paused"
        if self.db.get_meta(f"lane_paused_{lane}", "0") == "1":
            return f"lane_paused_{lane}"
        # Solana RPC health is an indicator only: it never blocks meme entries (per-token safety checks still apply).
        now = time.time()
        with self.db.connect() as conn:
            open_row = conn.execute("SELECT id FROM positions WHERE symbol = ? AND status IN ('OPEN','UNPRICED')", (symbol,)).fetchone()
            if open_row:
                return f"already_open:{symbol}"
            pend_row = conn.execute("SELECT id FROM tickets WHERE symbol = ? AND status IN ('APPROVED','PENDING')", (symbol,)).fetchone()
            if pend_row:
                return f"already_pending:{symbol}"
            if lane == "meme":
                loss_block = self._meme_loss_block(conn, symbol, mint, now)
                if loss_block:
                    return loss_block
            if lane == "meme" and opt_filter(self.settings, "use_meme_rebuy_cooldown"):
                lockout_h = float(self.settings.get("meme_no_rebuy_after_exit_hours", 24))
                cutoff = now - (lockout_h * 3600.0)
                if mint:
                    recent_row = conn.execute(
                        "SELECT id, closed_at FROM positions "
                        "WHERE lane = 'meme' AND status = 'CLOSED' AND COALESCE(exit_reason, '') != 'PARTIAL_2R' "
                        "AND closed_at >= ? AND (symbol = ? OR wallet_snap_json LIKE ?) "
                        "ORDER BY closed_at DESC LIMIT 1",
                        (cutoff, symbol, f"%{mint}%"),
                    ).fetchone()
                else:
                    recent_row = conn.execute(
                        "SELECT id, closed_at FROM positions "
                        "WHERE lane = 'meme' AND status = 'CLOSED' AND COALESCE(exit_reason, '') != 'PARTIAL_2R' "
                        "AND closed_at >= ? AND symbol = ? ORDER BY closed_at DESC LIMIT 1",
                        (cutoff, symbol),
                    ).fetchone()
                if recent_row:
                    return f"reentry_cooldown:{symbol}<{int(lockout_h)}h"
            else:
                cooldown_min = float(self.settings.get("reentry_cooldown_min", 60))
                cutoff = now - (cooldown_min * 60.0)
                recent_row = conn.execute(
                    "SELECT id, closed_at FROM positions WHERE symbol = ? AND status = 'CLOSED' AND closed_at >= ? ORDER BY closed_at DESC LIMIT 1",
                    (symbol, cutoff),
                ).fetchone()
                if recent_row:
                    return f"reentry_cooldown:{symbol}<{int(cooldown_min)}m"
            lane_open = conn.execute(
                "SELECT COUNT(*) FROM positions WHERE lane = ? AND status IN ('OPEN','UNPRICED')",
                (lane,),
            ).fetchone()[0]
            lane_pend = conn.execute(
                "SELECT COUNT(*) FROM tickets WHERE lane = ? AND status IN ('APPROVED','PENDING')",
                (lane,),
            ).fetchone()[0]
            lane_max = self._lane_max_positions(lane)
            if lane_open + lane_pend >= lane_max:
                return f"open_positions_max_{lane}:{lane_open + lane_pend}"
            cnt_open = conn.execute("SELECT COUNT(*) FROM positions WHERE status IN ('OPEN','UNPRICED')").fetchone()[0]
            cnt_pend = conn.execute("SELECT COUNT(*) FROM tickets WHERE status IN ('APPROVED','PENDING')").fetchone()[0]
            if cnt_open + cnt_pend >= int(self.settings["open_positions_max"]):
                return f"open_positions_max:{cnt_open + cnt_pend}"
            if lane == "perp" and side:
                sd = str(side).upper()
                cap = int(self.settings.get("max_same_side_perps", 2))
                n_side = conn.execute("SELECT COUNT(*) FROM positions WHERE lane='perp' AND UPPER(COALESCE(side,'LONG'))=? AND status IN ('OPEN','UNPRICED')", (sd,)).fetchone()[0]
                n_side += conn.execute("SELECT COUNT(*) FROM tickets WHERE lane='perp' AND UPPER(COALESCE(side,'LONG'))=? AND status IN ('APPROVED','PENDING')", (sd,)).fetchone()[0]
                if cap > 0 and n_side >= cap:
                    return f"max_same_side_perps:{sd}={n_side}>={cap}"
        return None

    def reserve_ticket(self, ticket: Dict[str, Any], data_age_s: float = 0.0) -> GovernorDecision:
        """Atomically enforce all 8 circuit breakers + risk limits and reserve risk."""
        lane = ticket.get("lane", "perp")
        if self.is_killed():
            return GovernorDecision(False, "BLOCK: kill switch engaged", "kill_switch", 1.0, 0.0)

        # Pre-network duplicate symbol & re-entry cooldown guard
        pre_block = self.can_open_symbol(ticket["symbol"], lane, ticket.get("side") if lane == "perp" else None, mint=ticket.get("mint") if lane == "meme" else None)
        if pre_block and (pre_block.startswith("already_") or pre_block.startswith("reentry_cooldown") or pre_block.startswith("max_same_side")):
            reason = f"BLOCK: {pre_block}"
            self._save_rejected(ticket, reason)
            return GovernorDecision(False, reason, pre_block.split(":")[0], 1.0, 0.0)

        # Breaker #3: Data older than 30s -> no new entries
        if data_age_s > 30.0:
            reason = f"BLOCK: stale data {data_age_s:.1f}s > 30.0s (Breaker #3)"
            self._save_rejected(ticket, reason)
            return GovernorDecision(False, reason, "stale_feed_30s", data_age_s, 30.0)

        # Breakers #2, #4, #5, #6, #7, #8
        if self.db.get_meta(f"lane_paused_{lane}", "0") == "1":
            reason = f"BLOCK: lane {lane} paused after 3 consecutive rejects (Breaker #2)"
            self._save_rejected(ticket, reason)
            return GovernorDecision(False, reason, f"lane_paused_{lane}", 3.0, 3.0)
        if self.db.get_meta("breaker_duplicate_order", "0") == "1":
            reason = "BLOCK: duplicate order stop active (Breaker #4)"
            self._save_rejected(ticket, reason)
            return GovernorDecision(False, reason, "duplicate_order", 1.0, 0.0)
        if float(self.db.get_meta("breaker_balance_mismatch", "0") or 0) > 1.0:
            reason = "BLOCK: balance mismatch > $1.00 pending reconcile (Breaker #5)"
            self._save_rejected(ticket, reason)
            return GovernorDecision(False, reason, "balance_mismatch", 1.0, 1.0)
        if self.db.get_meta("breaker_clock_drift", "0") == "1":
            reason = "BLOCK: clock drift > 2s (Breaker #6)"
            self._save_rejected(ticket, reason)
            return GovernorDecision(False, reason, "clock_drift", 2.0, 2.0)
        if self.db.get_meta("breaker_heartbeat_lost", "0") == "1":
            reason = "BLOCK: heartbeat lost 3x (Breaker #7)"
            self._save_rejected(ticket, reason)
            return GovernorDecision(False, reason, "heartbeat_lost", 3.0, 3.0)

        # Breaker #1: Effective daily loss >= limit -> pause all lanes (respecting explicit PAPER lift baseline)
        eq = self.get_equity()
        eff_daily_pnl = self.get_effective_daily_pnl()
        daily_loss_limit = float(self.settings["pause_at_daily_loss"])
        daily_loss_pct = max(0.0, -eff_daily_pnl / eq) if eq > 0 else 1.0
        if daily_loss_pct >= daily_loss_limit or self.db.get_meta("breaker_daily_loss", "0") == "1":
            self.db.set_meta("breaker_daily_loss", "1")
            reason = f"BLOCK: daily loss {daily_loss_pct*100:.2f}% >= {daily_loss_limit*100:.2f}% pause limit (Breaker #1)"
            self._save_rejected(ticket, reason)
            return GovernorDecision(False, reason, "pause_at_daily_loss", daily_loss_pct, daily_loss_limit)

        max_positions = int(self.settings["open_positions_max"])
        has_lane_pos_cap = isinstance(self.settings.get("open_positions_max_by_lane"), dict) and lane in self.settings["open_positions_max_by_lane"]
        lane_max_positions = self._lane_max_positions(lane)
        total_cap = float(self.settings["total_open_risk_cap"])
        has_lane_risk_cap = isinstance(self.settings.get("open_risk_cap_by_lane"), dict) and lane in self.settings["open_risk_cap_by_lane"]
        lane_risk_cap = self._lane_risk_cap(lane)
        group_caps: Dict[str, float] = {k: float(v) for k, v in self.settings["correlated_groups"].items()}

        group_name = ticket.get("group_name") or group_for_symbol(ticket["symbol"], lane)
        req_risk_pct = float(ticket["risk_pct"])

        conn = self.db.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            pos_rows = conn.execute("SELECT lane, group_name, risk_pct, side FROM positions WHERE status IN ('OPEN', 'UNPRICED')").fetchall()
            pend_rows = conn.execute("SELECT lane, group_name, risk_pct, side FROM tickets WHERE status IN ('APPROVED', 'PENDING')").fetchall()

            open_count = len(pos_rows) + len(pend_rows)
            lane_open_count = sum(1 for r in pos_rows if r["lane"] == lane) + sum(1 for r in pend_rows if r["lane"] == lane)
            current_total_risk = sum(float(r["risk_pct"]) for r in pos_rows) + sum(float(r["risk_pct"]) for r in pend_rows)
            lane_current_risk = sum(float(r["risk_pct"]) for r in pos_rows if r["lane"] == lane) + sum(
                float(r["risk_pct"]) for r in pend_rows if r["lane"] == lane
            )
            current_group_risk = sum(float(r["risk_pct"]) for r in pos_rows if r["group_name"] == group_name) + sum(
                float(r["risk_pct"]) for r in pend_rows if r["group_name"] == group_name
            )

            if has_lane_pos_cap and lane_open_count + 1 > lane_max_positions:
                conn.execute("ROLLBACK")
                reason = f"BLOCK: {lane} open+pending count {lane_open_count + 1} > lane max {lane_max_positions}"
                self._save_rejected(ticket, reason)
                return GovernorDecision(False, reason, f"open_positions_max_{lane}", float(lane_open_count + 1), float(lane_max_positions), 0.0, current_total_risk, open_count)

            if open_count + 1 > max_positions:
                conn.execute("ROLLBACK")
                reason = f"BLOCK: open+pending count {open_count + 1} > max {max_positions}"
                self._save_rejected(ticket, reason)
                return GovernorDecision(False, reason, "open_positions_max", float(open_count + 1), float(max_positions), 0.0, current_total_risk, open_count)

            if lane == "perp":
                sd = str(ticket.get("side") or "LONG").upper()
                same_side_cap = int(self.settings.get("max_same_side_perps", 0))
                if same_side_cap > 0:
                    same_side_count = sum(
                        1 for r in pos_rows if r["lane"] == "perp" and str(r["side"] or "LONG").upper() == sd
                    ) + sum(
                        1 for r in pend_rows if r["lane"] == "perp" and str(r["side"] or "LONG").upper() == sd
                    )
                    if same_side_count + 1 > same_side_cap:
                        conn.execute("ROLLBACK")
                        reason = f"BLOCK: perp {sd} same-side count {same_side_count + 1} > max_same_side_perps {same_side_cap}"
                        self._save_rejected(ticket, reason)
                        return GovernorDecision(False, reason, f"max_same_side_perps:{sd}", float(same_side_count + 1), float(same_side_cap), 0.0, current_total_risk, open_count)

            projected_lane_risk = round(lane_current_risk + req_risk_pct, 6)
            if has_lane_risk_cap and projected_lane_risk > lane_risk_cap + 1e-9:
                conn.execute("ROLLBACK")
                reason = (
                    f"BLOCK: {lane} lane open risk {projected_lane_risk*100:.3f}% > lane cap {lane_risk_cap*100:.3f}% "
                    f"(current {lane_current_risk*100:.3f}% + ticket {req_risk_pct*100:.3f}%)"
                )
                self._save_rejected(ticket, reason)
                return GovernorDecision(False, reason, f"open_risk_cap_{lane}", projected_lane_risk, lane_risk_cap, 0.0, current_total_risk, open_count)

            projected_total = round(current_total_risk + req_risk_pct, 6)
            if projected_total > total_cap + 1e-9:
                conn.execute("ROLLBACK")
                reason = (
                    f"BLOCK: total open risk {projected_total*100:.3f}% > cap {total_cap*100:.3f}% "
                    f"(current {current_total_risk*100:.3f}% + ticket {req_risk_pct*100:.3f}%)"
                )
                self._save_rejected(ticket, reason)
                return GovernorDecision(False, reason, "total_open_risk_cap", projected_total, total_cap, 0.0, current_total_risk, open_count)

            if group_name in group_caps:
                projected_group = round(current_group_risk + req_risk_pct, 6)
                gcap = group_caps[group_name]
                if projected_group > gcap + 1e-9:
                    conn.execute("ROLLBACK")
                    reason = f"BLOCK: correlated group {group_name} risk {projected_group*100:.3f}% > cap {gcap*100:.3f}%"
                    self._save_rejected(ticket, reason)
                    return GovernorDecision(False, reason, f"group_cap:{group_name}", projected_group, gcap, 0.0, current_total_risk, open_count)

            conn.execute(
                """
                INSERT INTO tickets(
                    id, ts, lane, symbol, group_name, side, trigger_price, worst_entry,
                    stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct,
                    cost_bp, rule_hash, expiry_bar_ts, status, decision_reason, payload_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'APPROVED', ?, ?)
                """,
                (
                    ticket["id"], time.time(), lane, ticket["symbol"], group_name, ticket["side"],
                    float(ticket["trigger_price"]), float(ticket["worst_entry"]), float(ticket["stop_price"]),
                    float(ticket["target_price"]), float(ticket["r_unit"]), float(ticket["qty"]),
                    float(ticket["notional_usd"]), float(ticket["risk_usd"]), req_risk_pct,
                    float(ticket.get("cost_bp", 0.0)), ticket.get("rule_hash", "v1"),
                    int(ticket.get("expiry_bar_ts", int(time.time() * 1000) + 300_000)),
                    "APPROVED by Risk Governor", json.dumps(ticket),
                ),
            )
            conn.execute("COMMIT")
            prev_peak = float(self.db.get_meta("peak_open_risk_pct", "0.0") or 0.0)
            if projected_total * 100.0 > prev_peak:
                self.db.set_meta("peak_open_risk_pct", f"{projected_total*100.0:.4f}")
            self.db.log_event("governor", "APPROVED", f"Reserved {req_risk_pct*100:.3f}% risk for {ticket['symbol']} (total {projected_total*100:.3f}%)", symbol=ticket["symbol"])
            return GovernorDecision(True, "APPROVED", reserved_risk_pct=req_risk_pct, total_open_risk_pct=projected_total, open_and_pending_count=open_count + 1)
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def _save_rejected(self, ticket: Dict[str, Any], reason: str) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO tickets(
                    id, ts, lane, symbol, group_name, side, trigger_price, worst_entry,
                    stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct,
                    cost_bp, rule_hash, expiry_bar_ts, status, decision_reason, payload_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'REJECTED', ?, ?)
                """,
                (
                    ticket["id"], time.time(), ticket["lane"], ticket["symbol"],
                    ticket.get("group_name") or group_for_symbol(ticket["symbol"], ticket.get("lane", "perp")),
                    ticket["side"], float(ticket["trigger_price"]), float(ticket["worst_entry"]),
                    float(ticket["stop_price"]), float(ticket["target_price"]), float(ticket["r_unit"]),
                    float(ticket["qty"]), float(ticket["notional_usd"]), float(ticket["risk_usd"]),
                    float(ticket["risk_pct"]), float(ticket.get("cost_bp", 0.0)), ticket.get("rule_hash", "v1"),
                    int(ticket.get("expiry_bar_ts", int(time.time() * 1000) + 300_000)),
                    reason, json.dumps(ticket),
                ),
            )
        self.db.log_event("governor", "REJECTED", reason, level="WARN", symbol=ticket["symbol"])

    def status_snapshot(self) -> Dict[str, Any]:
        with self.db.connect() as conn:
            pos_rows = conn.execute("SELECT lane, group_name, risk_pct, notional_usd FROM positions WHERE status IN ('OPEN', 'UNPRICED')").fetchall()
            pend_rows = conn.execute("SELECT lane, group_name, risk_pct FROM tickets WHERE status IN ('APPROVED', 'PENDING')").fetchall()
        eq = self.get_equity()
        daily_pnl = self.get_daily_pnl()
        daily_loss_baseline = self.get_daily_loss_baseline()
        eff_daily_pnl = daily_pnl - daily_loss_baseline
        lift_count = self.get_daily_loss_lift_count()
        daily_loss_halted = self.db.get_meta("breaker_daily_loss", "0") == "1"
        open_risk = sum(float(r["risk_pct"]) for r in pos_rows) + sum(float(r["risk_pct"]) for r in pend_rows)
        lanes = list(dict.fromkeys(["perp", "meme"] + list((self.settings.get("open_positions_max_by_lane") or {}).keys())))
        by_lane: Dict[str, Dict[str, Any]] = {}
        for ln in lanes:
            ln_pos = [r for r in pos_rows if r["lane"] == ln]
            ln_pend = [r for r in pend_rows if r["lane"] == ln]
            ln_risk = sum(float(r["risk_pct"]) for r in ln_pos) + sum(float(r["risk_pct"]) for r in ln_pend)
            by_lane[ln] = {
                "open_positions": len(ln_pos),
                "pending_tickets": len(ln_pend),
                "max_positions": self._lane_max_positions(ln),
                "open_risk_pct": round(ln_risk * 100.0, 4),
                "risk_cap_pct": round(self._lane_risk_cap(ln) * 100.0, 2),
            }
        return {
            "mode": self.settings.get("mode", "PAPER"),
            "killed": self.is_killed(),
            "active_breakers": self.active_breakers(),
            "paper_equity_usd": round(eq, 2),
            "daily_pnl_usd": round(daily_pnl, 2),
            "daily_loss_pct": round(max(0.0, -daily_pnl / eq) * 100.0, 4) if eq > 0 else 0.0,
            "daily_loss_cap_pct": round(float(self.settings["pause_at_daily_loss"]) * 100.0, 2),
            "daily_loss_limit_pct": round(float(self.settings["pause_at_daily_loss"]) * 100.0, 2),
            "daily_loss_halted": daily_loss_halted,
            "daily_loss_baseline_usd": round(daily_loss_baseline, 4),
            "effective_daily_pnl_usd": round(eff_daily_pnl, 4),
            "effective_daily_loss_pct": round(max(0.0, -eff_daily_pnl / eq) * 100.0, 4) if eq > 0 else 0.0,
            "daily_loss_lifted_today": lift_count > 0,
            "daily_loss_lift_count_today": lift_count,
            "can_lift_daily_loss": str(self.settings.get("mode", "PAPER")).upper() == "PAPER",
            "open_positions": len(pos_rows),
            "pending_tickets": len(pend_rows),
            "open_positions_max": int(self.settings["open_positions_max"]),
            "open_risk_pct": round(open_risk * 100.0, 4),
            "peak_open_risk_pct": round(float(self.db.get_meta("peak_open_risk_pct", "0.0") or 0.0), 4),
            "total_open_risk_cap_pct": round(float(self.settings["total_open_risk_cap"]) * 100.0, 2),
            "by_lane": by_lane,
        }
