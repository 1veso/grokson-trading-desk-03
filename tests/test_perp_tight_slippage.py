"""Tests for the optional Tight Perp Spread & Slippage toggle (use_perp_tight_slippage)."""
from __future__ import annotations

import copy
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import controls
from agents.cost import CostGateAgent
from agents.scout import ScoutAgent
from db import DeskDB, load_settings


def _make_bars(n: int = 25, base: float = 100.0, breakout: float = 105.0):
    now = int(time.time())
    bars = []
    for i in range(n):
        t = (now - (n - i) * 300) * 1000
        if i == n - 1:
            bars.append({"t": t, "o": base + 0.2, "h": breakout + 0.1, "l": base + 0.1, "c": breakout, "v": 3000.0})
        else:
            bars.append({"t": t, "o": base, "h": base + 1.0, "l": base - 1.0, "c": base + 0.1, "v": 1000.0})
    return bars


def _make_book(mid: float, spread_bp: float, depth_per_level_usd: float = 5000.0, step_bp: float = 2.0):
    half_spread = mid * (spread_bp / 20000.0)
    best_ask = mid + half_spread
    best_bid = mid - half_spread
    asks = []
    bids = []
    for i in range(10):
        a_px = best_ask * (1.0 + i * (step_bp / 10000.0))
        b_px = best_bid * (1.0 - i * (step_bp / 10000.0))
        asks.append((a_px, depth_per_level_usd / a_px))
        bids.append((b_px, depth_per_level_usd / b_px))
    return {
        "mid": mid,
        "best_ask": best_ask,
        "best_bid": best_bid,
        "spread_bp": spread_bp,
        "asks": asks,
        "bids": bids,
        "fetched_at": time.time(),
    }


class TestPerpTightSlippage(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "desk.db")
        self.base = load_settings()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _cfg(self, tight: bool):
        s = copy.deepcopy(self.base)
        s["optional_entry_filters"]["use_perp_tight_slippage"] = tight
        # Disable unrelated optional filters so scout tests isolate spread cleanly
        for k in (
            "perp_htf_trend_filter",
            "use_btc_htf_trend_gate",
            "use_perp_adx_chop_filter",
            "use_perp_anti_wick_filter",
            "use_perp_fresh_signal_only",
        ):
            s["optional_entry_filters"][k] = False
        return s

    def test_scout_rejects_wide_spread_when_on_and_allows_when_off(self) -> None:
        bars = _make_bars()
        # 8.5 bp spread: exceeds tight cap (6.0 bp) but inside baseline cap (12.0 bp)
        on = ScoutAgent(self.db, self._cfg(True)).evaluate_bars(
            "XMR", bars, lane="perp", vol_24h_usd=20_000_000, spread_bp=8.5, quote_age_s=1.0
        )
        self.assertFalse(on["passed"])
        self.assertIn("tight_spread", on["first_fail"])

        off = ScoutAgent(self.db, self._cfg(False)).evaluate_bars(
            "XMR", bars, lane="perp", vol_24h_usd=20_000_000, spread_bp=8.5, quote_age_s=1.0
        )
        self.assertTrue(off["passed"], off.get("first_fail"))

    def test_scout_allows_liquid_low_spread_when_on(self) -> None:
        bars = _make_bars()
        ok = ScoutAgent(self.db, self._cfg(True)).evaluate_bars(
            "ETH", bars, lane="perp", vol_24h_usd=500_000_000, spread_bp=2.5, quote_age_s=1.0
        )
        self.assertTrue(ok["passed"], ok.get("first_fail"))

    def test_cost_gate_tight_spread_and_book_loss_toggle(self) -> None:
        # Thin alt book: 4.0 bp spread, but $2,500 per level with 3.5 bp steps ->
        # at $10,000 notional, round-trip book loss is ~14.5 bp (> 8.0 bp tight cap),
        # while total_cycle_bp (~23.5 bp) is still <= 25.0 bp baseline Cost Gate!
        thin_book = _make_book(mid=100.0, spread_bp=4.0, depth_per_level_usd=2500.0, step_bp=3.5)

        res_on = CostGateAgent(self.db, self._cfg(True)).evaluate_perp("ZEC", thin_book, 10000.0, reward_bp=300.0)
        self.assertFalse(res_on["passed"])
        self.assertIn("tight_book_loss", res_on["reason"])

        res_off = CostGateAgent(self.db, self._cfg(False)).evaluate_perp("ZEC", thin_book, 10000.0, reward_bp=300.0)
        self.assertTrue(res_off["passed"], res_off["reason"])

        # Top-of-book spread 7.5 bp (deep book, minimal impact): rejected when ON, passes when OFF
        wide_spread_book = _make_book(mid=100.0, spread_bp=7.5, depth_per_level_usd=50000.0, step_bp=0.5)
        ws_on = CostGateAgent(self.db, self._cfg(True)).evaluate_perp("ONDO", wide_spread_book, 10000.0, reward_bp=300.0)
        self.assertFalse(ws_on["passed"])
        self.assertIn("tight_spread", ws_on["reason"])

        ws_off = CostGateAgent(self.db, self._cfg(False)).evaluate_perp("ONDO", wide_spread_book, 10000.0, reward_bp=300.0)
        self.assertTrue(ws_off["passed"], ws_off["reason"])

    def test_cost_gate_allows_liquid_perp_when_on_and_preserves_baseline_when_off(self) -> None:
        liquid_book = _make_book(mid=100.0, spread_bp=2.0, depth_per_level_usd=50000.0, step_bp=0.5)
        ok = CostGateAgent(self.db, self._cfg(True)).evaluate_perp("ETH", liquid_book, 10000.0, reward_bp=300.0)
        self.assertTrue(ok["passed"], ok["reason"])

        # Baseline Cost Gate (>25 bp full cycle) MUST still reject even when toggle is OFF
        horrible_book = _make_book(mid=100.0, spread_bp=20.0, depth_per_level_usd=50000.0, step_bp=1.0)
        bad = CostGateAgent(self.db, self._cfg(False)).evaluate_perp("ILLIQ", horrible_book, 10000.0, reward_bp=300.0)
        self.assertFalse(bad["passed"])
        self.assertIn("cycle_cost", bad["reason"])

    def test_find_largest_passing_size_steps_down_under_tight_cap(self) -> None:
        # At $10,000, book loss > 8bp; at $2,500 (0.25x), fits within top level (spread=3bp <= 8bp)
        thin_book = _make_book(mid=100.0, spread_bp=3.0, depth_per_level_usd=2600.0, step_bp=4.0)
        res = CostGateAgent(self.db, self._cfg(True)).find_largest_passing_perp_size(
            "WLD", thin_book, 10000.0, reward_bp=300.0
        )
        self.assertTrue(res["passed"], res["reason"])
        self.assertTrue(res["resized"])
        self.assertLess(res["size_usd"], 10000.0)

    def test_handle_control_strategy_toggles_live(self) -> None:
        code, res = controls.handle_control_strategy(self.db, {"toggles": {"use_perp_tight_slippage": False}})
        self.assertEqual(code, 200)
        self.assertFalse(res["strategy_config"]["use_perp_tight_slippage"])
        self.assertEqual(res["active_preset"], "custom")

        code2, res2 = controls.handle_control_strategy(self.db, {"toggles": {"use_perp_tight_slippage": True}})
        self.assertEqual(code2, 200)
        self.assertTrue(res2["strategy_config"]["use_perp_tight_slippage"])
        self.assertEqual(res2["active_preset"], "g1_long_only")


if __name__ == "__main__":
    unittest.main()
