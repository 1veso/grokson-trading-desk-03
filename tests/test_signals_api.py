"""Unit & HTTP tests for /api/signals pagination, filtering, search, and /api/state telemetry fields."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

import db as db_mod
import server as server_mod


class TestSignalsAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp_db_path = Path(cls._tmp.name) / "test_signals.db"
        cls._orig_db_path = server_mod.DB_PATH

        # Initialize schema on temp DB
        test_db = db_mod.DeskDB(cls.tmp_db_path)
        test_db.init_schema()

        now = time.time()
        rows = []
        # Insert 135 synthetic signals across meme/perp and PASS/NEAR_MISS
        for i in range(1, 136):
            is_meme = (i % 3 != 0)  # 90 meme, 45 perp
            lane = "meme" if is_meme else "perp"
            is_pass = (i % 15 == 0)  # 9 PASS (3 perp, 6 meme -> actually multiples of 15 are multiples of 3, so all 9 are perp!)
            if i in (2, 5, 8, 11):   # Add 4 meme PASS signals -> 13 PASS total (9 perp, 4 meme)
                is_pass = True
            status = "PASS" if is_pass else "NEAR_MISS"
            symbol = f"BONK{i}" if (is_meme and i % 4 == 0) else (f"MEME{i}" if is_meme else f"SOL-PERP-{i}")
            mint = f"MintAddr{i:04d}pump" if is_meme else ""
            first_fail = "" if is_pass else (
                f"low_rel_vol:0.5x<2.0x" if i % 2 == 0 else f"no_breakout:m1=0.0%"
            )
            payload = json.dumps({"trigger_tag": "[1M_FAST]", "copy_signal_wallets": 2 if i == 135 else 0})
            rows.append((
                now - (136 - i) * 5.0,
                lane,
                symbol,
                mint,
                int((now - (136 - i) * 5.0) * 1000),
                0.001 * i,
                0.001 * i,
                2.5 if is_pass else 0.8,
                5.0,
                0.9,
                1.0 if is_pass else 0.0,
                status,
                first_fail,
                payload,
            ))

        with sqlite3.connect(cls.tmp_db_path) as conn:
            conn.executemany(
                """
                INSERT INTO signals (
                    ts, lane, symbol, mint, bar_ts, close_price, breakout_high,
                    rel_vol, spread_bp, depth_ratio, rank_score, status, first_fail, payload_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()

        server_mod.DB_PATH = cls.tmp_db_path

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server_mod.DeskHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        server_mod.DB_PATH = cls._orig_db_path
        cls._tmp.cleanup()

    def _get_json(self, path: str) -> dict:
        with urlopen(f"http://127.0.0.1:{self.port}{path}", timeout=5) as resp:
            self.assertEqual(resp.status, 200)
            return json.loads(resp.read().decode("utf-8"))

    def test_pagination_defaults_and_has_more(self) -> None:
        p1 = self._get_json("/api/signals")
        self.assertEqual(p1["total_all"], 135)
        self.assertEqual(p1["total_filtered"], 135)
        self.assertEqual(p1["limit"], 100)
        self.assertEqual(p1["offset"], 0)
        self.assertTrue(p1["has_more"])
        self.assertEqual(len(p1["signals"]), 100)
        # Descending order by id
        ids1 = [s["id"] for s in p1["signals"]]
        self.assertEqual(ids1, sorted(ids1, reverse=True))
        self.assertEqual(ids1[0], 135)
        self.assertEqual(p1["signals"][0]["copy_signal_wallets"], 2)

        p2 = self._get_json("/api/signals?limit=100&offset=100")
        self.assertEqual(p2["total_all"], 135)
        self.assertEqual(p2["total_filtered"], 135)
        self.assertFalse(p2["has_more"])
        self.assertEqual(len(p2["signals"]), 35)
        self.assertEqual(p2["signals"][-1]["id"], 1)

    def test_limit_clamped_to_500(self) -> None:
        res = self._get_json("/api/signals?limit=9999&offset=0")
        self.assertEqual(res["limit"], 500)
        self.assertEqual(len(res["signals"]), 135)
        self.assertFalse(res["has_more"])

    def test_verdict_filter(self) -> None:
        p_res = self._get_json("/api/signals?verdict=PASS")
        self.assertEqual(p_res["total_all"], 135)
        self.assertEqual(p_res["total_filtered"], 13)
        self.assertTrue(all(s["verdict"] == "PASS" for s in p_res["signals"]))

        b_res = self._get_json("/api/signals?verdict=BLOCK&limit=200")
        self.assertEqual(b_res["total_all"], 135)
        self.assertEqual(b_res["total_filtered"], 122)
        self.assertTrue(all(s["verdict"] == "BLOCK" for s in b_res["signals"]))

    def test_lane_and_combined_filters(self) -> None:
        perp = self._get_json("/api/signals?lane=PERP&limit=200")
        self.assertEqual(perp["total_filtered"], 45)
        self.assertTrue(all(s["lane"] == "perp" for s in perp["signals"]))

        meme_pass = self._get_json("/api/signals?lane=MEME&verdict=PASS")
        self.assertEqual(meme_pass["total_filtered"], 4)
        self.assertTrue(all(s["lane"] == "meme" and s["verdict"] == "PASS" for s in meme_pass["signals"]))

    def test_search_query_symbol_mint_reason(self) -> None:
        by_sym = self._get_json("/api/signals?q=bonk")
        self.assertGreater(by_sym["total_filtered"], 0)
        self.assertTrue(all("BONK" in s["symbol"].upper() for s in by_sym["signals"]))

        by_reason = self._get_json("/api/signals?q=low_rel_vol&limit=200")
        self.assertGreater(by_reason["total_filtered"], 0)
        self.assertTrue(all("low_rel_vol" in s["reason"].lower() for s in by_reason["signals"]))

        by_mint = self._get_json("/api/signals?q=mintaddr0005")
        self.assertEqual(by_mint["total_filtered"], 1)
        self.assertEqual(by_mint["signals"][0]["id"], 5)

    def test_state_includes_telemetry_fields(self) -> None:
        st = self._get_json("/api/state")
        self.assertIsInstance(st.get("server_ts_ms"), int)
        self.assertGreater(st["server_ts_ms"], 1_000_000_000_000)
        self.assertEqual(st.get("signals_total"), 135)
        self.assertEqual(st.get("latest_signal_id"), 135)
        self.assertEqual(len(st.get("recent_signals", [])), 25)


if __name__ == "__main__":
    unittest.main(verbosity=2)
