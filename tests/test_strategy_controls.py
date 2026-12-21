"""Tests for live HUD strategy presets, toggle switches, perp_allow_shorts, and safety locks."""
from __future__ import annotations

import json
import re
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import controls
import server
from agents.scout import ScoutAgent
from db import (
    DESK_ROOT,
    DeskDB,
    SETTINGS_PATH,
    STRATEGY_OVERRIDES_META_KEY,
    apply_strategy_overrides,
    get_strategy_overrides,
    load_settings,
)


def _make_bars_long_breakout(n: int = 25) -> list[dict]:
    now_ms = int(time.time() * 1000) - 5_000
    bars = []
    px = 100.0
    for i in range(n - 1):
        t = now_ms - (n - i) * 900_000
        # Gentle trending bars to keep ADX > 18 and prior highs below 105
        o = px
        c = px + 0.15
        h = c + 0.10
        l = o - 0.10
        bars.append({"t": t, "T": t + 900_000, "o": o, "h": h, "l": l, "c": c, "v": 1000.0})
        px = c
    # Final closed bar: clean strong LONG breakout above all prior highs with high volume & tiny upper wick
    t_last = now_ms - 900_000
    high_prev = max(b["h"] for b in bars)
    bars.append({
        "t": t_last,
        "T": now_ms,
        "o": high_prev - 0.2,
        "h": high_prev + 2.0,
        "l": high_prev - 0.3,
        "c": high_prev + 1.9,
        "v": 2500.0,
    })
    return bars


def _make_bars_short_pullback(n: int = 25) -> list[dict]:
    now_ms = int(time.time() * 1000) - 5_000
    bars = []
    px = 120.0
    for i in range(n - 1):
        t = now_ms - (n - i) * 900_000
        o = px
        c = px - 0.4
        h = o + 0.15
        l = c - 0.15
        bars.append({"t": t, "T": t + 900_000, "o": o, "h": h, "l": l, "c": c, "v": 1000.0})
        px = c
    # Final closed bar: bounces up to touch EMA20 (which is above recent closes), then rejects bearishly below prev low
    prev = bars[-1]
    t_last = now_ms - 900_000
    bars.append({
        "t": t_last,
        "T": now_ms,
        "o": prev["c"] + 2.5,
        "h": prev["c"] + 3.5,
        "l": prev["l"] - 1.0,
        "c": prev["l"] - 0.8,
        "v": 2000.0,
    })
    return bars


