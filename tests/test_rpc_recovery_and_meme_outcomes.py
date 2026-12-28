"""Solana RPC: recent-window health, automatic recovery probe, meme entries never paused, RESET button only when tripped,
and the tape shows why a PASS meme did not open."""
from __future__ import annotations
import os, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock
DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))
import feeds
from db import DeskDB, load_settings
from governor import RiskGovernor
from tests.test_lane_caps import _make_ticket


class RpcRecentWindow(unittest.TestCase):
    def setUp(self):
        feeds.reset_rpc_stats()
        feeds._RPC_PROBE["last_ts"] = 0.0

    def tearDown(self):
        feeds.reset_rpc_stats()

    def test_old_errors_expire_from_window(self):
        for _ in range(4):
            feeds._rpc_note(False)
        self.assertTrue(feeds.get_rpc_health()["high_error_rate"])
        old = time.time() - feeds._RPC_WINDOW_S - 5
        feeds._RPC_RECENT[:] = [(old, ok) for _, ok in feeds._RPC_RECENT]
        h = feeds.get_rpc_health()
        self.assertFalse(h["high_error_rate"])
        self.assertEqual(h["calls"], 0)
        self.assertEqual(h["lifetime_errors"], 4)

    def test_window_is_bounded_to_recent_calls(self):
        for _ in range(8):
            feeds._rpc_note(False)
        for _ in range(feeds._RPC_WINDOW_N):
            feeds._rpc_note(True)
        h = feeds.get_rpc_health()
        self.assertEqual(h["errors"], 0)
        self.assertFalse(h["high_error_rate"])

    def test_probe_recovers_when_rpc_answers(self):
        for _ in range(3):
            feeds._rpc_note(False)
        self.assertTrue(feeds.get_rpc_health()["high_error_rate"])
        with mock.patch.object(feeds, "solana_get_slot", side_effect=lambda timeout=4.0: feeds._rpc_note(True) or 1) as probe:
            self.assertTrue(feeds.probe_rpc_recovery(min_interval_s=0))
            probe.assert_called_once()
        self.assertFalse(feeds.get_rpc_health()["high_error_rate"])

    def test_probe_failure_keeps_indicator_and_is_throttled(self):
        for _ in range(3):
            feeds._rpc_note(False)
        def boom(timeout=4.0):
            feeds._rpc_note(False)
            raise RuntimeError("429")
        with mock.patch.object(feeds, "solana_get_slot", side_effect=boom) as probe:
            self.assertFalse(feeds.probe_rpc_recovery(min_interval_s=60))
            self.assertIsNone(feeds.probe_rpc_recovery(min_interval_s=60))
            self.assertEqual(probe.call_count, 1)
        self.assertTrue(feeds.get_rpc_health()["high_error_rate"])

    def test_no_probe_when_healthy(self):
        with mock.patch.object(feeds, "solana_get_slot") as probe:
            self.assertIsNone(feeds.probe_rpc_recovery())
            probe.assert_not_called()


class MemeNeverPausedByRpc(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = DeskDB(os.path.join(self.tmp, "t.db"))
        self.gov = RiskGovernor(self.db, load_settings())
        self.gov.set_rpc_breaker(True)

    def test_governor_allows_meme(self):
        self.assertEqual(self.db.get_meta("lane_paused_meme_rpc"), "1")
        self.assertIsNone(self.gov.can_open_symbol("WIF", "meme", mint="mw"))
        d = self.gov.reserve_ticket(_make_ticket("mw1", "WIF", "meme", 0.005))
        self.assertTrue(d.approved, getattr(d, "reason", d))

    def test_fast_path_not_gated_by_rpc_flag(self):
        src = (DESK_ROOT / "run.py").read_text()
        self.assertNotIn('lane_paused_meme_rpc", "0") == "1":\n            return 0', src)
        self.assertNotIn("meme_lane_paused_rpc", (DESK_ROOT / "governor.py").read_text())

    def test_reset_button_only_when_tripped(self):
        html = (DESK_ROOT / "static" / "index.html").read_text()
        self.assertIn('b.id === "solana_rpc" && b.active ?', html)
        self.assertIn("/api/breaker/reset", html)


class MemePassOutcomeOnTape(unittest.TestCase):
    def test_outcome_recorded_and_shown(self):
        import json
        import server
        from run import TradingDeskDaemon as DeskRunner
        tmp = tempfile.mkdtemp()
        db = DeskDB(os.path.join(tmp, "t.db")); db.init_schema()
        with db.connect() as c:
            c.execute("""INSERT INTO signals(ts, lane, symbol, mint, bar_ts, close_price, breakout_high, rel_vol, spread_bp,
                      depth_ratio, rank_score, status, first_fail, payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                      (time.time(), "meme", "PUNCH", "mintP", 0, 1.0, 1.0, 2.0, 1.0, 1.0, 1.0, "PASS", None, "{}"))
        r = DeskRunner.__new__(DeskRunner)
        r.db = db
        r._record_meme_entry_outcome({"symbol": "PUNCH", "mint": "mintP", "lane": "meme"}, "BLOCKED", "snapshot_failed")
        with db.connect() as c:
            row = c.execute("SELECT * FROM signals WHERE mint='mintP'").fetchone()
        self.assertEqual(json.loads(row["payload_json"])["entry_outcome"]["reason"], "snapshot_failed")
        self.assertEqual(server._format_signal_row(row)["reason"], "ALL_GATES_PASSED -> NOT OPENED: snapshot_failed")


if __name__ == "__main__":
    unittest.main()
