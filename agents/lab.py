"""Agent 3 — Strategy Lab: 60/20/20 chronological split, day-by-day & per-class reporting, canceled/expired log."""
from __future__ import annotations

import hashlib
import json
import statistics
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from db import DeskDB, load_settings


class StrategyLabAgent:
    def __init__(self, db: DeskDB, settings: Optional[Dict[str, Any]] = None):
        self.db = db
        self.settings = settings or load_settings()

    def rule_hash(self) -> str:
        # Every section that can change a trade. Trades with different hashes must never be pooled in one result.
        sections = (
            "scout", "exits", "perp_exit", "meme_exit", "meme_tripwires", "meme_confluence", "cost_gate",
            "optional_entry_filters", "copy_signals", "macro_regime", "risk_per_trade", "size_caps",
            "open_positions_max", "open_positions_max_by_lane", "max_same_side_perps", "total_open_risk_cap",
            "open_risk_cap_by_lane", "correlated_groups", "pause_at_daily_loss", "reentry_cooldown_min",
            "meme_no_rebuy_after_exit_hours", "perp_leverage", "hl_taker_fee_bp",
        )
        spec = {"code_rev": 2, **{k: self.settings.get(k) for k in sections}}
        return hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()[:12]

    def _simulate_slice(
        self,
        bars: List[Dict[str, Any]],
        entry_delay: int = 1,
        round_trip_fee_bp: float = 7.0,
        spread_bp: float = 2.0,
        slippage_bp: float = 3.0,
    ) -> Dict[str, Any]:
        n = int(self.settings["scout"]["preceding_bars"])
        rel_vol_min = float(self.settings["scout"]["rel_vol_min"])
        target_r = float(self.settings["exits"]["target_r"])
        max_bars = int(self.settings["exits"]["time_bars"])
        total_cost_bp = round_trip_fee_bp + spread_bp + slippage_bp

        trades: List[Dict[str, Any]] = []
        canceled_expired = 0
        i = n
        while i < len(bars) - entry_delay - 1:
            sig = bars[i]
            prior = bars[i - n : i]
            h20 = max(b["h"] for b in prior)
            v_med = statistics.median(b["v"] for b in prior)
            rel_vol = (sig["v"] / v_med) if v_med > 0 else 0.0

            if sig["c"] > h20 and rel_vol >= rel_vol_min:
                entry_idx = i + entry_delay
                entry_bar = bars[entry_idx]
                entry_px = entry_bar["o"]
                stop_px = sig["l"]
                r_unit = entry_px - stop_px
                # Invalidate if next-bar open fell below breakout level or stop
                if r_unit <= 0 or entry_px <= 0:
                    canceled_expired += 1
                    i += 1
                    continue
                target_px = entry_px + target_r * r_unit
                exit_px = bars[min(entry_idx + max_bars, len(bars) - 1)]["c"]
                exit_reason = "TIME_12"
                exit_idx = min(entry_idx + max_bars, len(bars) - 1)
                for j in range(entry_idx, min(entry_idx + max_bars + 1, len(bars))):
                    b = bars[j]
                    if b["l"] <= stop_px:
                        exit_px, exit_reason, exit_idx = stop_px, "STOP", j
                        break
                    if b["h"] >= target_px:
                        exit_px, exit_reason, exit_idx = target_px, "TARGET_2R", j
                        break
                gross_bp = ((exit_px - entry_px) / entry_px) * 10000.0
                net_bp = gross_bp - total_cost_bp
                day_str = datetime.fromtimestamp(entry_bar["t"] / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d")
                trades.append({
                    "day": day_str, "entry_ts": entry_bar["t"], "exit_ts": bars[exit_idx]["t"],
                    "entry_px": entry_px, "exit_px": exit_px,
                    "gross_bp": round(gross_bp, 2), "cost_bp": round(total_cost_bp, 2),
                    "net_bp": round(net_bp, 2), "exit_reason": exit_reason,
                })
                i = exit_idx + 1
            else:
                i += 1
        return {"trades": trades, "canceled_expired": canceled_expired}

    @staticmethod
    def _max_drawdown_bp(trades: List[Dict[str, Any]]) -> float:
        eq = peak = worst = 0.0
        for t in trades:
            eq += t["net_bp"]
            peak = max(peak, eq)
            worst = max(worst, peak - eq)
        return round(worst, 2)

    def run_backtest(self, bars_by_symbol: Dict[str, List[Dict[str, Any]]], asset_class: str = "perps") -> Dict[str, Any]:
        rhash = self.rule_hash()
        held_out_base: List[Dict[str, Any]] = []
        held_out_stress: List[Dict[str, Any]] = []
        build_count = val_count = unknown_count = canceled_expired_total = 0

        for sym, bars in bars_by_symbol.items():
            ordered = sorted(bars, key=lambda x: x["t"])
            if len(ordered) < 60:
                unknown_count += 1
                continue
            i60, i80 = int(len(ordered) * 0.60), int(len(ordered) * 0.80)
            build_count += len(self._simulate_slice(ordered[:i60])["trades"])
            val_count += len(self._simulate_slice(ordered[i60:i80])["trades"])
            base_res = self._simulate_slice(ordered[i80:], entry_delay=1, slippage_bp=3.0)
            stress_res = self._simulate_slice(ordered[i80:], entry_delay=2, slippage_bp=6.0)
            canceled_expired_total += base_res["canceled_expired"]
            for t in base_res["trades"]:
                t["symbol"] = sym
            held_out_base.extend(base_res["trades"])
            held_out_stress.extend(stress_res["trades"])

        held_out_base.sort(key=lambda x: x["entry_ts"])
        ho_count = len(held_out_base)
        base_net_bp = round(sum(t["net_bp"] for t in held_out_base), 2)
        stress_net_bp = round(sum(t["net_bp"] for t in held_out_stress), 2)
        drop_best_net_bp = round(base_net_bp - max(held_out_base, key=lambda x: x["net_bp"])["net_bp"], 2) if held_out_base else 0.0

        daily_breakdown: Dict[str, Dict[str, Any]] = {}
        for t in held_out_base:
            d = daily_breakdown.setdefault(t["day"], {"trades": 0, "net_bp": 0.0})
            d["trades"] += 1
            d["net_bp"] = round(d["net_bp"] + t["net_bp"], 2)

        meets_floor = ho_count >= 50
        verdict = "PASS" if (meets_floor and base_net_bp > 0 and stress_net_bp > 0 and drop_best_net_bp > 0) else "HOLD_PAPER_ONLY"
        report = {
            "asset_class": asset_class,
            "rule_hash": rhash,
            "split": "60% build / 20% validate / 20% held-out (chronological)",
            "build_trades": build_count,
            "validate_trades": val_count,
            "held_out_trades": ho_count,
            "canceled_expired_signals": canceled_expired_total,
            "meets_50_trade_floor": meets_floor,
            "base_net_bp": base_net_bp,
            "stress_2x_slip_1bar_lat_net_bp": stress_net_bp,
            "drop_best_trade_net_bp": drop_best_net_bp,
            "worst_drawdown_bp": self._max_drawdown_bp(held_out_base),
            "daily_breakdown": daily_breakdown,
            "unknown_count": unknown_count,
            "verdict": verdict,
        }
        self.db.log_event("lab", "BACKTEST", f"Lab [{asset_class}] {rhash}: {ho_count} HO trades, base={base_net_bp}bp, verdict={verdict}")
        self.db.heartbeat("lab", "OK", f"hash={rhash} ho={ho_count} verdict={verdict}")
        return report
