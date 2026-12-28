"""Regression tests for the Dec 2026 strategy audit: premium shortcut, stop replay, stop fills, slippage, rule hash, live exits, honest prices."""
from __future__ import annotations

import copy
import sys
import tempfile
import time
import unittest
from pathlib import Path

DESK_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK_ROOT))

import controls
from agents.executor import ExecutorAgent, PaperVenueLedger
from agents.lab import StrategyLabAgent
from agents.monitor import MonitorAgent
from agents.planner import PlannerAgent
from agents.scout import ScoutAgent
from db import DeskDB, load_settings
from governor import RiskGovernor


class TestStrategyAuditFixes(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "t.db")
        self.s = load_settings(DESK_ROOT / "settings.yaml")
        self.s["perp_exit"] = dict(self.s["perp_exit"])
        self.s["perp_exit"]["scale_out_enabled"] = False  # exit-mechanics tests; scale-out has its own tests
        self.gov = RiskGovernor(self.db, self.s, kill_file=Path(self.tmp.name) / "KILL")
        self.planner = PlannerAgent(self.db, self.gov, self.s)
        self.mon = MonitorAgent(self.db, self.gov, self.s)
        self.t0 = int(time.time() * 1000)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _open(self, px: float = 100.0, trigger: float = 100.0, stop: float = 99.0) -> str:
        ex = ExecutorAgent(self.db, self.gov, self.planner, PaperVenueLedger(), self.s)
        tkt = self.planner.build_ticket("SOL", "perp", trigger, px, stop, self.t0, 10.0)
        res = ex.execute_ticket(tkt, fill_price_override=px)
        self.mon.rebuild_state()
        return res["position_id"]

    def _bar(self, i: int, o: float, h: float, l: float, c: float) -> dict:
        t = self.t0 + 60_000 + i * 300_000
        return {"t": t, "T": t + 299_999, "o": o, "h": h, "l": l, "c": c, "v": 1.0}

    def _stop_pass(self, bar: dict, mon: MonitorAgent | None = None) -> list:
        return (mon or self.mon).check_bar("SOL", bar, 0.0, bar_clock=True, count_bar=False)

    def test_premium_without_breakout_never_buys(self) -> None:
        now = int(time.time() * 1000)
        bars = [{"t": now - (40 - i) * 300_000, "T": now - (39 - i) * 300_000 - 1, "o": 100.0, "h": 100.3, "l": 99.7, "c": 99.9, "v": 10.0} for i in range(40)]
        r = ScoutAgent(self.db, self.s).evaluate_bars(
            "XYZ", bars, "perp", spread_bp=1.0, vol_24h_usd=1e8, perp_premium_bp=20.0,
            htf={"trend": "UP"}, btc_htf_trend={"trend": "UP"},
        )
        self.assertFalse(r["passed"])
        self.assertTrue(r["first_fail"].startswith("basis_not_tradeable"))

    def test_rebuild_and_restart_do_not_replay_old_bars(self) -> None:
        pid = self._open()
        b1, b2 = self._bar(0, 100, 101.0, 99.9, 100.9), self._bar(1, 100.9, 101.8, 100.8, 101.7)
        b3 = self._bar(2, 101.7, 102.0, 101.6, 101.9)
        for b in (b1, b2):
            self.assertEqual(self._stop_pass(b), [])
        self.mon.rebuild_state()                                       # another position opened
        restarted = MonitorAgent(self.db, self.gov, self.s)            # container restart
        for b in (b1, b2, b3):
            self.assertEqual(self._stop_pass(b, restarted), [])
        self.assertIn(pid, restarted.active_positions)

    def test_stop_fills_at_open_when_bar_opens_beyond_stop(self) -> None:
        self._open()
        self.assertEqual(self._stop_pass(self._bar(0, 100, 101.8, 99.9, 100.3)), [])
        evt = self._stop_pass(self._bar(1, 100.3, 100.4, 100.1, 100.2))[0]
        self.assertEqual(evt["exit_reason"], "TRAILING_STOP")
        self.assertLessEqual(evt["exit_price"], 100.3)

    def test_entry_slippage_charged_once(self) -> None:
        pid = self._open(px=100.0, trigger=99.9)
        self.mon._close_position(self.mon.active_positions[pid], 100.0, "FLATTEN", 1)
        with self.db.connect() as conn:
            r = dict(conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone())
        self.assertAlmostEqual(r["net_pnl_usd"], -r["fees_usd"], places=3)

    def test_rule_hash_changes_with_any_rule(self) -> None:
        base = StrategyLabAgent(self.db, self.s).rule_hash()
        for sec, key, val in (("scout", "perp_timeframe", "15m"), ("perp_exit", "trail_activation_r", 9.0), ("risk_per_trade", "liquid", 0.01)):
            s = copy.deepcopy(self.s)
            s[sec][key] = val
            self.assertNotEqual(base, StrategyLabAgent(self.db, s).rule_hash(), key)

    # ---- live exits, close prices, displayed profit ----
    @staticmethod
    def _book(bid: float, size: float = 1e6):
        return lambda coin: {"bids": [(bid, size)], "asks": [(bid + 0.02, size)], "best_bid": bid, "best_ask": bid + 0.02, "mid": bid + 0.01}

    def _levels(self, sl: float, tp: float) -> None:
        self.s["perp_exit"].update(stop_loss_r=sl, take_profit_r=tp, trail_activation_r=5.0, breakeven_r=5.0)

    def _row(self, pid: str) -> dict:
        with self.db.connect() as conn:
            return dict(conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone())

    def test_stop_and_target_levels_are_written_and_survive_rebuild(self) -> None:
        self._levels(0.75, 1.5)
        pid = self._open()
        for _ in range(2):
            r = self._row(pid)
            self.assertAlmostEqual(r["stop_price"], 99.25)
            self.assertAlmostEqual(r["target_price"], 101.5)
            self.assertAlmostEqual(self.mon._r_unit(self.mon.active_positions[pid]), 1.0)
            self.mon.rebuild_state()

    def test_live_stop_fires_between_bars_at_book_price(self) -> None:
        self._levels(0.75, 1.5)
        pid = self._open()
        self.assertEqual(self.mon.check_perp_live({"SOL": 99.30}, self._book(99.29)), [])
        evt = self.mon.check_perp_live({"SOL": 99.24}, self._book(99.20))[0]
        self.assertEqual((evt["exit_reason"], round(evt["exit_price"], 6)), ("STOP", 99.2))
        r = self._row(pid)
        self.assertAlmostEqual(r["net_pnl_usd"], r["gross_pnl_usd"] - r["fees_usd"], places=3)

    def test_live_take_profit_fires_at_level(self) -> None:
        self._levels(0.75, 1.5)
        self._open()
        self.assertEqual(self.mon.check_perp_live({"SOL": 101.49}, self._book(101.48)), [])
        evt = self.mon.check_perp_live({"SOL": 101.6}, self._book(101.59))[0]
        self.assertEqual((evt["exit_reason"], round(evt["exit_price"], 6)), ("TAKE_PROFIT", 101.5))

    def test_short_levels(self) -> None:
        self._levels(0.75, 1.5)
        ex = ExecutorAgent(self.db, self.gov, self.planner, PaperVenueLedger(), self.s)
        tkt = self.planner.build_ticket("SOL", "perp", 100.0, 100.0, 101.0, self.t0, 10.0, side="SHORT")
        ex.execute_ticket(tkt, fill_price_override=100.0)
        self.mon.rebuild_state()
        self.assertEqual(self.mon.check_perp_live({"SOL": 98.6}, self._book(98.6)), [])
        self.assertEqual(self.mon.check_perp_live({"SOL": 98.4}, self._book(98.4))[0]["exit_reason"], "TAKE_PROFIT")

    def test_watched_bar_cannot_fake_a_trailing_exit(self) -> None:
        self._open()
        base = time.time() + 1
        for k in range(200):                                            # live prices through the whole bar, new high at the end
            self.assertEqual(self.mon.check_perp_live({"SOL": 100.0 + 0.0095 * k}, self._book(100.0 + 0.0095 * k), now=base + 2 * k), [])
        bar = {"t": int((base + 20) * 1000), "T": int((base + 320) * 1000), "o": 100.1, "h": 101.9, "l": 100.1, "c": 101.8, "v": 1.0}
        self.assertEqual(self._stop_pass(bar), [])

    def test_bar_is_backup_when_live_prices_are_down(self) -> None:
        self._open()
        base = time.time() + 1
        self.mon.check_perp_live({"SOL": 100.0}, self._book(100.0), now=base)
        bar = {"t": int((base + 100) * 1000), "T": int((base + 400) * 1000), "o": 100.0, "h": 100.1, "l": 98.9, "c": 99.8, "v": 1.0}
        self.assertEqual(self._stop_pass(bar)[0]["exit_reason"], "STOP")

    def test_close_never_books_entry_price(self) -> None:
        from unittest import mock
        import feeds
        pid = self._open()
        with mock.patch.object(feeds, "hl_l2_book", side_effect=TimeoutError()):
            with self.assertRaises(controls.ManualCloseError):
                controls.manual_close_position(self.db, self.s, pid, notify_fn=lambda t: None)
            self.assertEqual(self.mon.flatten_all(), [])
        self.assertEqual(self._row(pid)["status"], "OPEN")
        with mock.patch.object(feeds, "hl_l2_book", side_effect=lambda c, timeout=12.0: self._book(101.0)(c)):
            evt = self.mon.flatten_all()[0]
        self.assertAlmostEqual(evt["exit_price"], 101.0)


if __name__ == "__main__":
    unittest.main()