class TestStrategyControls(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self.db_path = self.tmp_dir / "test_desk.db"
        self.db = DeskDB(self.db_path)
        self.settings_before = SETTINGS_PATH.read_text(encoding="utf-8")

    def tearDown(self) -> None:
        # Guarantee settings.yaml was never modified by any control call
        self.assertEqual(SETTINGS_PATH.read_text(encoding="utf-8"), self.settings_before)
        self._tmp.cleanup()

    def test_presets_custom_detection_and_reset(self) -> None:
        # Default settings.yaml matches g1_long_only (long breakouts only)
        base = load_settings()
        self.assertEqual(controls.detect_active_preset(base), "g1_long_only")

        # Activate g1_long_only
        code, res = controls.handle_control_strategy(self.db, {"preset": "g1_long_only"})
        self.assertEqual(code, 200)
        self.assertTrue(res["ok"])
        self.assertEqual(res["active_preset"], "g1_long_only")
        self.assertFalse(res["strategy_config"]["perp_allow_shorts"])
        self.assertTrue(res["strategy_config"]["use_btc_htf_trend_gate"])

        # Activate baseline_10spec
        code, res = controls.handle_control_strategy(self.db, {"preset": "baseline_10spec"})
        self.assertEqual(code, 200)
        self.assertEqual(res["active_preset"], "baseline_10spec")
        self.assertTrue(res["strategy_config"]["perp_allow_shorts"])
        self.assertFalse(res["strategy_config"]["perp_htf_trend_filter"])
        self.assertFalse(res["strategy_config"]["use_btc_htf_trend_gate"])
        self.assertFalse(res["strategy_config"]["use_perp_adx_chop_filter"])
        self.assertFalse(res["strategy_config"]["use_perp_anti_wick_filter"])

        # Manually tweak one toggle -> active_preset becomes "custom"
        code, res = controls.handle_control_strategy(self.db, {"toggles": {"use_early_stall_exit": True}})
        self.assertEqual(code, 200)
        self.assertEqual(res["active_preset"], "custom")
        self.assertTrue(res["strategy_config"]["use_early_stall_exit"])

        # Reset to defaults -> clears DB overrides and returns to g1_long_only (shorts stay OFF)
        code, res = controls.handle_control_strategy(self.db, {"reset": True})
        self.assertEqual(code, 200)
        self.assertEqual(res["active_preset"], "g1_long_only")
        self.assertFalse(res["strategy_config"]["perp_allow_shorts"])
        self.assertEqual(get_strategy_overrides(self.db), {})
        self.assertFalse(res["strategy_config"]["use_early_stall_exit"])

    def test_in_place_override_overlay_updates_scout_references(self) -> None:
        settings = load_settings()
        scout = ScoutAgent(self.db, settings)
        self.assertFalse(scout.cfg.get("perp_allow_shorts", True))
        self.assertEqual(scout.cfg["perp_timeframe"], "5m")

        # Persist toggles in DB meta
        code, res = controls.handle_control_strategy(
            self.db,
            {"toggles": {"perp_allow_shorts": True, "perp_timeframe": "15m", "use_midway_risk_reduction": True, "profit_aware_time_exit": False}},
        )
        self.assertEqual(code, 200)
        self.assertEqual(res["active_preset"], "custom")

        # Apply overrides in-place on live settings
        apply_strategy_overrides(settings, self.db, base_settings=load_settings())
        self.assertTrue(scout.cfg["perp_allow_shorts"])
        self.assertEqual(scout.cfg["perp_timeframe"], "15m")
        self.assertTrue(settings["perp_exit"]["use_midway_risk_reduction"])
        self.assertFalse(settings["perp_exit"]["profit_aware_time_exit"])

        # Reset in DB and re-apply with base_settings -> reverts in-place to S8 defaults
        controls.handle_control_strategy(self.db, {"reset": True})
        apply_strategy_overrides(settings, self.db, base_settings=load_settings())
        self.assertFalse(scout.cfg["perp_allow_shorts"])
        self.assertEqual(scout.cfg["perp_timeframe"], "5m")
        self.assertFalse(settings["perp_exit"]["use_midway_risk_reduction"])
        self.assertTrue(settings["perp_exit"]["profit_aware_time_exit"])

    def test_perp_timeframe_round_trip_5m_15m(self) -> None:
        base = load_settings()
        self.assertEqual(base["scout"]["perp_timeframe"], "5m")
        self.assertEqual(controls.detect_active_preset(base), "g1_long_only")
        for pid in ("g1_hybrid", "g1_long_only", "baseline_10spec"):
            self.assertEqual(controls.STRATEGY_PRESETS[pid]["scout"]["perp_timeframe"] if "scout" in controls.STRATEGY_PRESETS[pid] else controls.STRATEGY_PRESETS[pid]["settings"]["perp_timeframe"], "5m")
        code, res = controls.handle_control_strategy(self.db, {"toggles": {"perp_timeframe": "15m"}})
        self.assertEqual(code, 200)
        self.assertEqual(res["strategy_config"]["perp_timeframe"], "15m")
        code, res = controls.handle_control_strategy(self.db, {"toggles": {"perp_timeframe": "5m"}})
        self.assertEqual(code, 200)
        self.assertEqual(res["strategy_config"]["perp_timeframe"], "5m")
        self.assertEqual(res["active_preset"], "g1_long_only")
        code, res = controls.handle_control_strategy(self.db, {"toggles": {"perp_timeframe": "3m"}})
        self.assertNotEqual(code, 200)

    def test_perp_allow_shorts_false_blocks_shorts_but_allows_longs(self) -> None:
        settings = load_settings()
        settings["scout"]["perp_allow_shorts"] = False
        # Simplify entry filters for deterministic unit test focus
        settings["optional_entry_filters"]["perp_htf_trend_filter"] = False
        settings["optional_entry_filters"]["use_btc_htf_trend_gate"] = False
        settings["optional_entry_filters"]["use_perp_adx_chop_filter"] = False
        settings["optional_entry_filters"]["use_perp_anti_wick_filter"] = False

        scout = ScoutAgent(self.db, settings)

        # SHORT pullback should be blocked with shorts_disabled
        short_bars = _make_bars_short_pullback()
        short_sig = scout.evaluate_bars(
            symbol="SOL",
            bars=short_bars,
            lane="perp",
            spread_bp=2.0,
            vol_24h_usd=50_000_000.0,
            depth_ratio=2.0,
            quote_age_s=1.0,
        )
        self.assertFalse(short_sig["passed"])
        self.assertEqual(short_sig["side"], "SHORT")
        self.assertEqual(short_sig["first_fail"], "shorts_disabled")

        # LONG breakout should still PASS
        long_bars = _make_bars_long_breakout()
        long_sig = scout.evaluate_bars(
            symbol="SOL",
            bars=long_bars,
            lane="perp",
            spread_bp=2.0,
            vol_24h_usd=50_000_000.0,
            depth_ratio=2.0,
            quote_age_s=1.0,
        )
        self.assertTrue(long_sig["passed"], f"Expected LONG breakout to pass, got {long_sig.get('first_fail')}")
        self.assertEqual(long_sig["side"], "LONG")

    def test_rejects_forbidden_safety_keys_and_invalid_values(self) -> None:
        for forbidden in ("mode", "use_rugcheck_no_danger", "use_token2022_extension_filter", "pause_at_daily_loss"):
            code, res = controls.handle_control_strategy(self.db, {"toggles": {forbidden: False}})
            self.assertEqual(code, 403, f"Expected 403 for {forbidden}, got {code}: {res}")
            self.assertFalse(res["ok"])

            # Also rejected if passed at top level
            code_top, res_top = controls.handle_control_strategy(self.db, {forbidden: "LIVE"})
            self.assertEqual(code_top, 403)
            self.assertFalse(res_top["ok"])

        # Unknown key -> 400
        code, res = controls.handle_control_strategy(self.db, {"toggles": {"not_a_real_toggle": True}})
        self.assertEqual(code, 400)
        self.assertFalse(res["ok"])

        # Invalid timeframe -> 400
        code, res = controls.handle_control_strategy(self.db, {"toggles": {"perp_timeframe": "1m"}})
        self.assertEqual(code, 400)
        self.assertFalse(res["ok"])

        # Non-boolean for bool toggle -> 400
        code, res = controls.handle_control_strategy(self.db, {"toggles": {"perp_allow_shorts": "false"}})
        self.assertEqual(code, 400)
        self.assertFalse(res["ok"])

        # Unknown preset -> 400
        code, res = controls.handle_control_strategy(self.db, {"preset": "yolo_100x"})
        self.assertEqual(code, 400)
        self.assertFalse(res["ok"])

    def test_http_strategy_endpoint_audit_log_and_state(self) -> None:
        with patch.object(server, "DB_PATH", self.db_path):
            httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.DeskHandler)
            port = httpd.server_address[1]
            t = threading.Thread(target=httpd.serve_forever, daemon=True)
            t.start()
            try:
                # POST preset
                req = Request(
                    f"http://127.0.0.1:{port}/api/control/strategy",
                    data=json.dumps({"preset": "g1_long_only"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urlopen(req, timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    body = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(body["ok"])
                self.assertEqual(body["active_preset"], "g1_long_only")
                self.assertFalse(body["strategy_config"]["perp_allow_shorts"])

                # Verify STRATEGY_UPDATED event logged in DB
                with self.db.connect() as conn:
                    ev = conn.execute(
                        "SELECT event_type, message FROM events WHERE event_type = 'STRATEGY_UPDATED' ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                self.assertIsNotNone(ev)
                self.assertIn("g1_long_only", ev["message"])

                # Verify GET /api/state exposes updated strategy_config and strategy_presets
                with urlopen(f"http://127.0.0.1:{port}/api/state", timeout=5) as resp:
                    self.assertEqual(resp.status, 200)
                    state = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(state["strategy_config"]["active_preset"], "g1_long_only")
                self.assertFalse(state["strategy_config"]["perp_allow_shorts"])
                self.assertEqual(len(state["strategy_presets"]), 3)

                # Verify forbidden key returns HTTP 403
                bad_req = Request(
                    f"http://127.0.0.1:{port}/api/control/strategy",
                    data=json.dumps({"toggles": {"use_rugcheck_no_danger": False}}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as ctx:
                    urlopen(bad_req, timeout=5)
                self.assertEqual(ctx.exception.code, 403)
            finally:
                httpd.shutdown()
                httpd.server_close()

    def test_index_html_js_syntax_and_strategy_controls_smoke(self) -> None:
        html_path = DESK_ROOT / "static" / "index.html"
        html = html_path.read_text(encoding="utf-8")

        # Smoke-check required strategy control panel elements
        for token in (
            "/api/control/strategy",
            "RECOMMENDED STRATEGIES",
            "data-activate-preset",
            "data-strategy-toggle",
            "data-strategy-tf",
            "perp_allow_shorts",
            "use_short_pullback_ema",
            "perp_htf_trend_filter",
            "use_btc_htf_trend_gate",
            "use_perp_adx_chop_filter",
            "use_perp_anti_wick_filter",
            "use_midway_risk_reduction",
            "use_failed_breakout_exit",
            "use_early_stall_exit",
            "modalBtnResetStrategy",
            "LOCKED ON:",
            "STRATEGY UPDATED // APPLIES NEXT CYCLE",
        ):
            self.assertIn(token, html, f"Missing expected strategy HUD token: {token}")

        # Extract inline <script> blocks and verify syntax with node --check
        scripts = re.findall(r"<script(?:s+[^>]*)?>(.*?)</script>", html, flags=re.S | re.I)
        self.assertTrue(scripts, "No <script> blocks found in static/index.html")
        for idx, js in enumerate(scripts):
            if not js.strip():
                continue
            js_file = self.tmp_dir / f"hud_script_{idx}.js"
            js_file.write_text(js, encoding="utf-8")
            proc = subprocess.run(["node", "--check", str(js_file)], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, f"JS syntax error in script #{idx}: {proc.stderr}")


if __name__ == "__main__":
    unittest.main()
