"""Tests for high-pressure live HUD telemetry backend & frontend invariants."""
import os
import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import server
from db import DeskDB


def _insert_open_pos(
    db: DeskDB,
    pid: str,
    lane: str,
    symbol: str,
    entry_price: float,
    stop_price: float,
    target_price: float,
    qty: float,
    notional_usd: float,
    risk_usd: float,
    risk_pct: float,
    opened_at: float,
):
    with db.connect() as c:
        c.execute(
            """INSERT INTO positions (
                id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                entry_price, stop_price, target_price, r_unit, qty,
                notional_usd, risk_usd, risk_pct, bars_held, max_bars,
                rule_hash, status, fees_usd, slippage_usd
            ) VALUES (?,?,?,?,?,?,?,'LONG',?,?,?,?,?,?,?,?,0,12,'h','OPEN',0,0)""",
            (
                pid,
                "t-" + pid,
                opened_at,
                lane,
                "hyperliquid" if lane == "perp" else "solana",
                symbol,
                "major" if lane == "perp" else "meme",
                entry_price,
                stop_price,
                target_price,
                abs(entry_price - stop_price),
                qty,
                notional_usd,
                risk_usd,
                risk_pct,
            ),
        )


class TestHudLiveTelemetry(unittest.TestCase):
    def test_hl_mids_ttl_is_1_5s(self):
        self.assertAlmostEqual(server.HL_MIDS_TTL_S, 1.5, places=3)

    def test_build_live_state_telemetry_and_meme_mark_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "desk.db"
            db = DeskDB(db_path)
            now = time.time()
            # Open perp position (DOGE) + open meme position sharing ticker WIF with HL mids
            _insert_open_pos(
                db, "perp-doge", "perp", "DOGE-PERP",
                entry_price=0.20, stop_price=0.19, target_price=0.22,
                qty=50000.0, notional_usd=10000.0, risk_usd=200.0, risk_pct=0.02,
                opened_at=now - 10,
            )
            _insert_open_pos(
                db, "meme-wif", "meme", "WIF",
                entry_price=0.0042, stop_price=0.0039, target_price=0.0055,
                qty=100000.0, notional_usd=420.0, risk_usd=30.0, risk_pct=0.003,
                opened_at=now - 5,
            )

            fake_mids = {
                "mids": {
                    "BTC": 95000.5,
                    "ETH": 3400.25,
                    "SOL": 210.75,
                    "HYPE": 28.4,
                    "DOGE": 0.21,
                    "WIF": 2.95,  # Must NOT bleed onto Solana meme WIF!
                },
                "updated_at": now - 0.3,
                "ok": True,
            }

            with (
                mock.patch.object(server, "DB_PATH", db_path),
                mock.patch.object(server, "get_cached_mids", return_value=fake_mids),
            ):
                st = server.build_live_state()

            self.assertIn("telemetry", st)
            tel = st["telemetry"]
            self.assertIsInstance(tel["server_ts"], int)
            self.assertGreater(tel["server_ts"], 1_700_000_000_000)
            self.assertIsInstance(tel["mids_age_ms"], int)
            self.assertGreaterEqual(tel["mids_age_ms"], 0)
            self.assertLess(tel["mids_age_ms"], 5000)
            self.assertTrue(tel["mids_ok"])
            self.assertAlmostEqual(tel["open_notional_usd"], 10420.0, places=2)
            self.assertAlmostEqual(tel["open_risk_usd"], 230.0, places=2)
            self.assertAlmostEqual(tel["open_risk_pct"], 2.3, places=2)
            self.assertGreater(tel["effective_leverage"], 0.0)
            self.assertAlmostEqual(
                tel["effective_leverage"],
                round(tel["open_notional_usd"] / st["equity"], 2),
                places=2,
            )

            # Perp tape must include majors + open perp symbol DOGE, deduped, without meme WIF
            tape_syms = [item["symbol"] for item in tel["perp_tape"]]
            self.assertEqual(tape_syms, ["BTC", "ETH", "SOL", "HYPE", "DOGE"])
            doge_tape = next(i for i in tel["perp_tape"] if i["symbol"] == "DOGE")
            self.assertAlmostEqual(doge_tape["price"], 0.21, places=6)
            self.assertTrue(doge_tape["is_open"])

            # Verify Hyperliquid mids NEVER bleed onto lane == "meme" positions
            pos_by_id = {p["id"]: p for p in st["positions"]}
            self.assertAlmostEqual(pos_by_id["perp-doge"]["mark_price"], 0.21, places=6)
            self.assertTrue(pos_by_id["perp-doge"]["mark_live"])
            self.assertIn("pct_to_stop", pos_by_id["perp-doge"])

            self.assertAlmostEqual(pos_by_id["meme-wif"]["mark_price"], 0.0042, places=6)
            self.assertFalse(pos_by_id["meme-wif"]["mark_live"])

    def test_build_live_state_telemetry_when_mids_never_fetched(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "desk.db"
            DeskDB(db_path)
            with (
                mock.patch.object(server, "DB_PATH", db_path),
                mock.patch.object(server, "get_cached_mids", return_value={"mids": {}, "updated_at": 0.0, "ok": False}),
            ):
                st = server.build_live_state()

            tel = st["telemetry"]
            self.assertIsNone(tel["mids_age_ms"])
            self.assertFalse(tel["mids_ok"])
            self.assertEqual(tel["perp_tape"], [])

    def test_static_index_html_live_telemetry_and_preserved_animations(self):
        html = (Path(HERE) / "static" / "index.html").read_text(encoding="utf-8")

        # Faster polling + visibility backoff
        self.assertIn("POLL_ACTIVE_MS = 1500", html)
        self.assertIn("POLL_HIDDEN_MS = 6000", html)
        self.assertIn("visibilitychange", html)

        # Telemetry strip + perp tape + pressure gauges
        for marker in (
            'id="telemetryStrip"',
            'id="perpTape"',
            'id="telLed"',
            'id="telNotionalVal"',
            'id="telLevVal"',
            'id="telRiskVal"',
            "renderTelemetryStrip",
        ):
            self.assertIn(marker, html)

        # Real tick flashes & tabular-nums
        for marker in (
            "tick-up",
            "tick-down",
            "prevMarks",
            "prevUpnl",
            "prevEquity",
            "prevTotalUpnl",
            "font-variant-numeric: tabular-nums",
        ):
            self.assertIn(marker, html)

        # Per-position pressure bar
        for marker in ("range-fill", "pos-stop-dist", "% TO STOP"):
            self.assertIn(marker, html)

        # Preserve mobile non-clipping bugfixes
        pos_card_match = re.search(r"\.pos-card\s*\{[^}]*\}", html)
        self.assertIsNotNone(pos_card_match)
        self.assertIn("flex-shrink: 0", pos_card_match.group(0))
        self.assertIn(".pos-panel { flex: none; min-height: 160px; max-height: none; }", html)

        # Preserve all over-the-top animations & explosions
        for fx_marker in (
            'id="bgCanvas"',
            'id="fxCanvas"',
            'id="radarCanvas"',
            "triggerExplosion",
            "triggerLaserSweep",
            "triggerStarSupernova",
        ):
            self.assertIn(fx_marker, html)


if __name__ == "__main__":
    unittest.main()
