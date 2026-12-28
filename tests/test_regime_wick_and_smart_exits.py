"""Tests for ADX(14) chop detector, anti-wick breakout filter, and 0R-to-+1R smart perp exits."""
from __future__ import annotations

import copy
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

import feeds
from db import DeskDB, load_settings, OPTIONAL_ENTRY_FILTERS
from governor import RiskGovernor
from agents.scout import ScoutAgent, compute_adx
from agents.monitor import MonitorAgent

BASE = load_settings(HERE / "settings.yaml")
BASE["scout"]["perp_allow_shorts"] = True  # short-side filter tests need shorts enabled explicitly
BASE["perp_exit"]["scale_out_enabled"] = False  # exit rules tested in isolation; scale-out has its own tests
ENTRY, RISK = 100.0, 2.0


def scout_cfg(**on):
    s = copy.deepcopy(BASE)
    for k in OPTIONAL_ENTRY_FILTERS:
        s["optional_entry_filters"][k] = False
    for k, v in on.items():
        s["optional_entry_filters"][k] = v
    return s


def make_choppy_bars(count: int = 40, breakout_signal=None):
    """Alternating up/down tight range bars -> very low ADX (< 18), ending with a clean breakout bar."""
    now = int(time.time() * 1000)
    bars = []
    for i in range(count):
        T = now - (count + 1 - i) * 300_000
        if i % 2 == 0:
            o, h, l, c = 100.0, 100.6, 99.4, 100.2
        else:
            o, h, l, c = 100.2, 100.6, 99.4, 99.8
        bars.append({"t": T - 300_000, "T": T, "o": o, "h": h, "l": l, "c": c, "v": 100.0})
    T_sig = now - 10_000
    o, h, l, c = breakout_signal or (100.1, 101.5, 100.0, 101.4)
    bars.append({"t": T_sig - 300_000, "T": T_sig, "o": o, "h": h, "l": l, "c": c, "v": 300.0})
    return bars


def make_trending_bars(count: int = 40, direction: str = "UP", breakout_signal=None):
    """Steadily trending bars -> high ADX (>= 18), followed by a brief 12-bar consolidation and clean breakout."""
    now = int(time.time() * 1000)
    bars = []
    px = 100.0
    step = 0.8 if direction == "UP" else -0.8
    for i in range(count):
        T = now - (count + 1 - i) * 300_000
        o = px
        c = px + step
        h = max(o, c) + 0.15
        l = min(o, c) - 0.15
        bars.append({"t": T - 300_000, "T": T, "o": o, "h": h, "l": l, "c": c, "v": 100.0})
        px = c
    T_sig = now - 10_000
    if breakout_signal is None:
        if direction == "UP":
            o, h, l, c = px, px + 1.8, px - 0.1, px + 1.7
        else:
            o, h, l, c = px, px + 0.1, px - 1.8, px - 1.7
    else:
        o, h, l, c = breakout_signal
    bars.append({"t": T_sig - 300_000, "T": T_sig, "o": o, "h": h, "l": l, "c": c, "v": 300.0})
    return bars


def make_short_bars(signal):
    """21 bars (< 29, so ADX returns None) for isolated anti-wick testing."""
    now = int(time.time() * 1000)
    bars = []
    for i in range(20):
        T = now - (21 - i) * 300_000
        bars.append({"t": T - 300_000, "T": T, "o": 100.0, "h": 100.5, "l": 99.5, "c": 100.0, "v": 100.0})
    T_sig = now - 10_000
    o, h, l, c = signal
    bars.append({"t": T_sig - 300_000, "T": T_sig, "o": o, "h": h, "l": l, "c": c, "v": 300.0})
    return bars


