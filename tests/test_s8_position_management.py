"""Unit tests for the S8 Position-Management Upgrade, 3/6 Perp Caps, and HUD Strategy Controls."""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

import controls
import feeds
import server
from agents.monitor import MonitorAgent
from db import DeskDB, apply_strategy_overrides, load_settings
from governor import RiskGovernor, group_for_symbol

ENTRY, RISK = 100.0, 2.0


def _make_ticket(tid: str, symbol: str, side: str = "LONG", risk_pct: float = 0.015) -> dict:
    return {
        "id": tid,
        "lane": "perp",
        "symbol": symbol,
        "group_name": group_for_symbol(symbol, "perp"),
        "side": side,
        "trigger_price": 100.0,
        "worst_entry": 100.2,
        "stop_price": 98.0 if side == "LONG" else 102.0,
        "target_price": 104.0 if side == "LONG" else 96.0,
        "r_unit": 2.0,
        "qty": 1.0,
        "notional_usd": 100.0,
        "risk_usd": round(10000.0 * risk_pct, 4),
        "risk_pct": risk_pct,
        "cost_bp": 10.0,
        "rule_hash": "test-s8",
        "expiry_bar_ts": int(time.time() * 1000) + 300_000,
    }


class TestS8PositionManagement(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "s8_test.db"
        self.kill_file = Path(self.tmp.name) / "KILL"
        self.db = DeskDB(self.db_path)
        self.db.init_schema()
        self.db.set_meta("paper_equity", "10000.000000")
        self.settings = load_settings(DESK_ROOT / "settings.yaml")
        self.settings["perp_exit"] = dict(self.settings["perp_exit"])
        self.settings["perp_exit"]["perp_stop_slippage_bp"] = 0.0
        self.settings["perp_exit"]["use_extended_5m_time_stop"] = False
        self.settings["perp_exit"]["use_fee_covered_breakeven"] = False
        self.settings["perp_exit"]["scale_out_enabled"] = False  # stop/BE rules tested in isolation; scale-out has its own tests
        self.gov = RiskGovernor(self.db, self.settings, kill_file=self.kill_file)
        self._jup_patch = mock.patch.object(feeds, "jupiter_sell_price", return_value=None)
        self._jup_patch.start()

    def tearDown(self) -> None:
        self._jup_patch.stop()
        self.tmp.cleanup()

    def _open_perp(self, pid: str, side: str = "LONG", symbol: str = "BTC-PERP", bars_held: int = 0, max_bars: int = 24):
        sgn = -1.0 if side == "SHORT" else 1.0
        stop = ENTRY - sgn * RISK
        target = ENTRY + sgn * 2.0 * RISK
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO positions (
                    id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                    entry_price, stop_price, target_price, r_unit, qty, notional_usd,
                    risk_usd, risk_pct, bars_held, max_bars, rule_hash, status, fees_usd, slippage_usd
                ) VALUES (?, ?, ?, 'perp', 'hyperliquid', ?, ?, ?, ?, ?, ?, ?, 10.0, 1000.0, 20.0, 0.015, ?, ?, 's8', 'OPEN', 0.45, 0.0)""",
                (
                    pid, f"t-{pid}", time.time(), symbol, group_for_symbol(symbol, "perp"),
                    side, ENTRY, stop, target, RISK, bars_held, max_bars,
                ),
            )
        mon = MonitorAgent(self.db, self.gov, self.settings)
        return mon, mon.active_positions[pid]

    @staticmethod
    def _px(side: str, r: float) -> float:
        return ENTRY + (-1.0 if side == "SHORT" else 1.0) * r * RISK

    def _bar(self, side: str, fav_r: float, adv_r: float = 0.0, close_r: float | None = None) -> dict:
        a = self._px(side, adv_r)
        f = self._px(side, fav_r)
        c = self._px(side, fav_r if close_r is None else close_r)
        return {"h": max(a, f, c), "l": min(a, f, c), "c": c}

    @staticmethod
    def _stop_r(side: str, pos: dict) -> float:
        return (-1.0 if side == "SHORT" else 1.0) * (float(pos["stop_price"]) - ENTRY) / RISK

    def test_1_settings_yaml_s8_defaults(self) -> None:
        s = load_settings(DESK_ROOT / "settings.yaml")
        self.assertEqual(str(s["mode"]).upper(), "PAPER")
        self.assertEqual(int(s["max_same_side_perps"]), 3)
        self.assertEqual(int(s["open_positions_max_by_lane"]["perp"]), 6)
        self.assertEqual(int(s["open_positions_max_by_lane"]["meme"]), 8)
        self.assertEqual(int(s["exits"]["time_bars"]), 24)

        pe = s["perp_exit"]
        self.assertAlmostEqual(float(pe["partial_fraction"]), 0.0, places=6)
        self.assertFalse(bool(pe["use_midway_risk_reduction"]))
        self.assertAlmostEqual(float(pe["breakeven_r"]), 1.25, places=6)
        self.assertAlmostEqual(float(pe["breakeven_offset_r"]), 0.10, places=6)
        self.assertAlmostEqual(float(pe["trail_activation_r"]), 1.5, places=6)
        self.assertAlmostEqual(float(pe["early_trail_r"]), 0.60, places=6)
        self.assertAlmostEqual(float(pe["runner_trail_r"]), 0.50, places=6)
        self.assertAlmostEqual(float(pe["tight_trail_r"]), 3.0, places=6)
        self.assertAlmostEqual(float(pe["tight_trail_distance_r"]), 0.35, places=6)
        self.assertTrue(bool(pe["profit_aware_time_exit"]))
        self.assertAlmostEqual(float(pe["time_exit_max_r"]), 0.35, places=6)
        self.assertFalse(bool(pe["use_failed_breakout_exit"]))
        self.assertFalse(bool(pe["use_early_stall_exit"]))

    def test_2_zero_partial_skips_partial_tp_at_2r(self) -> None:
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side):
                pid = f"nopart-{side}"
                sym = f"NP-{side}-PERP"
                mon, pos = self._open_perp(pid, side=side, symbol=sym)
                evts = mon.check_bar(sym, self._bar(side, 2.2, adv_r=0.1))
                self.assertEqual(evts, [])
                self.assertAlmostEqual(float(pos["qty"]), 10.0, places=9)
                self.assertEqual(int(pos["partial_taken"]), 0)
                self.assertEqual(int(pos["trailing_active"]), 1)
                # Runner trail at >= 2.0R is 0.50R behind peak (2.2 - 0.5 = 1.70R)
                self.assertAlmostEqual(self._stop_r(side, pos), 1.70, places=6)
                with self.db.connect() as conn:
                    part_rows = conn.execute("SELECT COUNT(*) FROM positions WHERE id LIKE ?", (f"{pid}-P%",)).fetchone()[0]
                    tax_rows = conn.execute("SELECT COUNT(*) FROM tax_ledger WHERE position_id LIKE ?", (f"{pid}%",)).fetchone()[0]
                self.assertEqual(part_rows, 0)
                self.assertEqual(tax_rows, 0)

    def test_3_breakeven_at_1_25r_only_and_midway_off(self) -> None:
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side):
                pid = f"be-{side}"
                sym = f"BE-{side}-PERP"
                mon, pos = self._open_perp(pid, side=side, symbol=sym)
                # +0.70R: midway is OFF, BE is 1.25R -> stop stays at -1.0R
                self.assertEqual(mon.check_bar(sym, self._bar(side, 0.70, adv_r=0.0)), [])
                self.assertAlmostEqual(self._stop_r(side, pos), -1.0, places=6)
                # +1.00R: still below 1.25R -> stop stays at -1.0R
                self.assertEqual(mon.check_bar(sym, self._bar(side, 1.00, adv_r=0.0)), [])
                self.assertAlmostEqual(self._stop_r(side, pos), -1.0, places=6)
                # +1.25R: ratchets to entry +/- 0.10R, trailing still OFF (< 1.5R)
                self.assertEqual(mon.check_bar(sym, self._bar(side, 1.25, adv_r=0.0)), [])
                self.assertAlmostEqual(self._stop_r(side, pos), 0.10, places=6)
                self.assertEqual(int(pos["trailing_active"]), 0)
                # +1.50R: early trail activates at 0.60R behind peak (1.50 - 0.60 = 0.90R)
                self.assertEqual(mon.check_bar(sym, self._bar(side, 1.50, adv_r=0.2)), [])
                self.assertEqual(int(pos["trailing_active"]), 1)
                self.assertAlmostEqual(self._stop_r(side, pos), 0.90, places=6)

    def test_4_profit_aware_time_exit_at_24_bars(self) -> None:
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side, case="flat_closes"):
                sym = f"TF-{side}-PERP"
                mon, _ = self._open_perp(f"tflat-{side}", side=side, symbol=sym, bars_held=23, max_bars=24)
                evts = mon.check_bar(sym, self._bar(side, fav_r=0.20, adv_r=-0.10, close_r=0.10))
                self.assertEqual(len(evts), 1)
                self.assertEqual(evts[0]["exit_reason"], "TIME_12")

            with self.subTest(side=side, case="winner_0_60r_stays_open"):
                pid = f"twin-{side}"
                sym = f"TW-{side}-PERP"
                mon, _ = self._open_perp(pid, side=side, symbol=sym, bars_held=23, max_bars=24)
                evts = mon.check_bar(sym, self._bar(side, fav_r=0.70, adv_r=0.10, close_r=0.60))
                self.assertEqual(evts, [])
                self.assertIn(pid, mon.active_positions)
                self.assertEqual(int(mon.active_positions[pid]["bars_held"]), 24)

            with self.subTest(side=side, case="trailing_stays_open"):
                pid = f"ttrail-{side}"
                sym = f"TT-{side}-PERP"
                mon, _ = self._open_perp(pid, side=side, symbol=sym, bars_held=22, max_bars=24)
                # Bar 23: reaches +1.6R -> trailing activates
                self.assertEqual(mon.check_bar(sym, self._bar(side, fav_r=1.60, adv_r=0.20, close_r=1.40)), [])
                # Bar 24: stays above trail stop (1.0R) -> remains open
                self.assertEqual(mon.check_bar(sym, self._bar(side, fav_r=1.50, adv_r=1.10, close_r=1.20)), [])
                self.assertIn(pid, mon.active_positions)

    def test_5_max_same_side_perps_3_and_lane_max_6(self) -> None:
        # 3 LONG perps allowed
        for i, sym in enumerate(["BTC-PERP", "ETH-PERP", "AVAX-PERP"]):
            self.assertIsNone(self.gov.can_open_symbol(sym, "perp", "LONG"))
            d = self.gov.reserve_ticket(_make_ticket(f"tl{i}", sym, "LONG"))
            self.assertTrue(d.approved, d.reason)

        # 4th LONG blocked by both can_open_symbol and atomic reserve_ticket
        pre = self.gov.can_open_symbol("LINK-PERP", "perp", "LONG")
        self.assertIsNotNone(pre)
        self.assertTrue(pre.startswith("max_same_side_perps:LONG"))
        d4 = self.gov.reserve_ticket(_make_ticket("tl3", "LINK-PERP", "LONG"))
        self.assertFalse(d4.approved)
        self.assertTrue(str(d4.failing_metric).startswith("max_same_side_perps"))

        # 3 SHORT perps still allowed (total 6 perps)
        for i, sym in enumerate(["DOGE-PERP", "XRP-PERP", "SUI-PERP"]):
            self.assertIsNone(self.gov.can_open_symbol(sym, "perp", "SHORT"))
            d = self.gov.reserve_ticket(_make_ticket(f"ts{i}", sym, "SHORT"))
            self.assertTrue(d.approved, d.reason)

        # 4th SHORT / 7th perp blocked
        d7 = self.gov.reserve_ticket(_make_ticket("ts3", "INJ-PERP", "SHORT"))
        self.assertFalse(d7.approved)

    def test_6_profit_aware_toggle_via_http_and_hud_js_syntax(self) -> None:
        # Verify profit_aware_time_exit live toggle over HTTP
        orig_db_path = server.DB_PATH
        try:
            server.DB_PATH = self.db_path
            httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DeskHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/control/strategy",
                    data=json.dumps({"toggles": {"profit_aware_time_exit": False}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertEqual(body["active_preset"], "custom")
                self.assertFalse(body["strategy_config"]["profit_aware_time_exit"])

                # Apply in-place overlay check
                live_s = load_settings(DESK_ROOT / "settings.yaml")
                apply_strategy_overrides(live_s, self.db, base_settings=load_settings(DESK_ROOT / "settings.yaml"))
                self.assertFalse(live_s["perp_exit"]["profit_aware_time_exit"])

                # Re-activate g1_hybrid S8 preset
                req2 = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/control/strategy",
                    data=json.dumps({"preset": "g1_hybrid"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req2, timeout=5) as resp2:
                    body2 = json.loads(resp2.read().decode("utf-8"))
                self.assertTrue(body2["ok"])
                self.assertEqual(body2["active_preset"], "g1_hybrid")
                self.assertTrue(body2["strategy_config"]["profit_aware_time_exit"])
                self.assertFalse(body2["strategy_config"]["use_midway_risk_reduction"])
                self.assertEqual(body2["strategy_config"]["max_same_side_perps"], 3)
                self.assertEqual(body2["strategy_config"]["max_open_perps"], 6)
            finally:
                httpd.shutdown()
                httpd.server_close()
        finally:
            server.DB_PATH = orig_db_path

        # Verify HUD HTML contains S8 toggle + 3/6 caps and JS parses cleanly with node --check
        html_text = (DESK_ROOT / "static" / "index.html").read_text(encoding="utf-8")
        self.assertIn("profit_aware_time_exit", html_text)
        self.assertIn("Profit-Aware Time Stop (24b, <+0.35R)", html_text)
        self.assertIn("same-side /", html_text)
        scripts = re.findall(r"<script(?:s+[^>]*)?>(.*?)</script>", html_text, flags=re.S | re.I)
        inline_js = "\n".join(s for s in scripts if s.strip())
        self.assertTrue(len(inline_js) > 1000)
        js_path = Path(self.tmp.name) / "hud_check.js"
        js_path.write_text(inline_js, encoding="utf-8")
        proc = subprocess.run(["node", "--check", str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, f"node --check failed: {proc.stderr}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
