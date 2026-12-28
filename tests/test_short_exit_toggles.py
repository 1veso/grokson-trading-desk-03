"""Regression tests for optional perp exit toggles:
1. use_extended_5m_time_stop (48 bars / 4h on 5m perps vs 24 bars / 2h)
2. use_fee_covered_breakeven (max(+0.20R, 15bp) BE stop floor on perps)
"""
from __future__ import annotations

import copy
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

import controls
import feeds
from agents.monitor import MonitorAgent
from db import DeskDB, apply_strategy_overrides, load_settings
from governor import RiskGovernor, group_for_symbol


class TestShortExitToggles(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "short_exit_toggles.db"
        self.kill_file = Path(self.tmp.name) / "KILL"
        self.db = DeskDB(self.db_path)
        self.db.init_schema()
        self.db.set_meta("paper_equity", "10000.000000")
        self.base_settings = load_settings(DESK_ROOT / "settings.yaml")
        self.base_settings["perp_exit"] = dict(self.base_settings["perp_exit"])
        self.base_settings["perp_exit"]["scale_out_enabled"] = False  # breakeven rules tested in isolation
        self._jup_patch = mock.patch.object(feeds, "jupiter_sell_price", return_value=None)
        self._jup_patch.start()

    def tearDown(self) -> None:
        self._jup_patch.stop()
        self.tmp.cleanup()

    def _make_settings(
        self,
        *,
        perp_timeframe: str = "5m",
        use_extended_5m_time_stop: bool = True,
        use_fee_covered_breakeven: bool = True,
        stop_slippage_bp: float = 4.0,
    ) -> dict:
        s = copy.deepcopy(self.base_settings)
        s["scout"]["perp_timeframe"] = perp_timeframe
        s["perp_exit"]["use_extended_5m_time_stop"] = use_extended_5m_time_stop
        s["perp_exit"]["extended_5m_time_bars"] = 48
        s["perp_exit"]["use_fee_covered_breakeven"] = use_fee_covered_breakeven
        s["perp_exit"]["fee_covered_breakeven_r"] = 0.20
        s["perp_exit"]["fee_covered_breakeven_min_bp"] = 15.0
        s["perp_exit"]["perp_stop_slippage_bp"] = stop_slippage_bp
        return s

    def _open_perp(
        self,
        settings: dict,
        pid: str,
        *,
        side: str = "SHORT",
        symbol: str = "SOL-PERP",
        entry: float = 100.0,
        r_unit: float = 1.0,
        qty: float = 10.0,
        bars_held: int = 0,
        max_bars: int = 24,
        lane: str = "perp",
    ):
        sgn = -1.0 if side == "SHORT" else 1.0
        stop = entry - sgn * r_unit
        target = entry + sgn * 2.0 * r_unit
        notional = entry * qty
        fee_rate = float(settings.get("hl_taker_fee_bp", 4.5)) / 10000.0
        entry_fee = round(notional * fee_rate, 4)
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO positions (
                    id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                    entry_price, stop_price, target_price, r_unit, qty, notional_usd,
                    risk_usd, risk_pct, bars_held, max_bars, rule_hash, status, fees_usd, slippage_usd
                ) VALUES (?, ?, ?, ?, 'hyperliquid', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.01, ?, ?, 'test', 'OPEN', ?, 0.0)""",
                (
                    pid,
                    f"t-{pid}",
                    time.time(),
                    lane,
                    symbol,
                    group_for_symbol(symbol, lane),
                    side,
                    entry,
                    stop,
                    target,
                    r_unit,
                    qty,
                    notional,
                    r_unit * qty,
                    bars_held,
                    max_bars,
                    entry_fee,
                ),
            )
        gov = RiskGovernor(self.db, settings, kill_file=self.kill_file)
        mon = MonitorAgent(self.db, gov, settings)
        return mon, mon.active_positions[pid]

    @staticmethod
    def _bar(side: str, entry: float, r_unit: float, fav_r: float, adv_r: float = 0.0, close_r: float | None = None) -> dict:
        sgn = -1.0 if side == "SHORT" else 1.0
        f = entry + sgn * fav_r * r_unit
        a = entry + sgn * adv_r * r_unit
        c = entry + sgn * (fav_r if close_r is None else close_r) * r_unit
        return {"h": max(a, f, c), "l": min(a, f, c), "c": c}

    # --- Toggle 1: use_extended_5m_time_stop ---

    def test_extended_5m_time_stop_on_holds_past_24_exits_at_48(self) -> None:
        s = self._make_settings(perp_timeframe="5m", use_extended_5m_time_stop=True)
        mon, _ = self._open_perp(s, "ext-on-short", side="SHORT", symbol="SOL-PERP", bars_held=23, max_bars=24)

        # Bar 24: flat/slightly green (< 0.35R) -> must stay OPEN when extended 5m time stop is ON
        evts24 = mon.check_bar("SOL-PERP", self._bar("SHORT", 100.0, 1.0, fav_r=0.20, adv_r=-0.10, close_r=0.10))
        self.assertEqual(evts24, [])
        self.assertIn("ext-on-short", mon.active_positions)
        self.assertEqual(int(mon.active_positions["ext-on-short"]["bars_held"]), 24)

        # Advance to bar 47 -> still OPEN
        mon.active_positions["ext-on-short"]["bars_held"] = 46
        evts47 = mon.check_bar("SOL-PERP", self._bar("SHORT", 100.0, 1.0, fav_r=0.20, adv_r=-0.10, close_r=0.10))
        self.assertEqual(evts47, [])
        self.assertEqual(int(mon.active_positions["ext-on-short"]["bars_held"]), 47)

        # Bar 48 -> closes via TIME_12
        evts48 = mon.check_bar("SOL-PERP", self._bar("SHORT", 100.0, 1.0, fav_r=0.20, adv_r=-0.10, close_r=0.10))
        self.assertEqual(len(evts48), 1)
        self.assertEqual(evts48[0]["exit_reason"], "TIME_12")
        self.assertNotIn("ext-on-short", mon.active_positions)

    def test_extended_5m_time_stop_off_exits_at_24(self) -> None:
        s = self._make_settings(perp_timeframe="5m", use_extended_5m_time_stop=False)
        mon, _ = self._open_perp(s, "ext-off-short", side="SHORT", symbol="XRP-PERP", bars_held=23, max_bars=24)

        evts24 = mon.check_bar("XRP-PERP", self._bar("SHORT", 100.0, 1.0, fav_r=0.20, adv_r=-0.10, close_r=0.10))
        self.assertEqual(len(evts24), 1)
        self.assertEqual(evts24[0]["exit_reason"], "TIME_12")

    def test_extended_5m_time_stop_15m_perp_still_exits_at_24(self) -> None:
        s = self._make_settings(perp_timeframe="15m", use_extended_5m_time_stop=True)
        mon, _ = self._open_perp(s, "ext-15m-short", side="SHORT", symbol="WLD-PERP", bars_held=23, max_bars=24)

        evts24 = mon.check_bar("WLD-PERP", self._bar("SHORT", 100.0, 1.0, fav_r=0.20, adv_r=-0.10, close_r=0.10))
        self.assertEqual(len(evts24), 1)
        self.assertEqual(evts24[0]["exit_reason"], "TIME_12")

    # --- Toggle 2: use_fee_covered_breakeven ---

    def test_fee_covered_breakeven_short_1pct_stop_uses_020r_and_closes_green(self) -> None:
        # 1% stop (R=1.0 on entry=100): 0.20*R = 0.20 (20bp) > 15bp floor (0.15)
        s = self._make_settings(use_fee_covered_breakeven=True, stop_slippage_bp=4.0)
        mon, pos = self._open_perp(s, "fcbe-s-1pct", side="SHORT", symbol="ETH-PERP", entry=100.0, r_unit=1.0, qty=10.0)

        # Reach +1.25R -> stop ratchets to 100.0 - 0.20 = 99.80
        evts = mon.check_bar("ETH-PERP", self._bar("SHORT", 100.0, 1.0, fav_r=1.25, adv_r=0.0))
        self.assertEqual(evts, [])
        self.assertAlmostEqual(float(pos["stop_price"]), 99.80, places=6)

        # Reversal hits BE stop -> BREAKEVEN_STOP closes net-positive after 9bp fees + 4bp slippage
        evts_hit = mon.check_bar("ETH-PERP", {"h": 99.95, "l": 99.50, "c": 99.90})
        self.assertEqual(len(evts_hit), 1)
        self.assertEqual(evts_hit[0]["exit_reason"], "BREAKEVEN_STOP")
        self.assertGreater(float(evts_hit[0]["net_pnl_usd"]), 0.0)

    def test_fee_covered_breakeven_short_05pct_stop_uses_15bp_floor_and_closes_green(self) -> None:
        # 0.5% stop (R=0.5 on entry=100): 0.20*R = 0.10 (10bp) < 15bp floor (0.15) -> 15bp kicks in
        s = self._make_settings(use_fee_covered_breakeven=True, stop_slippage_bp=4.0)
        mon, pos = self._open_perp(s, "fcbe-s-05pct", side="SHORT", symbol="BTC-PERP", entry=100.0, r_unit=0.5, qty=10.0)

        # Reach +1.25R -> stop ratchets to 100.0 - 0.15 = 99.85
        evts = mon.check_bar("BTC-PERP", self._bar("SHORT", 100.0, 0.5, fav_r=1.25, adv_r=0.0))
        self.assertEqual(evts, [])
        self.assertAlmostEqual(float(pos["stop_price"]), 99.85, places=6)

        # Reversal hits BE stop -> BREAKEVEN_STOP still closes net-positive (15bp > 9bp + 4bp)
        evts_hit = mon.check_bar("BTC-PERP", {"h": 99.95, "l": 99.60, "c": 99.90})
        self.assertEqual(len(evts_hit), 1)
        self.assertEqual(evts_hit[0]["exit_reason"], "BREAKEVEN_STOP")
        self.assertGreater(float(evts_hit[0]["net_pnl_usd"]), 0.0)

    def test_fee_covered_breakeven_off_keeps_010r(self) -> None:
        s = self._make_settings(use_fee_covered_breakeven=False, stop_slippage_bp=4.0)
        mon, pos = self._open_perp(s, "fcbe-s-off", side="SHORT", symbol="ADA-PERP", entry=100.0, r_unit=1.0, qty=10.0)

        evts = mon.check_bar("ADA-PERP", self._bar("SHORT", 100.0, 1.0, fav_r=1.25, adv_r=0.0))
        self.assertEqual(evts, [])
        self.assertAlmostEqual(float(pos["stop_price"]), 99.90, places=6)

        # With 0.10R = 10bp < 13bp friction, BE stop closes slightly red
        evts_hit = mon.check_bar("ADA-PERP", {"h": 99.95, "l": 99.50, "c": 99.92})
        self.assertEqual(len(evts_hit), 1)
        self.assertEqual(evts_hit[0]["exit_reason"], "BREAKEVEN_STOP")
        self.assertLess(float(evts_hit[0]["net_pnl_usd"]), 0.0)

    def test_fee_covered_breakeven_long_both_cases_and_never_loosens(self) -> None:
        # Case 1: 1% stop -> 0.20R (100.20)
        s = self._make_settings(use_fee_covered_breakeven=True, stop_slippage_bp=4.0)
        mon1, pos1 = self._open_perp(s, "fcbe-l-1pct", side="LONG", symbol="HYPE-PERP", entry=100.0, r_unit=1.0, qty=10.0)
        self.assertEqual(mon1.check_bar("HYPE-PERP", self._bar("LONG", 100.0, 1.0, fav_r=1.25, adv_r=0.0)), [])
        self.assertAlmostEqual(float(pos1["stop_price"]), 100.20, places=6)

        # Ensure stop never loosens if already higher
        pos1["stop_price"] = 100.50
        self.assertEqual(mon1.check_bar("HYPE-PERP", self._bar("LONG", 100.0, 1.0, fav_r=1.30, adv_r=0.60)), [])
        self.assertAlmostEqual(float(pos1["stop_price"]), 100.50, places=6)

        # Case 2: 0.5% stop -> 15bp floor (100.15) and closes green
        mon2, pos2 = self._open_perp(s, "fcbe-l-05pct", side="LONG", symbol="LIT-PERP", entry=100.0, r_unit=0.5, qty=10.0)
        self.assertEqual(mon2.check_bar("LIT-PERP", self._bar("LONG", 100.0, 0.5, fav_r=1.25, adv_r=0.0)), [])
        self.assertAlmostEqual(float(pos2["stop_price"]), 100.15, places=6)
        evts_hit = mon2.check_bar("LIT-PERP", {"h": 100.40, "l": 100.05, "c": 100.10})
        self.assertEqual(len(evts_hit), 1)
        self.assertEqual(evts_hit[0]["exit_reason"], "BREAKEVEN_STOP")
        self.assertGreater(float(evts_hit[0]["net_pnl_usd"]), 0.0)

        # Case 3: OFF -> 0.10R (100.10)
        s_off = self._make_settings(use_fee_covered_breakeven=False, stop_slippage_bp=4.0)
        mon3, pos3 = self._open_perp(s_off, "fcbe-l-off", side="LONG", symbol="NEAR-PERP", entry=100.0, r_unit=1.0, qty=10.0)
        self.assertEqual(mon3.check_bar("NEAR-PERP", self._bar("LONG", 100.0, 1.0, fav_r=1.25, adv_r=0.0)), [])
        self.assertAlmostEqual(float(pos3["stop_price"]), 100.10, places=6)

    # --- Live Controls & Presets ---

    def test_live_toggle_via_handle_control_strategy_and_presets(self) -> None:
        # Defaults in settings.yaml: both ON, mode PAPER
        self.assertEqual(str(self.base_settings["mode"]).upper(), "PAPER")
        self.assertTrue(bool(self.base_settings["perp_exit"]["use_extended_5m_time_stop"]))
        self.assertEqual(int(self.base_settings["perp_exit"]["extended_5m_time_bars"]), 48)
        self.assertTrue(bool(self.base_settings["perp_exit"]["use_fee_covered_breakeven"]))
        self.assertAlmostEqual(float(self.base_settings["perp_exit"]["fee_covered_breakeven_r"]), 0.20, places=6)
        self.assertAlmostEqual(float(self.base_settings["perp_exit"]["fee_covered_breakeven_min_bp"]), 15.0, places=6)

        # Toggle both OFF live
        code, res = controls.handle_control_strategy(
            self.db,
            {"toggles": {"use_extended_5m_time_stop": False, "use_fee_covered_breakeven": False}},
        )
        self.assertEqual(code, 200)
        self.assertFalse(res["strategy_config"]["use_extended_5m_time_stop"])
        self.assertFalse(res["strategy_config"]["use_fee_covered_breakeven"])

        live_s = copy.deepcopy(self.base_settings)
        apply_strategy_overrides(live_s, self.db, base_settings=self.base_settings)
        self.assertFalse(live_s["perp_exit"]["use_extended_5m_time_stop"])
        self.assertFalse(live_s["perp_exit"]["use_fee_covered_breakeven"])

        # Toggle both back ON live
        code2, res2 = controls.handle_control_strategy(
            self.db,
            {"toggles": {"use_extended_5m_time_stop": True, "use_fee_covered_breakeven": True}},
        )
        self.assertEqual(code2, 200)
        self.assertTrue(res2["strategy_config"]["use_extended_5m_time_stop"])
        self.assertTrue(res2["strategy_config"]["use_fee_covered_breakeven"])

        # Presets check
        self.assertTrue(controls.STRATEGY_PRESETS["g1_hybrid"]["settings"]["use_extended_5m_time_stop"])
        self.assertTrue(controls.STRATEGY_PRESETS["g1_hybrid"]["settings"]["use_fee_covered_breakeven"])
        self.assertTrue(controls.STRATEGY_PRESETS["g1_long_only"]["settings"]["use_extended_5m_time_stop"])
        self.assertTrue(controls.STRATEGY_PRESETS["g1_long_only"]["settings"]["use_fee_covered_breakeven"])
        self.assertFalse(controls.STRATEGY_PRESETS["baseline_10spec"]["settings"]["use_extended_5m_time_stop"])
        self.assertFalse(controls.STRATEGY_PRESETS["baseline_10spec"]["settings"]["use_fee_covered_breakeven"])


if __name__ == "__main__":
    unittest.main()