class TestAdxAndAntiWick(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.tmp.cleanup()

    def test_compute_adx_helpers(self):
        self.assertIsNone(compute_adx(make_short_bars((100.0, 101.0, 99.9, 100.9)), period=14))
        flat = [{"h": 100.0, "l": 100.0, "c": 100.0} for _ in range(35)]
        self.assertIsNone(compute_adx(flat, period=14))
        chop_adx = compute_adx(make_choppy_bars(40), period=14)
        self.assertIsNotNone(chop_adx)
        self.assertLess(chop_adx, 18.0)
        trend_adx = compute_adx(make_trending_bars(40, "UP"), period=14)
        self.assertIsNotNone(trend_adx)
        self.assertGreaterEqual(trend_adx, 18.0)

    def test_adx_chop_filter_on_and_off(self):
        bars = make_choppy_bars(40)
        # Toggle ON -> blocked with chop_low_adx
        res_on = ScoutAgent(self.db, scout_cfg(use_perp_adx_chop_filter=True)).evaluate_bars(
            "ETH", bars, lane="perp", spread_bp=1.0, vol_24h_usd=50_000_000.0
        )
        self.assertFalse(res_on["passed"])
        self.assertTrue(str(res_on["first_fail"]).startswith("chop_low_adx"), res_on["first_fail"])
        self.assertIsNotNone(res_on["adx"])
        self.assertLess(res_on["adx"], 18.0)

        # Toggle OFF -> passes
        res_off = ScoutAgent(self.db, scout_cfg(use_perp_adx_chop_filter=False)).evaluate_bars(
            "ETH", bars, lane="perp", spread_bp=1.0, vol_24h_usd=50_000_000.0
        )
        self.assertTrue(res_off["passed"], res_off["first_fail"])

    def test_adx_trending_bars_pass(self):
        for direction in ("UP", "DOWN"):
            with self.subTest(direction=direction):
                bars = make_trending_bars(40, direction)
                res = ScoutAgent(self.db, scout_cfg(use_perp_adx_chop_filter=True, use_perp_anti_wick_filter=True)).evaluate_bars(
                    "SOL", bars, lane="perp", spread_bp=1.0, vol_24h_usd=50_000_000.0
                )
                self.assertTrue(res["passed"], f"{direction} failed: {res['first_fail']}")
                self.assertIsNotNone(res["adx"])
                self.assertGreaterEqual(res["adx"], 18.0)

    def test_anti_wick_long_and_short(self):
        # LONG with 60% upper rejection wick: range = 102.0 - 100.0 = 2.0, close = 100.8 -> (102.0 - 100.8)/2.0 = 0.60
        long_wick = make_short_bars((100.2, 102.0, 100.0, 100.8))
        r_on = ScoutAgent(self.db, scout_cfg(use_perp_anti_wick_filter=True)).evaluate_bars(
            "BTC", long_wick, lane="perp", spread_bp=1.0, vol_24h_usd=50_000_000.0
        )
        self.assertFalse(r_on["passed"])
        self.assertTrue(str(r_on["first_fail"]).startswith("rejection_wick"), r_on["first_fail"])
        self.assertAlmostEqual(r_on["rejection_wick_ratio"], 0.60, places=2)

        r_off = ScoutAgent(self.db, scout_cfg(use_perp_anti_wick_filter=False)).evaluate_bars(
            "BTC", long_wick, lane="perp", spread_bp=1.0, vol_24h_usd=50_000_000.0
        )
        self.assertTrue(r_off["passed"], r_off["first_fail"])

        # SHORT with 60% lower rejection wick: range = 100.0 - 98.0 = 2.0, close = 99.2 (< breakdown_low 99.5) -> (99.2 - 98.0)/2.0 = 0.60
        short_wick = make_short_bars((99.8, 100.0, 98.0, 99.2))
        rs_on = ScoutAgent(self.db, scout_cfg(use_perp_anti_wick_filter=True)).evaluate_bars(
            "BTC", short_wick, lane="perp", spread_bp=1.0, vol_24h_usd=50_000_000.0
        )
        self.assertFalse(rs_on["passed"])
        self.assertEqual(rs_on["side"], "SHORT")
        self.assertTrue(str(rs_on["first_fail"]).startswith("rejection_wick"), rs_on["first_fail"])
        self.assertAlmostEqual(rs_on["rejection_wick_ratio"], 0.60, places=2)

        rs_off = ScoutAgent(self.db, scout_cfg(use_perp_anti_wick_filter=False)).evaluate_bars(
            "BTC", short_wick, lane="perp", spread_bp=1.0, vol_24h_usd=50_000_000.0
        )
        self.assertTrue(rs_off["passed"], rs_off["first_fail"])

        # Clean full-body LONG breakout (10% wick): range = 2.0, high = 102.0, close = 101.8 -> 0.10
        clean_long = make_short_bars((100.1, 102.0, 100.0, 101.8))
        rc = ScoutAgent(self.db, scout_cfg(use_perp_anti_wick_filter=True)).evaluate_bars(
            "BTC", clean_long, lane="perp", spread_bp=1.0, vol_24h_usd=50_000_000.0
        )
        self.assertTrue(rc["passed"], rc["first_fail"])
        self.assertAlmostEqual(rc["rejection_wick_ratio"], 0.10, places=2)


class TestSmartPerpExits(unittest.TestCase):
    def setUp(self):
        self.p = mock.patch.object(feeds, "jupiter_sell_price", return_value=None)
        self.p.start()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "ex.db")
        self.db.set_meta("paper_equity", "10000.000000")

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    def make_settings(self, **perp_overrides):
        s = copy.deepcopy(BASE)
        s["perp_exit"]["perp_stop_slippage_bp"] = 0.0
        s["perp_exit"].update(perp_overrides)
        return s

    def open_pos(self, side: str, settings_dict, bars_held: int = 0, pid: str = "p1", stop_r: float = -1.0, trailing_active: int = 0, peak_r: float = 0.0):
        sgn = -1.0 if side == "SHORT" else 1.0
        init_stop = ENTRY - sgn * RISK
        cur_stop = ENTRY + sgn * stop_r * RISK
        target = ENTRY + sgn * 2.0 * RISK
        peak = ENTRY + sgn * peak_r * RISK
        with self.db.connect() as c:
            c.execute(
                """INSERT INTO positions (id,ticket_id,opened_at,lane,venue,symbol,group_name,side,entry_price,stop_price,
                   target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,rule_hash,status,fees_usd,slippage_usd,
                   initial_stop_price,peak_price,trailing_active)
                   VALUES (?,?,?,'perp','hyperliquid','ETH','ETH_CHAIN',?,?,?,?,?,10,1000,20,0.002,?,12,'h','OPEN',0.35,0.0,?,?,?)""",
                (pid, "t-" + pid, time.time() - 600, side, ENTRY, cur_stop, target, RISK, bars_held, init_stop, peak, trailing_active),
            )
        gov = RiskGovernor(self.db, settings_dict)
        mon = MonitorAgent(self.db, gov, settings_dict)
        return mon, mon.active_positions[pid]

    @staticmethod
    def px(side: str, r: float) -> float:
        return ENTRY + (-1.0 if side == "SHORT" else 1.0) * r * RISK

    def bar(self, side: str, fav_r: float, adv_r: float = 0.0, close_r: float | None = None):
        a, f = self.px(side, adv_r), self.px(side, fav_r)
        c = self.px(side, fav_r if close_r is None else close_r)
        return {"h": max(a, f, c), "l": min(a, f, c), "c": c}

    def stop_r(self, side: str, pos) -> float:
        return (-1.0 if side == "SHORT" else 1.0) * (float(pos["stop_price"]) - ENTRY) / RISK

    def test_midway_risk_reduction_long_and_short(self):
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side):
                self.setUp()
                s = self.make_settings(use_midway_risk_reduction=True)
                mon, pos = self.open_pos(side, s)
                evts = mon.check_bar("ETH", self.bar(side, fav_r=0.70, adv_r=0.0, close_r=0.65))
                self.assertEqual(evts, [])
                self.assertAlmostEqual(self.stop_r(side, pos), -0.35, places=6)
                with self.db.connect() as c:
                    row = c.execute("SELECT stop_price FROM positions WHERE id='p1'").fetchone()
                    self.assertAlmostEqual(row[0], float(pos["stop_price"]), places=9)
                    ev = c.execute("SELECT event_type FROM events WHERE event_type='MIDWAY_STOP_TIGHTENED'").fetchone()
                    self.assertIsNotNone(ev)

    def test_midway_never_loosens_tighter_stop_and_respects_toggle(self):
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side, case="never_loosen"):
                self.setUp()
                s = self.make_settings(use_midway_risk_reduction=True)
                mon, pos = self.open_pos(side, s, stop_r=0.10, peak_r=0.80)
                mon.check_bar("ETH", self.bar(side, fav_r=0.80, adv_r=0.20, close_r=0.70))
                self.assertAlmostEqual(self.stop_r(side, pos), 0.10, places=6)
            with self.subTest(side=side, case="toggle_off"):
                self.setUp()
                s = self.make_settings(use_midway_risk_reduction=False)
                mon, pos = self.open_pos(side, s)
                mon.check_bar("ETH", self.bar(side, fav_r=0.70, adv_r=0.0, close_r=0.65))
                self.assertAlmostEqual(self.stop_r(side, pos), -1.0, places=6)

    def test_failed_breakout_exit_and_tax_ledger(self):
        for side in ("LONG", "SHORT"):
            for bh_start in (0, 1):  # becomes bars_held=1 and bars_held=2
                with self.subTest(side=side, bars_held=bh_start + 1):
                    self.setUp()
                    s = self.make_settings(use_failed_breakout_exit=True)
                    mon, _ = self.open_pos(side, s, bars_held=bh_start)
                    evts = mon.check_bar("ETH", self.bar(side, fav_r=0.05, adv_r=-0.50, close_r=-0.40))
                    self.assertEqual(len(evts), 1)
                    self.assertEqual(evts[0]["exit_reason"], "FAILED_BREAKOUT_EXIT")
                    with self.db.connect() as c:
                        tax_row = c.execute("SELECT position_id, event_kind, tax_bucket FROM tax_ledger WHERE position_id='p1'").fetchone()
                        self.assertIsNotNone(tax_row)
                        self.assertEqual(tax_row["tax_bucket"], "DE_20_TERMINGESCHAEFT")

            # Does NOT trigger at bars_held == 3
            with self.subTest(side=side, case="bar_3_no_trigger"):
                self.setUp()
                s = self.make_settings(use_failed_breakout_exit=True)
                mon, _ = self.open_pos(side, s, bars_held=2)
                evts = mon.check_bar("ETH", self.bar(side, fav_r=0.05, adv_r=-0.50, close_r=-0.40))
                self.assertEqual(evts, [])

            # Toggle OFF -> does NOT trigger
            with self.subTest(side=side, case="toggle_off"):
                self.setUp()
                s = self.make_settings(use_failed_breakout_exit=False)
                mon, _ = self.open_pos(side, s, bars_held=0)
                evts = mon.check_bar("ETH", self.bar(side, fav_r=0.05, adv_r=-0.50, close_r=-0.40))
                self.assertEqual(evts, [])

    def test_early_stall_exit_and_guards(self):
        for side in ("LONG", "SHORT"):
            # Triggers at bars_held == 6 with cur_r == +0.10 and no trail
            with self.subTest(side=side, case="triggers"):
                self.setUp()
                s = self.make_settings(use_early_stall_exit=True)
                mon, _ = self.open_pos(side, s, bars_held=5)
                evts = mon.check_bar("ETH", self.bar(side, fav_r=0.15, adv_r=-0.10, close_r=0.10))
                self.assertEqual(len(evts), 1)
                self.assertEqual(evts[0]["exit_reason"], "EARLY_STALL_EXIT")
                with self.db.connect() as c:
                    tax_row = c.execute("SELECT position_id, event_kind, tax_bucket FROM tax_ledger WHERE position_id='p1'").fetchone()
                    self.assertIsNotNone(tax_row)
                    self.assertEqual(tax_row["tax_bucket"], "DE_20_TERMINGESCHAEFT")

            # Does NOT trigger when cur_r == +0.40 (> 0.20)
            with self.subTest(side=side, case="above_max_r"):
                self.setUp()
                s = self.make_settings(use_early_stall_exit=True)
                mon, _ = self.open_pos(side, s, bars_held=5)
                evts = mon.check_bar("ETH", self.bar(side, fav_r=0.45, adv_r=0.0, close_r=0.40))
                self.assertEqual(evts, [])

            # Does NOT trigger when trailing is active
            with self.subTest(side=side, case="trailing_active"):
                self.setUp()
                s = self.make_settings(use_early_stall_exit=True)
                mon, _ = self.open_pos(side, s, bars_held=5, stop_r=0.0, trailing_active=1, peak_r=1.5)
                evts = mon.check_bar("ETH", self.bar(side, fav_r=0.20, adv_r=0.05, close_r=0.10))
                self.assertEqual(evts, [])

            # Toggle OFF -> does NOT trigger
            with self.subTest(side=side, case="toggle_off"):
                self.setUp()
                s = self.make_settings(use_early_stall_exit=False)
                mon, _ = self.open_pos(side, s, bars_held=5)
                evts = mon.check_bar("ETH", self.bar(side, fav_r=0.15, adv_r=-0.10, close_r=0.10))
                self.assertEqual(evts, [])


if __name__ == "__main__":
    unittest.main()
