"""Unit and HTTP integration tests for Go-Live guard, Emergency controls, and Profit Payouts.

Runs strictly against temporary SQLite DB and temporary settings.yaml; never touches production desk.db or settings.yaml.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import requests

DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

import controls
import db as db_mod
import payouts
import server
from db import DeskDB, load_settings
from governor import RiskGovernor


class TestControlsAndPayouts(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = Path(tempfile.mkdtemp(prefix="desk_test_ctrl_"))
        self.db_path = self.tmpdir / "test_desk.db"
        self.settings_path = self.tmpdir / "settings.yaml"
        self.kill_file = self.tmpdir / "KILL"
        shutil.copy2(DESK_ROOT / "settings.yaml", self.settings_path)
        self.db = DeskDB(self.db_path)
        self.settings = load_settings(self.settings_path)
        self.gov = RiskGovernor(self.db, self.settings, kill_file=self.kill_file)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _clean_env(self, overrides: dict | None = None):
        base = {
            "DESK_LIVE_ARMED": "",
            "HL_API_WALLET_PRIVATE_KEY": "",
            "SOLANA_HOT_WALLET_PRIVATE_KEY": "",
            "HL_WALLET_ADDRESS": "",
            "SOLANA_HOT_WALLET_ADDRESS": "",
            "PAYOUT_SOLANA_ADDRESS": "",
            "PAYOUT_SOL_RESERVE_SOL": "1.0",
            "PAYOUT_MIN_SOL": "0.05",
            "PAYOUT_PAPER_BASE_USD": "10000",
            "TELEGRAM_BOT_TOKEN": "",
            "TELEGRAM_CHAT_ID": "",
        }
        if overrides:
            base.update(overrides)
        return mock.patch("db._env_value", side_effect=lambda k: base.get(k, "")), mock.patch(
            "controls._env_value", side_effect=lambda k: base.get(k, "")
        ), mock.patch("payouts._env_value", side_effect=lambda k: base.get(k, ""))

    def test_go_live_blocked_when_any_gate_fails(self) -> None:
        all_keys = {
            "DESK_LIVE_ARMED": "1",
            "HL_API_WALLET_PRIVATE_KEY": "0x" + "1" * 64,
            "SOLANA_HOT_WALLET_PRIVATE_KEY": "dummy_key",
            "HL_WALLET_ADDRESS": "0x" + "a" * 40,
            "SOLANA_HOT_WALLET_ADDRESS": "11111111111111111111111111111111",
        }
        p1, p2, p3 = self._clean_env(all_keys)
        with p1, p2, p3:
            # Gate 1: clean_nights < 7
            guard = controls.build_go_live_guard(
                {"paper_nights_completed": "6"}, self.settings, 0, [], kill_file=self.kill_file
            )
            self.assertFalse(guard["all_gates_passed"])
            res = controls.handle_control_go_live(
                self.db, "LIVE", guard, settings_path=self.settings_path, send_telegram=False
            )
            self.assertFalse(res["ok"])
            self.assertEqual([g["id"] for g in res["failing_gates"]], ["clean_nights"])

            # Gate 4: active circuit breaker
            guard_cb = controls.build_go_live_guard(
                {"paper_nights_completed": "7"},
                self.settings,
                0,
                [{"id": "daily_loss", "label": "DAILY LOSS", "active": True}],
                kill_file=self.kill_file,
            )
            self.assertFalse(guard_cb["all_gates_passed"])
            res_cb = controls.handle_control_go_live(
                self.db, "LIVE", guard_cb, settings_path=self.settings_path, send_telegram=False
            )
            self.assertFalse(res_cb["ok"])
            self.assertEqual([g["id"] for g in res_cb["failing_gates"]], ["breakers_clear"])

            # Gate 5: open positions > 0
            guard_pos = controls.build_go_live_guard(
                {"paper_nights_completed": "7"}, self.settings, 1, [], kill_file=self.kill_file
            )
            self.assertFalse(guard_pos["all_gates_passed"])
            res_pos = controls.handle_control_go_live(
                self.db, "LIVE", guard_pos, settings_path=self.settings_path, send_telegram=False
            )
            self.assertFalse(res_pos["ok"])
            self.assertEqual([g["id"] for g in res_pos["failing_gates"]], ["no_open_positions"])

        # Gate 2: DESK_LIVE_ARMED missing
        no_arm = dict(all_keys, DESK_LIVE_ARMED="")
        p1, p2, p3 = self._clean_env(no_arm)
        with p1, p2, p3:
            guard_arm = controls.build_go_live_guard(
                {"paper_nights_completed": "7"}, self.settings, 0, [], kill_file=self.kill_file
            )
            self.assertFalse(guard_arm["all_gates_passed"])
            res_arm = controls.handle_control_go_live(
                self.db, "LIVE", guard_arm, settings_path=self.settings_path, send_telegram=False
            )
            self.assertFalse(res_arm["ok"])
            self.assertEqual([g["id"] for g in res_arm["failing_gates"]], ["live_armed_env"])

        # Confirm settings.yaml stayed PAPER
        self.assertEqual(load_settings(self.settings_path)["mode"], "PAPER")

    def test_go_live_requires_exact_confirm_and_all_gates(self) -> None:
        all_keys = {
            "DESK_LIVE_ARMED": "1",
            "HL_API_WALLET_PRIVATE_KEY": "0x" + "1" * 64,
            "SOLANA_HOT_WALLET_PRIVATE_KEY": "dummy_key",
            "HL_WALLET_ADDRESS": "0x" + "a" * 40,
            "SOLANA_HOT_WALLET_ADDRESS": "11111111111111111111111111111111",
        }
        p1, p2, p3 = self._clean_env(all_keys)
        with p1, p2, p3:
            guard = controls.build_go_live_guard(
                {"paper_nights_completed": "7"}, self.settings, 0, [], kill_file=self.kill_file
            )
            self.assertTrue(guard["all_gates_passed"])

            for bad in ("", "live", "YES", "LIVE "):
                res = controls.handle_control_go_live(
                    self.db, bad, guard, settings_path=self.settings_path, send_telegram=False
                )
                self.assertFalse(res["ok"])
            self.assertEqual(load_settings(self.settings_path)["mode"], "PAPER")

            ok_res = controls.handle_control_go_live(
                self.db, "LIVE", guard, settings_path=self.settings_path, send_telegram=False
            )
            self.assertTrue(ok_res["ok"])
            self.assertEqual(load_settings(self.settings_path)["mode"], "LIVE")

            # Force PAPER always works in 1 tap
            paper_res = controls.handle_control_pause(
                self.db, self.gov, "paper", settings_path=self.settings_path, send_telegram=False
            )
            self.assertTrue(paper_res["ok"])
            self.assertEqual(load_settings(self.settings_path)["mode"], "PAPER")

    def test_pause_and_resume(self) -> None:
        p1, p2, p3 = self._clean_env()
        with p1, p2, p3:
            r_pause = controls.handle_control_pause(
                self.db, self.gov, "pause", settings_path=self.settings_path, send_telegram=False
            )
            self.assertTrue(r_pause["ok"])
            self.assertTrue(self.kill_file.exists())
            self.assertEqual(self.db.get_meta("paused"), "1")

            r_resume = controls.handle_control_pause(
                self.db, self.gov, "resume", settings_path=self.settings_path, send_telegram=False
            )
            self.assertTrue(r_resume["ok"])
            self.assertFalse(self.kill_file.exists())
            self.assertEqual(self.db.get_meta("paused"), "0")

    def test_paper_payout_flow_and_validation(self) -> None:
        p1, p2, p3 = self._clean_env()
        with p1, p2, p3:
            self.db.set_meta("paper_equity", "10500.0")

            # Wrong confirmation rejected
            r_bad_conf = payouts.execute_payout(self.db, self.settings, "PAPER", 100, "payout", send_telegram=False)
            self.assertFalse(r_bad_conf["ok"])

            # Exceeds available profit ($500) rejected
            r_over = payouts.execute_payout(self.db, self.settings, "PAPER", 600, "PAYOUT", send_telegram=False)
            self.assertFalse(r_over["ok"])

            # Valid simulated payout succeeds & records in payouts table
            r_ok = payouts.execute_payout(self.db, self.settings, "PAPER", 250, "PAYOUT", send_telegram=False)
            self.assertTrue(r_ok["ok"])
            self.assertEqual(r_ok["status"], "SIMULATED")
            self.assertEqual(r_ok["destination"], "PAPER_PERSONAL_WALLET")
            self.assertAlmostEqual(r_ok["remaining_available_usd"], 250.0, places=2)

            rows = self.db.get_recent_payouts(limit=5)
            self.assertEqual(len(rows), 1)
            self.assertAlmostEqual(rows[0]["amount_usd"], 250.0, places=2)
            self.assertEqual(rows[0]["status"], "SIMULATED")

            # Second payout > remaining $250 rejected
            r_over2 = payouts.execute_payout(self.db, self.settings, "PAPER", 300, "PAYOUT", send_telegram=False)
            self.assertFalse(r_over2["ok"])

    def test_live_solana_payout_guards_and_hyperliquid_note(self) -> None:
        live_settings = dict(self.settings, mode="LIVE")

        # Missing DESK_LIVE_ARMED
        p1, p2, p3 = self._clean_env({"PAYOUT_SOLANA_ADDRESS": "11111111111111111111111111111111"})
        with p1, p2, p3:
            r1 = payouts.execute_payout(self.db, live_settings, "SOLANA", 0.2, "PAYOUT", send_telegram=False)
            self.assertFalse(r1["ok"])
            self.assertIn("DESK_LIVE_ARMED", r1["error"])

        # Armed but missing PAYOUT_SOLANA_ADDRESS
        p1, p2, p3 = self._clean_env({"DESK_LIVE_ARMED": "1", "PAYOUT_SOLANA_ADDRESS": ""})
        with p1, p2, p3:
            r2 = payouts.execute_payout(self.db, live_settings, "SOLANA", 0.2, "PAYOUT", send_telegram=False)
            self.assertFalse(r2["ok"])
            self.assertIn("PAYOUT_SOLANA_ADDRESS", r2["error"])

        # Hyperliquid returns trade-only note + URL
        p1, p2, p3 = self._clean_env()
        with p1, p2, p3:
            r_hl = payouts.execute_payout(self.db, self.settings, "HYPERLIQUID", 50, "PAYOUT", send_telegram=False)
            self.assertFalse(r_hl["ok"])
            self.assertTrue(r_hl.get("trade_only"))
            self.assertEqual(r_hl.get("hl_withdraw_url"), "https://app.hyperliquid.xyz")

    def test_http_api_blocks_destination_override_and_gates_go_live(self) -> None:
        self.db.set_meta("paper_equity", "10400.0")
        p1, p2, p3 = self._clean_env()
        with (
            p1,
            p2,
            p3,
            mock.patch.object(server, "DB_PATH", self.db_path),
            mock.patch.object(server, "KILL_FILE", self.kill_file),
            mock.patch.object(db_mod, "DEFAULT_DB_PATH", self.db_path),
            mock.patch.object(db_mod, "SETTINGS_PATH", self.settings_path),
            mock.patch.object(controls, "SETTINGS_PATH", self.settings_path),
            mock.patch.object(server, "load_settings", side_effect=lambda: load_settings(self.settings_path)),
            mock.patch.object(server, "DeskDB", side_effect=lambda *a, **kw: DeskDB(self.db_path)),
            mock.patch("payouts.send_telegram_alert", return_value=False),
            mock.patch("controls.send_telegram_alert", return_value=False),
        ):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.DeskHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                base = f"http://127.0.0.1:{port}"
                st = requests.get(f"{base}/api/state", timeout=5).json()
                self.assertIn("go_live_guard", st)
                self.assertIn("payout", st)
                self.assertEqual(st["go_live_guard"]["current_mode"], "PAPER")
                self.assertFalse(st["go_live_guard"]["all_gates_passed"])

                # Destination override MUST be rejected with 400
                r_dest = requests.post(
                    f"{base}/api/payout",
                    json={"venue": "PAPER", "amount": 100, "confirm": "PAYOUT", "destination": "AttackerWallet1111"},
                    timeout=5,
                )
                self.assertEqual(r_dest.status_code, 400)
                self.assertFalse(r_dest.json()["ok"])

                # Valid PAPER payout via HTTP works
                r_ok = requests.post(
                    f"{base}/api/payout",
                    json={"venue": "PAPER", "amount": 100, "confirm": "PAYOUT"},
                    timeout=5,
                )
                self.assertEqual(r_ok.status_code, 200)
                self.assertTrue(r_ok.json()["ok"])

                # Go-live blocked via HTTP when gates fail
                r_gl = requests.post(f"{base}/api/control/go_live", json={"confirm": "LIVE"}, timeout=5)
                self.assertEqual(r_gl.status_code, 400)
                self.assertFalse(r_gl.json()["ok"])

                # Emergency pause & resume via HTTP
                r_p = requests.post(f"{base}/api/control/pause", json={"action": "pause"}, timeout=5)
                self.assertEqual(r_p.status_code, 200)
                self.assertTrue(r_p.json()["paused"])
                r_r = requests.post(f"{base}/api/control/pause", json={"action": "resume"}, timeout=5)
                self.assertEqual(r_r.status_code, 200)
                self.assertFalse(r_r.json()["paused"])
            finally:
                httpd.shutdown()
                httpd.server_close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
