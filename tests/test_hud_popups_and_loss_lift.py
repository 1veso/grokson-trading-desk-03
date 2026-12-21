"""Tests for audited PAPER daily-loss-limit lift and HUD interactive popup modals."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib import error as urlerror, request as urlrequest

DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

import db as db_mod
from db import DeskDB, load_settings
from governor import RiskGovernor
import server as server_mod


def _sample_ticket(symbol: str = "ETH-PERP", lane: str = "perp") -> dict:
    return {
        "id": f"T-{symbol}-{int(time.time()*1000)}",
        "ts": time.time(),
        "lane": lane,
        "symbol": symbol,
        "group_name": "ETH_CHAIN",
        "side": "LONG",
        "trigger_price": 3000.0,
        "worst_entry": 3005.0,
        "stop_price": 2940.0,
        "target_price": 3120.0,
        "r_unit": 60.0,
        "qty": 0.4,
        "notional_usd": 1200.0,
        "risk_usd": 24.0,
        "risk_pct": 0.0024,
        "cost_bp": 10.0,
        "rule_hash": "test-hash",
        "expiry_bar_ts": int(time.time()) + 900,
        "payload": {},
    }


def _http_json(port: int, path: str, method: str = "GET", body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urlrequest.Request(
        f"http://127.0.0.1:{port}{path}",
        data=data,
        method=method,
        headers={"Content-Type": "application/json"} if data is not None else {},
    )
    try:
        with urlrequest.urlopen(req, timeout=5.0) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urlerror.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class TestDailyLossLiftAndHudPopups(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="desk_loss_lift_")
        self.db_path = Path(self.tmp) / "desk.db"
        self.kill_file = Path(self.tmp) / "KILL"
        self.db = DeskDB(self.db_path)
        self.db.init_schema()
        self.settings = load_settings()
        self.settings["mode"] = "PAPER"
        self.settings["paper_equity"] = 10000.0
        self.settings["pause_at_daily_loss"] = 0.01  # 1.0% = $100
        self.gov = RiskGovernor(self.db, self.settings, kill_file=self.kill_file)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_1_halt_lift_resume_and_rehalt_on_second_full_limit(self) -> None:
        # Hit 1% daily loss limit (-$105 on $10,000)
        self.gov.record_daily_pnl(-105.0)
        self.assertEqual(self.db.get_meta("breaker_daily_loss"), "1")
        self.assertEqual(self.gov.can_open_symbol("ETH-PERP", "perp"), "daily_loss_paused")
        dec_blocked = self.gov.reserve_ticket(_sample_ticket("ETH-PERP"))
        self.assertFalse(dec_blocked.approved)
        self.assertEqual(dec_blocked.failing_metric, "pause_at_daily_loss")

        # Lift with explicit ack=True in PAPER mode
        res = self.gov.lift_daily_loss(ack=True)
        self.assertTrue(res["ok"])
        self.assertTrue(res["was_halted"])
        self.assertEqual(res["daily_loss_lift_count_today"], 1)
        self.assertAlmostEqual(res["daily_loss_baseline_usd"], -105.0, places=4)
        self.assertEqual(self.db.get_meta("breaker_daily_loss"), "0")

        # Truthful daily P&L preserved; effective daily P&L reset to 0
        self.assertAlmostEqual(self.gov.get_daily_pnl(), -105.0, places=4)
        self.assertAlmostEqual(self.gov.get_effective_daily_pnl(), 0.0, places=4)

        # Trading resumes immediately
        self.assertIsNone(self.gov.can_open_symbol("SOL-PERP", "perp"))
        dec_ok = self.gov.reserve_ticket(_sample_ticket("SOL-PERP"))
        self.assertTrue(dec_ok.approved, dec_ok.reason)

        # Losing another full 1% from the new baseline (-$105 more) re-halts cleanly
        self.gov.record_daily_pnl(-105.0)
        self.assertEqual(self.db.get_meta("breaker_daily_loss"), "1")
        self.assertAlmostEqual(self.gov.get_daily_pnl(), -210.0, places=4)
        self.assertAlmostEqual(self.gov.get_effective_daily_pnl(), -105.0, places=4)
        self.assertEqual(self.gov.can_open_symbol("BTC-PERP", "perp"), "daily_loss_paused")

        # Can be lifted a second time today
        res2 = self.gov.lift_daily_loss(ack=True)
        self.assertEqual(res2["daily_loss_lift_count_today"], 2)
        self.assertAlmostEqual(res2["daily_loss_baseline_usd"], -210.0, places=4)
        self.assertEqual(self.db.get_meta("breaker_daily_loss"), "0")

    def test_2_resets_cleanly_on_new_utc_day(self) -> None:
        self.gov.record_daily_pnl(-120.0)
        self.gov.lift_daily_loss(ack=True)
        self.assertEqual(self.gov.get_daily_loss_lift_count(), 1)
        self.assertAlmostEqual(self.gov.get_daily_loss_baseline(), -120.0, places=4)

        # Simulate stale override day from yesterday
        self.db.set_meta("daily_loss_override_day", "2020-01-01")
        self.assertEqual(self.gov.get_daily_loss_lift_count(), 0)
        self.assertAlmostEqual(self.gov.get_daily_loss_baseline(), 0.0, places=4)

        # Simulate full UTC day roll
        self.db.set_meta("daily_date_utc", "2020-01-01")
        self.assertAlmostEqual(self.gov.get_daily_pnl(), 0.0, places=4)
        self.assertEqual(self.db.get_meta("breaker_daily_loss"), "0")
        self.assertEqual(self.gov.get_daily_loss_lift_count(), 0)
        self.assertEqual(self.db.get_meta("daily_loss_override_day"), "")

    def test_3_rejects_without_ack_and_in_live_mode(self) -> None:
        self.gov.record_daily_pnl(-120.0)
        with self.assertRaises(ValueError):
            self.gov.lift_daily_loss(ack=False)
        with self.assertRaises(ValueError):
            self.gov.lift_daily_loss(ack="yes")  # type: ignore[arg-type]
        self.assertEqual(self.db.get_meta("breaker_daily_loss"), "1")

        live_settings = dict(self.settings)
        live_settings["mode"] = "LIVE"
        live_gov = RiskGovernor(self.db, live_settings, kill_file=self.kill_file)
        with self.assertRaises(PermissionError):
            live_gov.lift_daily_loss(ack=True)
        self.assertEqual(self.db.get_meta("breaker_daily_loss"), "1")

    def test_4_audit_event_recorded_and_truthful_pnl_preserved(self) -> None:
        self.gov.record_daily_pnl(-110.50)
        self.gov.lift_daily_loss(ack=True)
        with self.db.connect() as conn:
            evt = conn.execute(
                "SELECT agent, level, event_type, message, payload_json FROM events "
                "WHERE event_type = 'DAILY_LOSS_LIFTED' ORDER BY id DESC LIMIT 1"
            ).fetchone()
        self.assertIsNotNone(evt)
        self.assertEqual(evt["agent"], "governor")
        self.assertEqual(evt["level"], "WARN")
        payload = json.loads(evt["payload_json"])
        self.assertEqual(payload["lift_count_today"], 1)
        self.assertAlmostEqual(payload["realized_daily_pnl_usd"], -110.50, places=2)
        self.assertAlmostEqual(payload["new_baseline_usd"], -110.50, places=2)
        self.assertEqual(payload["day_utc"], datetime.now(timezone.utc).strftime("%Y-%m-%d"))
        # Truthful daily P&L untouched
        self.assertAlmostEqual(self.gov.get_daily_pnl(), -110.50, places=4)

    def test_5_http_lift_endpoint_and_state_payload(self) -> None:
        self.gov.record_daily_pnl(-115.0)
        with (
            mock.patch.object(server_mod, "DB_PATH", self.db_path),
            mock.patch.object(db_mod, "DEFAULT_DB_PATH", self.db_path),
            mock.patch.object(server_mod, "KILL_FILE", self.kill_file),
            mock.patch.object(server_mod, "load_settings", return_value=dict(self.settings)),
            mock.patch("controls.send_telegram_alert", return_value=False),
        ):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.DeskHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                # State reflects halted status
                code, st0 = _http_json(port, "/api/state")
                self.assertEqual(code, 200)
                self.assertTrue(st0["daily_loss_halted"])
                self.assertTrue(st0["can_lift_daily_loss"])
                self.assertEqual(st0["daily_loss_lift_count_today"], 0)
                self.assertIn("strategy_config", st0)
                self.assertIn("recent_closed_trades", st0)

                # Missing ack -> 400
                code_no_ack, body_no_ack = _http_json(port, "/api/control/lift-daily-loss", "POST", {"ack": False})
                self.assertEqual(code_no_ack, 400)
                self.assertFalse(body_no_ack["ok"])

                # Valid PAPER ack -> 200
                code_ok, body_ok = _http_json(port, "/api/control/lift-daily-loss", "POST", {"ack": True})
                self.assertEqual(code_ok, 200)
                self.assertTrue(body_ok["ok"])
                self.assertEqual(body_ok["daily_loss_lift_count_today"], 1)

                # State reflects lifted status & truthful realized daily P&L
                code, st1 = _http_json(port, "/api/state")
                self.assertEqual(code, 200)
                self.assertFalse(st1["daily_loss_halted"])
                self.assertTrue(st1["daily_loss_lifted_today"])
                self.assertEqual(st1["daily_loss_lift_count_today"], 1)
                self.assertAlmostEqual(st1["realized_daily_pnl"], -115.0, places=2)
                self.assertAlmostEqual(st1["effective_daily_pnl"], 0.0, places=2)
            finally:
                httpd.shutdown()
                httpd.server_close()

        # LIVE mode -> 403
        live_settings = dict(self.settings)
        live_settings["mode"] = "LIVE"
        with (
            mock.patch.object(server_mod, "DB_PATH", self.db_path),
            mock.patch.object(db_mod, "DEFAULT_DB_PATH", self.db_path),
            mock.patch.object(server_mod, "KILL_FILE", self.kill_file),
            mock.patch.object(server_mod, "load_settings", return_value=live_settings),
            mock.patch("controls.send_telegram_alert", return_value=False),
        ):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.DeskHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                code_live, body_live = _http_json(port, "/api/control/lift-daily-loss", "POST", {"ack": True})
                self.assertEqual(code_live, 403)
                self.assertFalse(body_live["ok"])
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_6_hud_html_popups_and_js_syntax(self) -> None:
        html_path = DESK_ROOT / "static" / "index.html"
        html = html_path.read_text(encoding="utf-8")
        for token in (
            'id="hudModalBackdrop"',
            'id="dailyLossBanner"',
            'id="dailyPnlBox"',
            'id="btnStrategy"',
            'id="btnFlattenAll"',
            'id="btnClosedTrades"',
            "/api/control/lift-daily-loss",
            "function openDailyLossModal()",
            "function openPauseResumeModal(",
            "function openFlattenAllModal()",
            "function openClosePositionModal(",
            "function openPositionDetailModal(",
            "function openClosedTradeDetailModal(",
            "function openStrategyModal()",
            "liftAckCheck",
        ):
            self.assertIn(token, html, f"Missing expected HUD popup token: {token}")

        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, flags=re.S | re.I)
        self.assertGreaterEqual(len(scripts), 1)
        if shutil.which("node"):
            js_file = Path(self.tmp) / "hud_check.js"
            js_file.write_text("\n".join(scripts), encoding="utf-8")
            proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"JS syntax error: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
