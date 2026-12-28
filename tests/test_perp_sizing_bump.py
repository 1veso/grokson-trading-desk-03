import shutil, tempfile, unittest
from pathlib import Path
import sys
DESK_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK_ROOT))
from db import DeskDB, load_settings  # noqa
from governor import RiskGovernor  # noqa


class TestPerpSizingBump(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="desk_perp_bump_")
        self.db = DeskDB(Path(self.tmp) / "desk.db")
        self.db.init_schema()
        self.s = load_settings(DESK_ROOT / "settings.yaml")
        self.s["paper_equity"] = 10000.0
        self.gov = RiskGovernor(self.db, self.s, kill_file=Path(self.tmp) / "KILL")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_live_settings(self):
        s = self.s
        self.assertEqual(str(s["mode"]).upper(), "PAPER")
        self.assertAlmostEqual(s["risk_per_trade"]["liquid"], 0.03)
        self.assertAlmostEqual(s["risk_per_trade"]["meme"], 0.015)
        self.assertEqual(int(s["size_caps"]["liquid"]), 30000)
        self.assertEqual(int(s["size_caps"]["meme"]), 2000)
        self.assertAlmostEqual(s["open_risk_cap_by_lane"]["perp"], 0.18)
        self.assertAlmostEqual(s["total_open_risk_cap"], 0.30)
        self.assertAlmostEqual(s["pause_at_daily_loss"], 0.10)
        for g in ("SOLANA", "ETH_CHAIN"):
            self.assertGreaterEqual(s["correlated_groups"][g], 0.06)

    def test_sizing_1pct_stop(self):
        self.s["paper_equity"] = 7500.0
        self.s["risk_per_trade"]["liquid"] = 0.03  # sizing math at the $30k cap
        a = self.gov.size_for_trade("perp", 100.0, 99.0, equity_usd=7500.0)
        self.assertAlmostEqual(a["notional_usd"], 22500.0, places=2)
        self.assertAlmostEqual(a["risk_usd"], 225.0, places=2)
        b = self.gov.size_for_trade("perp", 100.0, 99.0, equity_usd=10000.0)
        self.assertAlmostEqual(b["notional_usd"], 30000.0, places=2)
        c = self.gov.size_for_trade("perp", 100.0, 99.5, equity_usd=10000.0)
        self.assertAlmostEqual(c["notional_usd"], 30000.0, places=2)  # capped
        # 20x leverage: $30k needs $1.5k margin; leverage cap not binding at $7.5k
        self.assertGreaterEqual(7500.0 * float(self.s["perp_leverage"]), 6 * 30000.0 / 1.2)

    def test_daily_breaker(self):
        limit = float(self.s["pause_at_daily_loss"])
        self.assertLess(2 * 0.03, limit)
        self.assertGreater(4 * 0.03, limit)
        self.gov.record_daily_pnl(-300.0)
        self.gov.record_daily_pnl(-300.0)
        self.assertNotEqual(self.db.get_meta("breaker_daily_loss"), "1")
        self.gov.record_daily_pnl(-300.0)
        self.gov.record_daily_pnl(-300.0)
        self.assertEqual(self.db.get_meta("breaker_daily_loss"), "1")
