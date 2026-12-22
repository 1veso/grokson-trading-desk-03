import os, sys, tempfile, time, unittest
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE)

import feeds
from db import DeskDB, load_settings
from governor import RiskGovernor
from agents.monitor import MonitorAgent

ENTRY, RISK = 1.00, 0.10


def settings():
    s = dict(load_settings()); assert s["mode"] == "PAPER"
    s["perp_exit"] = dict(s.get("perp_exit") or {})
    s["perp_exit"].update({
        "breakeven_r": 1.0,
        "breakeven_offset_r": 0.1,
        "trail_activation_r": 1.4,
        "early_trail_r": 0.55,
        "partial_r": 2.0,
        "partial_fraction": 0.30,
        "runner_trail_r": 0.45,
        "tight_trail_r": 3.0,
        "tight_trail_distance_r": 0.35,
        "profit_aware_time_exit": False,
        "use_extended_5m_time_stop": False,
        "use_fee_covered_breakeven": False,
        "use_midway_risk_reduction": False,
        "perp_stop_slippage_bp": 0.0,
    })
    return s


class SteppedTrail(unittest.TestCase):
    def setUp(self):
        self.p = mock.patch.object(feeds, "jupiter_sell_price", return_value=None); self.p.start()
        self.d = DeskDB(os.path.join(tempfile.mkdtemp(), "st.db")); self.d.init_schema()
        self.d.set_meta("paper_equity", "10000.000000")
        self.s = settings(); self.gov = RiskGovernor(self.d, self.s)

    def tearDown(self):
        self.p.stop()

    def mon(self, side, bars_held=0, pid="p1"):
        sg = -1 if side == "SHORT" else 1
        stop = ENTRY - sg * RISK; target = ENTRY + sg * 2 * RISK
        with self.d.connect() as c:
            c.execute("""INSERT INTO positions (id,ticket_id,opened_at,lane,venue,symbol,group_name,side,entry_price,stop_price,
                         target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,rule_hash,status,fees_usd,slippage_usd)
                         VALUES (?,?,?,'perp','hyperliquid','ONDO','perp',?,?,?,?,?,1000,1000,100,0.01,?,12,'h','OPEN',0.35,0.1)""",
                      (pid, "t-" + pid, time.time(), side, ENTRY, stop, target, RISK, bars_held))
        m = MonitorAgent(self.d, self.gov, self.s)
        return m, m.active_positions[pid]

    @staticmethod
    def px(side, r):  # price at +r R in favour
        return ENTRY + (-1 if side == "SHORT" else 1) * r * RISK

    def bar(self, side, fav_r, adv_r=0.0):
        a, f = self.px(side, adv_r), self.px(side, fav_r)
        return {"h": max(a, f), "l": min(a, f), "c": f}

    def stop_r(self, side, pos):
        return (-1 if side == "SHORT" else 1) * (float(pos["stop_price"]) - ENTRY) / RISK

    def test_breakeven_plus_offset(self):
        for side in ("SHORT", "LONG"):
            with self.subTest(side=side):
                self.setUp(); m, pos = self.mon(side)
                self.assertEqual(m.check_bar("ONDO", self.bar(side, 1.0)), [])
                self.assertAlmostEqual(self.stop_r(side, pos), 0.1, places=9)
                self.assertEqual(int(pos["trailing_active"]), 0)

    def test_1_8R_trail_locks_1_25R_and_stops_out(self):
        for side in ("SHORT", "LONG"):
            with self.subTest(side=side):
                self.setUp(); m, pos = self.mon(side)
                m.check_bar("ONDO", self.bar(side, 1.8))
                self.assertEqual(int(pos["trailing_active"]), 1)
                self.assertAlmostEqual(self.stop_r(side, pos), 1.25, places=9)
                self.assertEqual(int(pos["partial_taken"]), 0)
                evts = m.check_bar("ONDO", self.bar(side, 1.0, adv_r=1.0))
                self.assertEqual(len(evts), 1)
                self.assertEqual(evts[0]["exit_reason"], "TRAILING_STOP")
                self.assertAlmostEqual((-1 if side == "SHORT" else 1) * (evts[0]["exit_price"] - ENTRY) / RISK, 1.25, places=6)

    def test_2R_partial_30pct_trail_045(self):
        for side in ("SHORT", "LONG"):
            with self.subTest(side=side):
                self.setUp(); m, pos = self.mon(side)
                evts = m.check_bar("ONDO", self.bar(side, 2.0))
                self.assertTrue(evts and evts[0].get("partial"))
                self.assertAlmostEqual(float(pos["qty"]), 700.0, places=6)
                self.assertAlmostEqual(self.stop_r(side, pos), 1.55, places=9)

    def test_partial_keeps_better_peak(self):
        for side in ("SHORT", "LONG"):
            with self.subTest(side=side):
                self.setUp(); m, pos = self.mon(side)
                m.check_bar("ONDO", self.bar(side, 2.5))
                self.assertAlmostEqual((-1 if side == "SHORT" else 1) * (float(pos["peak_price"]) - ENTRY) / RISK, 2.5, places=9)
                self.assertAlmostEqual(self.stop_r(side, pos), 2.05, places=9)

    def test_4R_tight_trail_035(self):
        for side in ("SHORT", "LONG"):
            with self.subTest(side=side):
                self.setUp(); m, pos = self.mon(side)
                m.check_bar("ONDO", self.bar(side, 2.0))
                m.check_bar("ONDO", self.bar(side, 4.0, adv_r=2.0))
                self.assertAlmostEqual(self.stop_r(side, pos), 3.65, places=9)
                with self.d.connect() as c:
                    self.assertAlmostEqual(c.execute("SELECT stop_price FROM positions WHERE id='p1'").fetchone()[0], float(pos["stop_price"]), places=12)

    def test_time_exit_skipped_only_when_trailing(self):
        for side in ("SHORT", "LONG"):
            with self.subTest(side=side, trailing=True):
                self.setUp(); m, pos = self.mon(side, bars_held=10)
                m.check_bar("ONDO", self.bar(side, 1.6))  # bar 11, trailing on
                self.assertEqual(int(pos["trailing_active"]), 1)
                self.assertEqual(m.check_bar("ONDO", self.bar(side, 1.6, adv_r=1.2)), [])  # bar 12
                self.assertIn("p1", m.active_positions)
            with self.subTest(side=side, trailing=False):
                self.setUp(); m, pos = self.mon(side, bars_held=11)
                evts = m.check_bar("ONDO", self.bar(side, 0.3))
                self.assertEqual(len(evts), 1); self.assertEqual(evts[0]["exit_reason"], "TIME_12")


if __name__ == "__main__":
    unittest.main()
