"""Unit tests for per-lane position caps, risk caps, and SOLANA vs SOLANA_MEME correlation buckets."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))

from db import DeskDB, load_settings
from governor import RiskGovernor, group_for_symbol


def _make_ticket(tid: str, symbol: str, lane: str, risk_pct: float, side: str = "LONG") -> dict:
    return {
        "id": tid,
        "lane": lane,
        "symbol": symbol,
        "group_name": group_for_symbol(symbol, lane),
        "side": side,
        "trigger_price": 100.0,
        "worst_entry": 100.5,
        "stop_price": 98.0,
        "target_price": 104.0,
        "r_unit": 2.0,
        "qty": 1.0,
        "notional_usd": 100.0,
        "risk_usd": round(10000.0 * risk_pct, 4),
        "risk_pct": risk_pct,
        "cost_bp": 10.0,
        "rule_hash": "test",
        "expiry_bar_ts": int(time.time() * 1000) + 300_000,
    }


def _insert_open_position(db: DeskDB, pid: str, symbol: str, lane: str, risk_pct: float, side: str = "LONG") -> None:
    gname = group_for_symbol(symbol, lane)
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO positions(
                id, ticket_id, lane, venue, symbol, group_name, side,
                entry_price, stop_price, target_price, r_unit, qty,
                notional_usd, risk_usd, risk_pct, opened_at, rule_hash, status,
                bars_held, max_bars
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 100.0, 98.0, 104.0, 2.0, 1.0, 100.0, ?, ?, ?, 'test', 'OPEN', 0, 12)
            """,
            (
                pid, f"t-{pid}", lane, "hyperliquid" if lane == "perp" else "jupiter",
                symbol, gname, side, round(10000.0 * risk_pct, 4), risk_pct, time.time(),
            ),
        )


