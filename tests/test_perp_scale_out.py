"""Perp scale-out: 30% of original at +0.75R, 50% of original at +1.5R, 20% runner on the existing trail."""
from __future__ import annotations
import os, sys, tempfile, time, unittest
from pathlib import Path
DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))
from db import DeskDB, load_settings
from governor import RiskGovernor
from agents.monitor import MonitorAgent

ENTRY, RISK = 100.0, 2.0


class PerpScaleOut(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = DeskDB(os.path.join(self.tmp, "t.db")); self.db.init_schema()
        self.db.set_meta("paper_equity", "10000.000000")
        self.s = load_settings(DESK_ROOT / "settings.yaml")
        self.assertEqual(str(self.s["mode"]).upper(), "PAPER")
        self.gov = RiskGovernor(self.db, self.s)

    def open(self, side="LONG", pid="p1"):
        sg = -1 if side == "SHORT" else 1
        with self.db.connect() as c:
            c.execute("""INSERT INTO positions (id,ticket_id,opened_at,lane,venue,symbol,group_name,side,entry_price,stop_price,
                         target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,rule_hash,status,fees_usd,slippage_usd)
                         VALUES (?,?,?,'perp','hyperliquid','SOL','SOLANA',?,?,?,?,?,10,1000,20,0.01,0,24,'h','OPEN',0.45,0.0)""",
                      (pid, "t-" + pid, time.time(), side, ENTRY, ENTRY - sg * RISK, ENTRY + sg * 2 * RISK, RISK))
        m = MonitorAgent(self.db, self.gov, self.s)
        return m, m.active_positions[pid]

    @staticmethod
    def px(side, r):
        return ENTRY + (-1 if side == "SHORT" else 1) * r * RISK

    def live(self, m, side, r):
        return m.check_perp_live({"SOL": self.px(side, r)})

    def legs(self, pid="p1"):
        with self.db.connect() as c:
            return {r["id"]: dict(r) for r in c.execute("SELECT * FROM positions WHERE id LIKE ? AND status='CLOSED'", (pid + "-P%",))}

    def test_settings(self):
        pe = self.s["perp_exit"]
        self.assertTrue(pe["scale_out_enabled"])
        self.assertAlmostEqual(float(pe["scale_out_1_r"]), 0.75)
        self.assertAlmostEqual(float(pe["scale_out_1_fraction"]), 0.30)
        self.assertAlmostEqual(float(pe["scale_out_2_r"]), 1.5)
        self.assertAlmostEqual(float(pe["scale_out_2_fraction"]), 0.50)
        self.assertAlmostEqual(float(pe["take_profit_r"]), 0.0)
        self.assertAlmostEqual(float(pe["stop_loss_r"]), 1.0)
        self.assertAlmostEqual(float(self.s["risk_per_trade"]["liquid"]), 0.03)
        self.assertAlmostEqual(float(self.s["size_caps"]["liquid"]), 30000)
        me = self.s["meme_exit"]
        self.assertAlmostEqual(float(me["partial_take_r"]), 2.5)
        self.assertAlmostEqual(float(me["partial_take_pct"]), 25.0)

    def test_two_steps_and_runner(self):
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side):
                self.setUp(); m, pos = self.open(side)
                self.assertEqual(self.live(m, side, 0.5), [])
                stop0 = float(pos["stop_price"])
                ev = self.live(m, side, 0.75)
                self.assertEqual([e["exit_reason"] for e in ev], ["PARTIAL_075R"])
                self.assertAlmostEqual(float(pos["qty"]), 7.0, places=9)
                self.assertAlmostEqual(float(pos["stop_price"]), stop0, places=9)  # no early breakeven
                self.assertEqual(int(pos["trailing_active"]), 0)
                self.assertEqual(self.live(m, side, 1.0), [])
                ev = self.live(m, side, 1.5)
                self.assertEqual([e["exit_reason"] for e in ev], ["PARTIAL_15R"])
                self.assertAlmostEqual(float(pos["qty"]), 2.0, places=9)
                self.assertEqual(int(pos["trailing_active"]), 1)
                legs = self.legs()
                self.assertAlmostEqual(legs["p1-P075"]["qty"], 3.0, places=9)
                self.assertAlmostEqual(legs["p1-P150"]["qty"], 5.0, places=9)
                self.assertAlmostEqual(legs["p1-P075"]["exit_price"], self.px(side, 0.75), places=9)
                self.assertAlmostEqual(legs["p1-P150"]["exit_price"], self.px(side, 1.5), places=9)
                with self.db.connect() as c:
                    kinds = {r[0]: r[1] for r in c.execute("SELECT position_id, event_kind FROM tax_ledger WHERE position_id LIKE 'p1-%'")}
                self.assertEqual(kinds, {"p1-P075": "PARTIAL", "p1-P150": "PARTIAL"})
                # runner exits on the existing trail
                self.live(m, side, 3.0)
                trail = float(pos["stop_price"])
                ev = self.live(m, side, (trail - ENTRY) / RISK * (-1 if side == "SHORT" else 1) - 0.01)
                self.assertTrue(ev and ev[0]["exit_reason"] == "TRAILING_STOP", ev)
                self.assertNotIn("p1", m.active_positions)

    def test_jump_through_both_levels(self):
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side):
                self.setUp(); m, pos = self.open(side)
                ev = self.live(m, side, 1.8)
                self.assertEqual([e["exit_reason"] for e in ev], ["PARTIAL_075R", "PARTIAL_15R"])
                self.assertAlmostEqual(float(pos["qty"]), 2.0, places=9)
                self.assertEqual(int(pos["partial_taken"]), 2)
                legs = self.legs()
                self.assertAlmostEqual(legs["p1-P075"]["qty"], 3.0, places=9)
                self.assertAlmostEqual(legs["p1-P150"]["qty"], 5.0, places=9)

    def test_no_double_partial_across_polls_and_restart(self):
        m, pos = self.open("LONG")
        self.live(m, "LONG", 0.8)
        for _ in range(3):
            self.assertEqual(self.live(m, "LONG", 0.9), [])
        m2 = MonitorAgent(self.db, self.gov, self.s)  # restart
        pos2 = m2.active_positions["p1"]
        self.assertEqual(int(pos2["partial_taken"]), 1)
        self.assertEqual(self.live(m2, "LONG", 1.0), [])
        self.assertAlmostEqual(float(pos2["qty"]), 7.0, places=9)
        ev = self.live(m2, "LONG", 1.6)
        self.assertEqual([e["exit_reason"] for e in ev], ["PARTIAL_15R"])
        m3 = MonitorAgent(self.db, self.gov, self.s)
        self.assertEqual(self.live(m3, "LONG", 1.7), [])
        self.assertAlmostEqual(float(m3.active_positions["p1"]["qty"]), 2.0, places=9)
        self.assertEqual(sorted(self.legs()), ["p1-P075", "p1-P150"])

    def test_bar_path_jump(self):
        m, pos = self.open("LONG")
        ev = m.check_bar("SOL", {"h": self.px("LONG", 1.6), "l": self.px("LONG", 0.2), "c": self.px("LONG", 1.4)})
        self.assertEqual([e["exit_reason"] for e in ev], ["PARTIAL_075R", "PARTIAL_15R"])
        self.assertAlmostEqual(float(pos["qty"]), 2.0, places=9)


if __name__ == "__main__":
    unittest.main()
