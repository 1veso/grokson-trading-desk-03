#!/usr/bin/env python3
"""Tests for meme stop overshoot mitigation (6% stop + 10s poll) and runner breathing room
(25% partial @ +2.5R, 18% trail, 14% tight trail above +4R)."""
from __future__ import annotations

import copy
import sys
import tempfile
import time
import unittest
from pathlib import Path

DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

from agents.monitor import MonitorAgent
from agents.scout import ScoutAgent
from db import DeskDB, load_settings
from governor import RiskGovernor

LIVE_SETTINGS = load_settings(DESK_ROOT / "settings.yaml")


def _open_meme_pos(db: DeskDB, mon: MonitorAgent, pid: str, entry: float = 1.0, stop: float = 0.94, qty: float = 1000.0):
    r_unit = abs(entry - stop)
    target = entry + 2.5 * r_unit
    notional = entry * qty
    risk = r_unit * qty
    with db.connect() as c:
        c.execute(
            """INSERT INTO positions(
                id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                entry_price, stop_price, target_price, r_unit, qty, notional_usd,
                risk_usd, risk_pct, max_bars, rule_hash, status, fees_usd, slippage_usd
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,24,'test','OPEN',0.50,0.0)""",
            (pid, pid, time.time(), "meme", "solana", "MEMETEST", "SOLANA_MEME", "LONG",
             entry, stop, target, r_unit, qty, notional, risk, 0.015),
        )
    mon.rebuild_state()


