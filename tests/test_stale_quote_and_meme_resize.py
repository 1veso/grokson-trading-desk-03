import os, sys, time, unittest
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE)
import run
from agents import cost as costmod
from agents.cost import CostGateAgent

CFG = {"cost_gate": {"max_quote_age_s": 10, "liquid_full_cycle_bp": 30, "max_cost_share_of_reward": 0.5,
                     "meme_full_cycle_bp": 400, "meme_exit_impact_pct": 1.0}}


def mkbook(age):
    return {"fetched_at": time.time() - age, "mid": 100.0, "best_ask": 100.01, "best_bid": 99.99, "spread_bp": 2.0,
            "asks": [(100.01, 1000.0)], "bids": [(99.99, 1000.0)]}


class Gate(CostGateAgent):
    def __init__(self):
        self.db = None; self.settings = CFG; self.cfg = CFG["cost_gate"]
    def _record(self, lane, sym, size, *a):
        return {"lane": lane, "size_usd": size, "passed": a[-2], "reason": a[-1]}


class PerpRefresh(unittest.TestCase):
    def test_stale_snapshot_fails_but_refreshed_passes(self):
        g = Gate(); books = {"BTC": mkbook(25.0)}
        self.assertTrue(g.find_largest_passing_perp_size("BTC", books["BTC"], 500, 200)["reason"].startswith("stale_quote"))
        fresh = mkbook(0.2)
        with mock.patch.object(run, "hl_l2_book", return_value=fresh):
            b = run.refresh_perp_book("BTC", books)
        self.assertIs(b, fresh); self.assertIs(books["BTC"], fresh)
        self.assertTrue(g.find_largest_passing_perp_size("BTC", b, 500, 200)["passed"])

    def test_refresh_error_falls_back(self):
        old = mkbook(25.0); books = {"BTC": old}
        with mock.patch.object(run, "hl_l2_book", side_effect=RuntimeError("boom")):
            self.assertIs(run.refresh_perp_book("BTC", books), old)
            self.assertIsNone(run.refresh_perp_book("ETH", books))


def fake_rt(threshold):
    calls = []
    def rt(mint, size):
        calls.append(size)
        return {"ok": True, "round_trip_loss_bp": 50.0, "sell_impact_pct": 0.9 if size <= threshold else 1.21}
    return rt, calls


class MemeResize(unittest.TestCase):
    def run_gate(self, desired, threshold):
        rt, calls = fake_rt(threshold)
        with mock.patch.object(costmod, "jupiter_round_trip", rt):
            return Gate().find_largest_passing_meme_size("SOLC", "mint", desired), calls

    def test_steps_to_015(self):
        r, calls = self.run_gate(2000, 300)
        self.assertTrue(r["passed"]); self.assertEqual(r["size_usd"], 300.0)
        self.assertEqual(calls, [2000, 1500, 1000, 500, 300])

    def test_steps_to_005(self):
        r, calls = self.run_gate(2000, 100)
        self.assertTrue(r["passed"]); self.assertEqual(r["size_usd"], 100.0)

    def test_floor_stops(self):
        r, calls = self.run_gate(200, 1)  # 0.10*200=20 < 25 -> stop
        self.assertFalse(r["passed"]); self.assertEqual(calls, [200, 150, 100, 50, 30])
        self.assertTrue(r["reason"].startswith("exit_impact"))


if __name__ == "__main__":
    unittest.main()