class TestLaneCaps(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test_desk.db"
        self.kill_file = Path(self.tmp.name) / "KILL"
        self.db = DeskDB(self.db_path)
        self.settings = load_settings(DESK_ROOT / "settings.yaml")
        # Pin the legacy 0.25%/2.0% lane profile so these cap-mechanics tests stay deterministic
        self.settings.update({
            "open_positions_max": 16,
            "open_positions_max_by_lane": {"perp": 8, "meme": 8},
            "max_same_side_perps": 0,
            "open_risk_cap_by_lane": {"perp": 0.02, "meme": 0.02},
            "total_open_risk_cap": 0.04,
            "correlated_groups": {"SOLANA": 0.004, "SOLANA_MEME": 0.02, "ETH_CHAIN": 0.004, "HYPE": 0.003},
            "pause_at_daily_loss": 0.01,
        })
        self.gov = RiskGovernor(self.db, self.settings, kill_file=self.kill_file)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_group_separation(self) -> None:
        self.assertEqual(group_for_symbol("SOL-PERP", "perp"), "SOLANA")
        self.assertEqual(group_for_symbol("WIF-PERP", "perp"), "SOLANA")
        self.assertEqual(group_for_symbol("BONK-PERP", "perp"), "SOLANA")
        self.assertEqual(group_for_symbol("JUP-PERP", "perp"), "SOLANA")
        self.assertEqual(group_for_symbol("BONK", "meme"), "SOLANA_MEME")
        self.assertEqual(group_for_symbol("PEPEWIF", "meme"), "SOLANA_MEME")

    def test_eight_perps_block_ninth_perp_but_allow_eight_memes(self) -> None:
        perp_syms = ["BTC-PERP", "AVAX-PERP", "DOGE-PERP", "LINK-PERP", "SUI-PERP", "APT-PERP", "NEAR-PERP", "INJ-PERP"]
        for i, sym in enumerate(perp_syms):
            _insert_open_position(self.db, f"p{i}", sym, "perp", 0.0025)

        # 9th perp blocked by both pre-check and atomic reserve
        block_reason = self.gov.can_open_symbol("AAVE-PERP", "perp", "LONG")
        self.assertIsNotNone(block_reason)
        self.assertTrue(block_reason.startswith("open_positions_max_perp"))

        d_perp9 = self.gov.reserve_ticket(_make_ticket("tp9", "AAVE-PERP", "perp", 0.0025))
        self.assertFalse(d_perp9.approved)
        self.assertEqual(d_perp9.failing_metric, "open_positions_max_perp")

        # Memes are completely unblocked up to 8 positions
        for i in range(8):
            msym = f"MEME{i}"
            self.assertIsNone(self.gov.can_open_symbol(msym, "meme"))
            d = self.gov.reserve_ticket(_make_ticket(f"tm{i}", msym, "meme", 0.0010))
            self.assertTrue(d.approved, f"Expected meme {i} approved, got: {d.reason}")

        # 9th meme blocked
        self.assertTrue((self.gov.can_open_symbol("MEME8", "meme") or "").startswith("open_positions_max_meme"))
        d_meme9 = self.gov.reserve_ticket(_make_ticket("tm8", "MEME8", "meme", 0.0010))
        self.assertFalse(d_meme9.approved)
        self.assertEqual(d_meme9.failing_metric, "open_positions_max_meme")

        snap = self.gov.status_snapshot()
        self.assertEqual(snap["open_positions"], 8)
        self.assertEqual(snap["pending_tickets"], 8)
        self.assertEqual(snap["open_positions_max"], 16)
        self.assertEqual(snap["by_lane"]["perp"]["open_positions"], 8)
        self.assertEqual(snap["by_lane"]["perp"]["max_positions"], 8)
        self.assertAlmostEqual(snap["by_lane"]["perp"]["open_risk_pct"], 2.0, places=4)
        self.assertAlmostEqual(snap["by_lane"]["perp"]["risk_cap_pct"], 2.0, places=2)
        self.assertEqual(snap["by_lane"]["meme"]["pending_tickets"], 8)
        self.assertEqual(snap["by_lane"]["meme"]["max_positions"], 8)
        self.assertAlmostEqual(snap["by_lane"]["meme"]["open_risk_pct"], 0.8, places=4)
        self.assertAlmostEqual(snap["by_lane"]["meme"]["risk_cap_pct"], 2.0, places=2)

    def test_eight_memes_block_ninth_meme_but_allow_sol_perp(self) -> None:
        for i in range(8):
            _insert_open_position(self.db, f"m{i}", f"DOG{i}", "meme", 0.0010)

        # 9th meme blocked
        d_m9 = self.gov.reserve_ticket(_make_ticket("tm9", "DOG9", "meme", 0.0010))
        self.assertFalse(d_m9.approved)
        self.assertEqual(d_m9.failing_metric, "open_positions_max_meme")

        # SOL-PERP (in group SOLANA) is still allowed!
        self.assertIsNone(self.gov.can_open_symbol("SOL-PERP", "perp", "LONG"))
        d_sol = self.gov.reserve_ticket(_make_ticket("tsol", "SOL-PERP", "perp", 0.0025))
        self.assertTrue(d_sol.approved, f"Expected SOL-PERP approved, got: {d_sol.reason}")

    def test_sol_perp_does_not_reduce_or_block_memes(self) -> None:
        # Open SOL-PERP at 0.25% in group SOLANA (group cap 0.40%)
        _insert_open_position(self.db, "psol", "SOL-PERP", "perp", 0.0025)
        # Should still be able to open 8 memes at 0.10% each (0.80% total in SOLANA_MEME)
        for i in range(8):
            d = self.gov.reserve_ticket(_make_ticket(f"tmeme{i}", f"CAT{i}", "meme", 0.0010))
            self.assertTrue(d.approved, f"Meme {i} should not collide with SOL-PERP: {d.reason}")

        # Meanwhile a second SOLANA perp at 0.25% (total 0.50% > 0.40%) is still capped by SOLANA group cap
        d_wif = self.gov.reserve_ticket(_make_ticket("twif", "WIF-PERP", "perp", 0.0025))
        self.assertFalse(d_wif.approved)
        self.assertEqual(d_wif.failing_metric, "group_cap:SOLANA")

    def test_independent_lane_risk_caps(self) -> None:
        # Fill meme lane to 2.0% risk using 4 positions at 0.50% each
        for i in range(4):
            _insert_open_position(self.db, f"mr{i}", f"RISKMEME{i}", "meme", 0.0050)

        # 5th meme blocked by meme lane risk cap (2.0%)
        d_m5 = self.gov.reserve_ticket(_make_ticket("tmr5", "RISKMEME5", "meme", 0.0010))
        self.assertFalse(d_m5.approved)
        self.assertEqual(d_m5.failing_metric, "open_risk_cap_meme")

        # Perp lane still has its full 2.0% budget available
        for i, sym in enumerate(["BTC-PERP", "AVAX-PERP", "DOGE-PERP", "LINK-PERP"]):
            d_p = self.gov.reserve_ticket(_make_ticket(f"tpr{i}", sym, "perp", 0.0050))
            self.assertTrue(d_p.approved, f"Perp {sym} should be approved: {d_p.reason}")

        # 5th perp blocked by perp lane risk cap (2.0%)
        d_p5 = self.gov.reserve_ticket(_make_ticket("tpr5", "SUI-PERP", "perp", 0.0010))
        self.assertFalse(d_p5.approved)
        self.assertEqual(d_p5.failing_metric, "open_risk_cap_perp")

    def test_legacy_config_fallback(self) -> None:
        legacy = dict(self.settings)
        legacy.pop("open_positions_max_by_lane", None)
        legacy.pop("open_risk_cap_by_lane", None)
        legacy["open_positions_max"] = 2
        legacy["total_open_risk_cap"] = 0.0050
        gov_legacy = RiskGovernor(self.db, legacy, kill_file=self.kill_file)

        d1 = gov_legacy.reserve_ticket(_make_ticket("tl1", "BTC-PERP", "perp", 0.0025))
        d2 = gov_legacy.reserve_ticket(_make_ticket("tl2", "MEME1", "meme", 0.0025))
        d3 = gov_legacy.reserve_ticket(_make_ticket("tl3", "MEME2", "meme", 0.0010))
        self.assertTrue(d1.approved)
        self.assertTrue(d2.approved)
        self.assertFalse(d3.approved)
        self.assertEqual(d3.failing_metric, "open_positions_max")



class TestLiveProfile15(unittest.TestCase):
    """Live settings.yaml: 1.5% per order, 6 perp (3 same-side) / 8 meme slots, 12% per lane, 24% total."""
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "t.db")
        self.settings = load_settings(DESK_ROOT / "settings.yaml")
        self.gov = RiskGovernor(self.db, self.settings, kill_file=Path(self.tmp.name) / "KILL")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_live_profile(self) -> None:
        s = self.settings
        self.assertEqual(str(s["mode"]).upper(), "PAPER")
        self.assertAlmostEqual(s["risk_per_trade"]["liquid"], 0.015)
        self.assertAlmostEqual(s["risk_per_trade"]["meme"], 0.015)
        self.assertEqual(int(s["open_positions_max_by_lane"]["perp"]), 6)
        self.assertEqual(int(s["open_positions_max_by_lane"]["meme"]), 8)
        self.assertEqual(int(s["max_same_side_perps"]), 3)
        self.assertAlmostEqual(s["open_risk_cap_by_lane"]["perp"], 0.12)
        self.assertAlmostEqual(s["total_open_risk_cap"], 0.24)
        perps = [
            ("BTC-PERP", "LONG"), ("ETH-PERP", "LONG"), ("SOL-PERP", "LONG"),
            ("HYPE-PERP", "SHORT"), ("XRP-PERP", "SHORT"), ("DOGE-PERP", "SHORT"),
        ]
        for i, (sym, sd) in enumerate(perps):
            _insert_open_position(self.db, f"p{i}", sym, "perp", 0.015, side=sd)
        self.assertFalse(self.gov.reserve_ticket(_make_ticket("p7", "AAVE-PERP", "perp", 0.015)).approved)
        for i in range(8):
            d = self.gov.reserve_ticket(_make_ticket(f"m{i}", f"MEME{i}", "meme", 0.015))
            self.assertTrue(d.approved, d.reason)
        self.assertFalse(self.gov.reserve_ticket(_make_ticket("m9", "MEME9", "meme", 0.015)).approved)


if __name__ == "__main__":
    unittest.main(verbosity=2)
