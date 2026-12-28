"""Regression: Hyperliquid perp mids must never mark a Solana meme sharing the ticker."""
import os, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import server
from db import DeskDB


def _ins(d, pid, lane, symbol, entry, stop, target, qty):
    with d.connect() as c:
        c.execute("""INSERT INTO positions (id,ticket_id,opened_at,lane,venue,symbol,group_name,side,entry_price,stop_price,
                     target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,rule_hash,status,fees_usd,slippage_usd)
                     VALUES (?,?,?,?,?,?,?,'LONG',?,?,?,?,?,?,?,0.01,0,12,'h','OPEN',0,0)""",
                  (pid, "t-" + pid, time.time(), lane, "hyperliquid" if lane == "perp" else "solana", symbol, lane,
                   entry, stop, target, abs(entry - stop), qty, entry * qty, abs(entry - stop) * qty))


class MarkLaneTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        dbp = Path(self._tmp.name) / "desk.db"
        d = DeskDB(str(dbp)); d.init_schema()
        _ins(d, "meme1", "meme", "WIF", 0.001, 0.0008, 0.002, 300000.0)
        _ins(d, "perp1", "perp", "WIF", 1.0, 0.9, 1.3, 100.0)
        p = mock.patch.object(server, "DB_PATH", dbp); p.start(); self.addCleanup(p.stop)

    def state_fn(self, mids):
        with mock.patch.object(server, "get_cached_mids",
                               lambda: {"mids": dict(mids), "updated_at": time.time(), "ok": True}):
            return server.build_live_state()

    def test_meme_not_marked_by_perp_mid(self):
        flat = self.state_fn({})
        st = self.state_fn({"WIF": 1.50})
        pos = {p["id"]: p for p in st["positions"]}
        meme, perp = pos["meme1"], pos["perp1"]
        self.assertIs(meme["mark_live"], False)
        self.assertAlmostEqual(meme["mark_price"], 0.001)
        self.assertAlmostEqual(meme["unrealized_pnl"], 0.0)
        self.assertIs(perp["mark_live"], True)
        self.assertAlmostEqual(perp["mark_price"], 1.5)
        self.assertAlmostEqual(perp["unrealized_pnl"], 50.0)
        self.assertAlmostEqual(st["unrealized_pnl"], 50.0)
        # equity uses net P&L: the 4.5bp exit fee grows with the $50 move
        self.assertAlmostEqual(st["equity"] - flat["equity"], 50.0 - 50.0 * 0.00045, delta=1e-3)


if __name__ == "__main__":
    unittest.main()
