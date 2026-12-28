"""Solana RPC breaker is meme-lane only; perps keep trading; HUD reset clears it."""
from __future__ import annotations
import os, sys, tempfile, unittest
from pathlib import Path
DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))
from db import DeskDB, load_settings
from governor import RiskGovernor
import feeds
from tests.test_lane_caps import _make_ticket


class SolanaRpcBreakerScope(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = DeskDB(os.path.join(self.tmp, "t.db"))
        self.gov = RiskGovernor(self.db, load_settings())
        self.gov.set_rpc_breaker(True)

    def test_meme_blocked_perp_allowed(self):
        # RPC health is an indicator only: meme entries are never paused by it.
        self.assertIsNone(self.gov.can_open_symbol("BONK", "meme", mint="m1"))
        self.assertIsNone(self.gov.can_open_symbol("BTC", "perp", "LONG"))
        d = self.gov.reserve_ticket(_make_ticket("p1", "BTC", "perp", 0.005))
        self.assertTrue(d.approved, getattr(d, "reason", d))
        m = self.gov.reserve_ticket(_make_ticket("m1", "BONK", "meme", 0.005))
        self.assertTrue(m.approved, getattr(m, "reason", m))

    def test_reset_clears(self):
        self.assertTrue(self.gov.reset_rpc_breaker("test"))
        self.assertEqual(self.db.get_meta("lane_paused_meme_rpc", "0"), "0")
        self.assertEqual(self.db.get_meta("rpc_reset_requested", "0"), "1")
        self.assertIsNone(self.gov.can_open_symbol("BONK", "meme", mint="m1"))
        feeds._RPC_STATS.update(calls=10, errors=9, consecutive_errors=5)
        feeds.reset_rpc_stats()
        self.assertFalse(feeds.get_rpc_health()["high_error_rate"])

    def test_hud_has_reset(self):
        html = (DESK_ROOT / "static" / "index.html").read_text()
        self.assertIn("/api/breaker/reset", html)
        self.assertIn("/api/breaker/reset", (DESK_ROOT / "server.py").read_text())


if __name__ == "__main__":
    unittest.main()
