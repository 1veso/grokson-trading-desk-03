"""Bar clock (5m scan loop vs 15m strategy bars), fresh-signal gate, long-only defaults, slippage in tax CSV."""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

import controls
import feeds
import tax
from agents.monitor import MonitorAgent
from agents.scout import ScoutAgent
from db import DeskDB, load_settings
from governor import RiskGovernor, group_for_symbol

M5, M15 = 300_000, 900_000
ENTRY, RISK = 100.0, 2.0


class TestBarClock(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "clock.db")
        self.db.init_schema()
        self.db.set_meta("paper_equity", "10000.000000")
        self.settings = load_settings(DESK_ROOT / "settings.yaml")
        self.settings["perp_exit"] = dict(self.settings["perp_exit"], perp_stop_slippage_bp=0.0)
        self.gov = RiskGovernor(self.db, self.settings, kill_file=Path(self.tmp.name) / "KILL")
        self._p = mock.patch.object(feeds, "jupiter_sell_price", return_value=None)
        self._p.start()
        # opened 3s after a 15m bar boundary, like a real entry on the first scan after close
        self.t0 = (int(time.time() * 1000) // M15) * M15 - 20 * M15
        self.opened_s = (self.t0 + 3_000) / 1000.0

    def tearDown(self) -> None:
        self._p.stop()
        self.tmp.cleanup()

    def _open(self, pid="p1", sym="CLK-PERP", max_bars=24):
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO positions (id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                    entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct,
                    bars_held, max_bars, rule_hash, status, fees_usd, slippage_usd)
                   VALUES (?, ?, ?, 'perp', 'hyperliquid', ?, ?, 'LONG', ?, ?, ?, ?, 10.0, 1000.0, 20.0, 0.015, 0, ?, 't', 'OPEN', 0.45, 0.0)""",
                (pid, f"t-{pid}", self.opened_s, sym, group_for_symbol(sym, "perp"), ENTRY, ENTRY - RISK, ENTRY + 2 * RISK, RISK, max_bars),
            )
        return MonitorAgent(self.db, self.gov, self.settings)

    @staticmethod
    def _bar(t, tf, h=100.3, l=99.9, c=100.1):
        return {"t": t, "T": t + tf - 1, "o": 100.0, "h": h, "l": l, "c": c}

    def _cycle(self, mon, sym, k):
        """One 5m scan cycle k (k=1 is +5m after open): stop pass on the 5m sub-bar, clock pass on last closed 15m bar."""
        evts = mon.check_bar(sym, self._bar(self.t0 + (k - 1) * M5, M5), bar_clock=True, count_bar=False)
        last_closed_15 = self.t0 + ((k * M5) // M15 - 1) * M15
        if last_closed_15 >= self.t0:
            evts += mon.check_bar(sym, self._bar(last_closed_15, M15), bar_clock=True, count_bar=True, accrue_funding=False)
        return evts

    def test_legacy_clock_bug_reproduced(self):
        """Old run loop: one check_bar per 5m cycle => a flat trade hits the 24-bar time stop after 2h, not 6h."""
        mon = self._open()
        exits = []
        for k in range(1, 30):
            exits = mon.check_bar("CLK-PERP", self._bar(self.t0, M15))
            if exits:
                break
        self.assertEqual(exits[0]["exit_reason"], "TIME_12")
        self.assertEqual(k, 24)  # 24 cycles x 5m = 120 minutes

    def test_time_stop_follows_real_15m_bars(self):
        mon = self._open()
        exit_cycle = None
        for k in range(1, 80):
            evts = self._cycle(mon, "CLK-PERP", k)
            if evts:
                exit_cycle = k
                self.assertEqual(evts[0]["exit_reason"], "TIME_12")
                break
        self.assertEqual(exit_cycle, 72)  # 72 x 5m = 6h = 24 x 15m bars

    def test_bars_held_restart_proof_and_no_double_count(self):
        mon = self._open()
        for k in range(1, 13):  # 60 minutes
            self._cycle(mon, "CLK-PERP", k)
        self.assertEqual(int(mon.active_positions["p1"]["bars_held"]), 4)
        mon2 = MonitorAgent(self.db, self.gov, self.settings)  # restart
        self._cycle(mon2, "CLK-PERP", 12)  # same cycle replayed after restart
        self.assertEqual(int(mon2.active_positions["p1"]["bars_held"]), 4)

    def test_stop_pass_sees_every_5m_window_once(self):
        mon = self._open()
        self._cycle(mon, "CLK-PERP", 1)
        # a dip to the stop inside the LAST 5m of a 15m bar is caught (old loop never looked at that window)
        evts = mon.check_bar("CLK-PERP", self._bar(self.t0 + 2 * M5, M5, l=ENTRY - RISK - 0.01), bar_clock=True, count_bar=False)
        self.assertEqual(evts[0]["exit_reason"], "STOP")

    def test_same_sub_bar_not_applied_twice(self):
        mon = self._open()
        sb = self._bar(self.t0, M5, h=ENTRY + 1.5 * RISK, l=99.9)
        mon.check_bar("CLK-PERP", sb, bar_clock=True, count_bar=False)
        stop_after = float(mon.active_positions["p1"]["stop_price"])
        self.assertEqual(mon.check_bar("CLK-PERP", sb, bar_clock=True, count_bar=False), [])
        self.assertEqual(float(mon.active_positions["p1"]["stop_price"]), stop_after)


class TestFreshSignalAndDefaults(unittest.TestCase):
    def _bars(self, signal_close_age_s):
        now_ms = int(time.time() * 1000)
        end = now_ms - int(signal_close_age_s * 1000)
        bars = []
        for i in range(40, 0, -1):
            T = end - (i - 1) * M15
            bars.append({"t": T - M15 + 1, "T": T, "o": 100.0, "h": 100.5, "l": 99.5, "c": 100.0, "v": 100.0})
        bars[-1].update({"o": 100.0, "h": 102.05, "l": 99.95, "c": 102.0, "v": 500.0})
        return bars

    def test_fresh_gate_blocks_rescans_of_same_bar(self):
        s = load_settings(DESK_ROOT / "settings.yaml")
        self.assertTrue(s["optional_entry_filters"]["use_perp_fresh_signal_only"])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = DeskDB(Path(tmp.name) / "scout.db")
        db.init_schema()
        scout = ScoutAgent(db, s)
        stale = scout.evaluate_bars("FRESH-PERP", self._bars(305), lane="perp", vol_24h_usd=1e9)
        self.assertTrue(str(stale.get("first_fail") or "").startswith("stale_signal_bar"), stale.get("first_fail"))
        fresh = scout.evaluate_bars("FRESH-PERP", self._bars(5), lane="perp", vol_24h_usd=1e9)
        self.assertFalse(str(fresh.get("first_fail") or "").startswith("stale_signal_bar"))

    def test_signal_age_window_is_180s(self):
        s = load_settings(DESK_ROOT / "settings.yaml")
        self.assertEqual(float(s["scout"]["perp_max_signal_age_s"]), 180.0)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        db = DeskDB(Path(tmp.name) / "scout180.db")
        db.init_schema()
        scout = ScoutAgent(db, s)
        ok = scout.evaluate_bars("FRESH-PERP", self._bars(120), lane="perp", vol_24h_usd=1e9)
        self.assertFalse(str(ok.get("first_fail") or "").startswith("stale_signal_bar"), ok.get("first_fail"))
        late = scout.evaluate_bars("FRESH-PERP", self._bars(305), lane="perp", vol_24h_usd=1e9)
        self.assertTrue(str(late.get("first_fail") or "").startswith("stale_signal_bar"), late.get("first_fail"))

    def test_yaml_defaults_are_long_only(self):
        s = load_settings(DESK_ROOT / "settings.yaml")
        self.assertFalse(s["scout"]["perp_allow_shorts"])
        self.assertEqual(controls.detect_active_preset(s), "g1_long_only")

    def test_tax_csv_has_slippage_column(self):
        self.assertIn("slippage_usd", tax.CSV_COLUMNS)
        self.assertLess(tax.CSV_COLUMNS.index("funding_usd"), tax.CSV_COLUMNS.index("slippage_usd"))
        self.assertLess(tax.CSV_COLUMNS.index("slippage_usd"), tax.CSV_COLUMNS.index("net_pnl_usd"))


if __name__ == "__main__":
    unittest.main()