class TestMemeExitTuning(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "desk.db")
        self.db.init_schema()
        self.s = copy.deepcopy(LIVE_SETTINGS)
        self.gov = RiskGovernor(self.db, self.s)
        self.mon = MonitorAgent(self.db, self.gov, self.s)

    def tearDown(self):
        self.tmp.cleanup()

    def test_live_settings_meme_exit_and_stop_values(self):
        self.assertEqual(self.s["mode"], "PAPER")
        sc = self.s["scout"]
        self.assertAlmostEqual(float(sc["meme_stop_pct"]), 0.06, places=6)

        me = self.s["meme_exit"]
        self.assertEqual(int(me["monitor_interval_s"]), 10)
        self.assertAlmostEqual(float(me["partial_take_r"]), 2.5, places=6)
        self.assertAlmostEqual(float(me["partial_take_pct"]), 25.0, places=6)
        self.assertAlmostEqual(float(me["trail_pct"]), 18.0, places=6)
        self.assertAlmostEqual(float(me["tight_trail_pct"]), 14.0, places=6)

    def test_scout_sets_6pct_stop(self):
        scout = ScoutAgent(self.db, self.s)
        pair = {
            "baseToken": {"symbol": "M6STOP", "address": "Mint6666666666666666666666666666666666666666"},
            "liquidity": {"usd": 80000.0},
            "pairCreatedAt": (time.time() - 120 * 60) * 1000.0,
            "priceUsd": "1.0",
            "priceChange": {"m5": 5.0},
            "volume": {"m5": 2500.0, "h1": 10000.0},
            "txns": {"m5": {"buys": 10, "sells": 2}},
        }
        res = scout.evaluate_meme_pool("M6STOP", "Mint6666666666666666666666666666666666666666", pair)
        self.assertAlmostEqual(res["signal_low"], 0.94, places=6)

    def test_meme_stops_out_at_minus_6pct(self):
        _open_meme_pos(self.db, self.mon, "M_STOP", entry=1.00, stop=0.94, qty=1000.0)
        # Still open above -6%
        evt = self.mon.check_meme_price("M_STOP", 0.945)
        self.assertIsNone(evt)
        self.assertIn("M_STOP", self.mon.active_positions)

        # Stops out at -6%
        evt = self.mon.check_meme_price("M_STOP", 0.94)
        self.assertIsNotNone(evt)
        self.assertEqual(evt["exit_reason"], "STOP")
        self.assertAlmostEqual(float(evt["exit_price"]), 0.94, places=6)
        self.assertNotIn("M_STOP", self.mon.active_positions)

    def test_no_partial_at_2r_takes_25pct_at_2_5r_and_never_loosens_below_be(self):
        _open_meme_pos(self.db, self.mon, "M_PART", entry=1.00, stop=0.94, qty=1000.0)
        # +1.5R = 1.09 activates trailing and moves stop to BE (1.00)
        evt = self.mon.check_meme_price("M_PART", 1.09)
        self.assertIsNone(evt)
        p = self.mon.active_positions["M_PART"]
        self.assertEqual(int(p["trailing_active"]), 1)
        self.assertEqual(int(p["partial_taken"]), 0)
        self.assertAlmostEqual(float(p["stop_price"]), 1.00, places=6)

        # +2.0R = 1.12 -> NO partial taken yet
        evt = self.mon.check_meme_price("M_PART", 1.12)
        self.assertIsNone(evt)
        p = self.mon.active_positions["M_PART"]
        self.assertEqual(int(p["partial_taken"]), 0)
        self.assertAlmostEqual(float(p["qty"]), 1000.0, places=6)
        self.assertAlmostEqual(float(p["stop_price"]), 1.00, places=6)

        # +2.5R = 1.15 -> takes 25% partial (leaving 75% runner), stop stays >= BE (1.00)
        # Note: 1.15 * (1 - 0.18) = 0.943 < 1.00, so BE floor protects stop at 1.00
        evt = self.mon.check_meme_price("M_PART", 1.15)
        self.assertIsNotNone(evt)
        self.assertTrue(evt.get("partial"))
        self.assertEqual(evt["exit_reason"], "PARTIAL_2R")
        self.assertAlmostEqual(float(evt["fraction"]), 0.25, places=6)
        p = self.mon.active_positions["M_PART"]
        self.assertEqual(int(p["partial_taken"]), 1)
        self.assertAlmostEqual(float(p["qty"]), 750.0, places=6)
        self.assertGreaterEqual(float(p["stop_price"]), 1.00)
        self.assertAlmostEqual(float(p["stop_price"]), 1.00, places=6)

    def test_meme_runner_survives_14pct_pullback_and_exits_on_18pct_pullback(self):
        _open_meme_pos(self.db, self.mon, "M_TRAIL", entry=1.00, stop=0.94, qty=1000.0)
        # Reach peak 1.23 (+3.83R < 4.0R tight_trail_r) -> partial taken & 18% trail active
        # Trail stop = 1.23 * 0.82 = 1.0086 (> BE 1.00)
        evt = self.mon.check_meme_price("M_TRAIL", 1.23)
        self.assertIsNotNone(evt)
        self.assertTrue(evt.get("partial"))
        p = self.mon.active_positions["M_TRAIL"]
        self.assertAlmostEqual(float(p["qty"]), 750.0, places=6)
        self.assertAlmostEqual(float(p["stop_price"]), 1.23 * 0.82, places=6)

        # 14% pullback from peak (1.23 * 0.86 = 1.0578) -> SURVIVES
        evt = self.mon.check_meme_price("M_TRAIL", 1.23 * 0.86)
        self.assertIsNone(evt)
        self.assertIn("M_TRAIL", self.mon.active_positions)

        # 18%+ pullback from peak (1.23 * 0.819 = 1.00737 <= 1.0086) -> EXITS via TRAILING_STOP
        evt = self.mon.check_meme_price("M_TRAIL", 1.23 * 0.819)
        self.assertIsNotNone(evt)
        self.assertEqual(evt["exit_reason"], "TRAILING_STOP")
        self.assertAlmostEqual(float(evt["exit_price"]), 1.23 * 0.82, places=6)
        self.assertNotIn("M_TRAIL", self.mon.active_positions)

    def test_meme_runner_tightens_to_14pct_above_4r(self):
        _open_meme_pos(self.db, self.mon, "M_TIGHT", entry=1.00, stop=0.94, qty=1000.0)
        # Step within 25% per tick (unconfirmed >25% DexScreener jumps require Jupiter)
        evt = self.mon.check_meme_price("M_TIGHT", 1.18)
        self.assertIsNotNone(evt)
        self.assertTrue(evt.get("partial"))
        # Peak 1.30 = +5.0R (>= 4.0R tight_trail_r) -> 14% tight trail: stop = 1.30 * 0.86 = 1.118
        evt2 = self.mon.check_meme_price("M_TIGHT", 1.30)
        self.assertIsNone(evt2)
        p = self.mon.active_positions["M_TIGHT"]
        self.assertAlmostEqual(float(p["stop_price"]), 1.30 * 0.86, places=6)

        # 12% pullback (1.30 * 0.88 = 1.144) -> survives
        self.assertIsNone(self.mon.check_meme_price("M_TIGHT", 1.30 * 0.88))

        # 14%+ pullback (1.30 * 0.859 = 1.1167 <= 1.118) -> exits
        evt = self.mon.check_meme_price("M_TIGHT", 1.30 * 0.859)
        self.assertIsNotNone(evt)
        self.assertEqual(evt["exit_reason"], "TRAILING_STOP")


if __name__ == "__main__":
    unittest.main()
