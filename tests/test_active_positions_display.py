"""Regression tests for Active Positions completeness, ordering, and HUD non-clipping."""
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


def _insert_pos(
    db: DeskDB,
    pid: str,
    lane: str,
    symbol: str,
    opened_at: float,
    status: str = "OPEN",
    wallet_snap_json: str = None,
):
    with db.connect() as c:
        c.execute(
            """INSERT INTO positions (
                id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                entry_price, stop_price, target_price, r_unit, qty,
                notional_usd, risk_usd, risk_pct, bars_held, max_bars,
                rule_hash, status, fees_usd, slippage_usd, wallet_snap_json
            ) VALUES (?,?,?,?,?,?,?,'LONG',?,?,?,?,?,?,?,0.01,0,12,'h',?,0,0,?)""",
            (
                pid,
                "t-" + pid,
                opened_at,
                lane,
                "hyperliquid" if lane == "perp" else "solana",
                symbol,
                lane,
                1.0,
                0.9,
                1.2,
                0.1,
                100.0,
                100.0,
                10.0,
                status,
                wallet_snap_json,
            ),
        )


class TestActivePositionsDisplay(unittest.TestCase):
    def test_build_live_state_returns_all_active_positions_newest_first(self):
        with tempfile.TemporaryDirectory() as td:
            dbp = Path(td) / "desk.db"
            db = DeskDB(str(dbp))
            db.init_schema()
            base_ts = time.time() - 1000.0

            # Insert 12 active positions across perp & meme, including UNPRICED and malformed wallet_snap_json
            for i in range(6):
                _insert_pos(db, f"perp-{i}", "perp", f"PERP{i}", base_ts + i * 10, status="OPEN")
            for i in range(5):
                snap = "{bad json" if i == 2 else ("null" if i == 3 else '["not-a-dict"]')
                _insert_pos(
                    db,
                    f"meme-{i}",
                    "meme",
                    f"MEME{i}",
                    base_ts + 100 + i * 10,
                    status="OPEN",
                    wallet_snap_json=snap,
                )
            _insert_pos(db, "meme-unpriced", "meme", "UNP1", base_ts + 500, status="UNPRICED")
            # Closed position must NOT appear in active positions
            _insert_pos(db, "meme-closed", "meme", "DONE1", base_ts + 600, status="CLOSED")

            with mock.patch.object(server, "DB_PATH", dbp), mock.patch.object(
                server,
                "get_cached_mids",
                lambda: {"mids": {"PERP0": 1.05}, "updated_at": time.time(), "ok": True},
            ):
                st = server.build_live_state()

            positions = st["positions"]
            self.assertEqual(len(positions), 12)
            self.assertEqual(len(st["open_positions"]), 12)
            ids = [p["id"] for p in positions]
            self.assertNotIn("meme-closed", ids)
            # Newest opened position must be first so newly opened positions are never hidden below older ones
            self.assertEqual(ids[0], "meme-unpriced")
            self.assertEqual(positions[0]["status"], "UNPRICED")
            self.assertEqual(ids[-1], "perp-0")
            opened_times = [p["opened_at"] for p in positions]
            self.assertEqual(opened_times, sorted(opened_times, reverse=True))

    def test_hud_active_positions_css_and_js_no_clipping_or_slice(self):
        html_path = Path(HERE) / "static" / "index.html"
        html = html_path.read_text(encoding="utf-8")

        # 1. .pos-card must never shrink inside flex-column .pos-list
        pos_card_match = re.search(r"\.pos-card\s*\{[^}]*\}", html)
        self.assertIsNotNone(pos_card_match)
        self.assertIn("flex-shrink: 0", pos_card_match.group(0))

        # 2. Mobile breakpoint must NOT clip .pos-panel to 420px
        self.assertNotIn(".pos-panel { flex: none; min-height: 200px; max-height: 420px; }", html)
        self.assertIn(".pos-panel { flex: none; min-height: 160px; max-height: none; }", html)
        self.assertIn(".pos-list { flex: none; overflow-y: visible; }", html)

        # 3. Active positions renderer must not slice/truncate positions, must escape symbol, and preserve scrollTop
        idx = html.index('const posList = $("posList");')
        end_idx = html.index("// Circuit breakers", idx)
        snippet = html[idx:end_idx]
        self.assertNotIn(".slice(", snippet)
        self.assertIn("escAttr(p.symbol", snippet)
        self.assertIn("prevScrollTop", snippet)


if __name__ == "__main__":
    unittest.main()
