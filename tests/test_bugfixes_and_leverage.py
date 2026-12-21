"""Tests for GTD-18: insiderNetworks supply-share cap, LP-lock fail-closed, Jupiter lower/upper bounds,
paper perp 4bp stop slippage, monitor stall telemetry, Paper Week promotion check, and applied leverage."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from db import DeskDB, load_settings
from governor import RiskGovernor
from feeds import compute_insider_supply_pct
from agents.verifier import VerifierAgent
from agents.monitor import MonitorAgent
from run import record_monitor_tick
from server import compute_position_leverage, compute_promotion_check


def _mock_dex(mint: str, symbol: str = "CLEAN", dex_id: str = "raydium", labels=None):
    return {
        "pairs": [{
            "pairAddress": "PoolAddr1111111111111111111111111111111111",
            "dexId": dex_id,
            "labels": labels or [],
            "baseToken": {"address": mint, "symbol": symbol},
            "liquidity": {"usd": 120000.0, "base": 100000.0, "quote": 60000.0},
            "pairCreatedAt": (time.time() - 7200.0) * 1000.0,
            "priceChange": {"m5": 3.5},
        }]
    }


def _mock_rpc(mint: str):
    return {
        "found": True,
        "mint": mint,
        "mint_authority": None,
        "freeze_authority": None,
        "token_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "decimals": 6,
        "extensions": [],
    }


def _mock_rc(mint: str, **overrides):
    base = {
        "found": True,
        "mint": mint,
        "rugged": False,
        "danger": [],
        "top10_pct": 25.0,
        "top1_pct": 5.0,
        "dev_pct": 0.5,
        "insiders": 0,
        "insider_networks": [],
        "insider_networks_count": 0,
        "insider_supply_pct": 0.0,
        "lp_locked_pct": 95.0,
        "token_extensions": [],
    }
    base.update(overrides)
    return base


class TestBugfixesAndLeverage(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self._tmp.close()
        self.db = DeskDB(self._tmp.name)
        self.settings = load_settings()
        self.assertEqual(self.settings["mode"], "PAPER")

    def tearDown(self) -> None:
        try:
            os.unlink(self._tmp.name)
        except OSError:
            pass

    def test_1_insider_supply_share_cap_and_fail_closed(self) -> None:
        self.settings.setdefault("optional_entry_filters", {})["use_meme_max_insiders_filter"] = True  # optional filter: enable explicitly to test it
        # compute_insider_supply_pct math
        sup = 1_000_000_000_000_000.0  # 1e15 raw
        # Clean token with routine small clusters (6.5% total)
        nets_ok = [
            {"id": "c1", "type": "transfer", "size": 4, "currentHolding": 40_000_000_000_000},
            {"id": "c2", "type": "transfer", "size": 6, "currentHolding": 25_000_000_000_000},
        ]
        pct_ok = compute_insider_supply_pct(nets_ok, sup)
        self.assertAlmostEqual(pct_ok, 6.5, places=3)

        # WIF-like mature token giant transfer graph (>100% supply artifact) + small 0.6% cluster
        nets_wif = [
            {"id": "giant", "type": "transfer", "size": 9500, "currentHolding": 4_200_000_000_000_000},
            {"id": "small", "type": "transfer", "size": 4, "currentHolding": 6_000_000_000_000},
        ]
        self.assertAlmostEqual(compute_insider_supply_pct(nets_wif, sup), 0.6, places=3)

        # Heavily insider-bundled rug (22% supply)
        nets_rug = [
            {"id": "r1", "type": "transfer", "size": 12, "currentHolding": 140_000_000_000_000},
            {"id": "r2", "type": "transfer", "size": 8, "currentHolding": 80_000_000_000_000},
        ]
        pct_rug = compute_insider_supply_pct(nets_rug, sup)
        self.assertAlmostEqual(pct_rug, 22.0, places=3)

        # Malformed entry -> None (fail closed)
        self.assertIsNone(compute_insider_supply_pct([{"id": "bad", "size": 5}], sup))
        self.assertIsNone(compute_insider_supply_pct(nets_ok, 0.0))

        ver = VerifierAgent(self.db, self.settings)
        mint = "MintInsiderTest111111111111111111111111111"
        dex = _mock_dex(mint, "CLEAN")
        rpc = _mock_rpc(mint)

        # <= 15% passes
        res_ok = ver.verify_solana_meme("CLEAN", mint, dex_data=dex, rpc_data=rpc,
                                        rugcheck_data=_mock_rc(mint, insider_networks=nets_ok, insider_supply_pct=pct_ok),
                                        require_rugcheck=True)
        self.assertEqual(res_ok["decision"], "PASS")

        # > 15% blocks
        res_rug = ver.verify_solana_meme("CLEAN", mint, dex_data=dex, rpc_data=rpc,
                                         rugcheck_data=_mock_rc(mint, insider_networks=nets_rug, insider_supply_pct=pct_rug),
                                         require_rugcheck=True)
        self.assertEqual(res_rug["decision"], "BLOCK")
        self.assertEqual(res_rug["failed_field"], "rugcheck_insider_networks")

        # Malformed / missing insider_supply_pct on non-empty insider_networks fails closed
        res_bad = ver.verify_solana_meme("CLEAN", mint, dex_data=dex, rpc_data=rpc,
                                         rugcheck_data=_mock_rc(mint, insider_networks=[{"id": "x"}], insider_supply_pct="nan"),
                                         require_rugcheck=True)
        self.assertEqual(res_bad["decision"], "BLOCK")
        self.assertEqual(res_bad["failed_field"], "rugcheck_insider_networks")

    def test_2_lp_lock_fail_closed_and_clmm_exempt(self) -> None:
        ver = VerifierAgent(self.db, self.settings)
        mint = "MintLpTest11111111111111111111111111111111"
        rpc = _mock_rpc(mint)

        # Standard Raydium AMM with lp_locked_pct=None -> BLOCK (fail-closed)
        res_amm = ver.verify_solana_meme("CLEAN", mint, dex_data=_mock_dex(mint, "CLEAN", dex_id="raydium", labels=[]),
                                         rpc_data=rpc, rugcheck_data=_mock_rc(mint, lp_locked_pct=None),
                                         require_rugcheck=True)
        self.assertEqual(res_amm["decision"], "BLOCK")
        self.assertEqual(res_amm["failed_field"], "rugcheck_lp_locked")

        # Concentrated Meteora DLMM / Orca Whirlpool with lp_locked_pct=None -> PASS (exempt)
        res_clmm = ver.verify_solana_meme("CLEAN", mint, dex_data=_mock_dex(mint, "CLEAN", dex_id="meteora", labels=["DLMM"]),
                                          rpc_data=rpc, rugcheck_data=_mock_rc(mint, lp_locked_pct=None),
                                          require_rugcheck=True)
        self.assertEqual(res_clmm["decision"], "PASS")

    def test_3_jupiter_sell_price_symmetric_bounds(self) -> None:
        gov = RiskGovernor(self.db, self.settings)
        mon = MonitorAgent(self.db, gov, self.settings)
        pos = {
            "lane": "meme",
            "symbol": "JUPB",
            "qty": 100.0,
            "wallet_snap_json": json.dumps({"mint": "MintJup111111111111111111111111111111111", "decimals": 6}),
        }
        # Too low (< 0.25x fallback=1.0 -> 0.20) -> fallback
        mon._jupiter_sell_quote_fn = lambda m, q, decimals=6, timeout=3.5: {"price": 0.20}
        px_low, src_low = mon._resolve_meme_paper_exit_price(pos, 1.0, reason="STOP")
        self.assertEqual(src_low, "dexscreener_fallback")
        self.assertAlmostEqual(px_low, 1.0, places=6)

        # Too high (> 3.0x fallback=1.0 -> 3.50) -> fallback
        mon._jupiter_sell_quote_fn = lambda m, q, decimals=6, timeout=3.5: {"price": 3.50}
        px_hi, src_hi = mon._resolve_meme_paper_exit_price(pos, 1.0, reason="STOP")
        self.assertEqual(src_hi, "dexscreener_fallback")
        self.assertAlmostEqual(px_hi, 1.0, places=6)

        # Within [0.25x, 3.0x] -> jupiter_live
        mon._jupiter_sell_quote_fn = lambda m, q, decimals=6, timeout=3.5: {"price": 0.92}
        px_ok, src_ok = mon._resolve_meme_paper_exit_price(pos, 1.0, reason="STOP")
        self.assertEqual(src_ok, "jupiter_live")
        self.assertAlmostEqual(px_ok, 0.92, places=6)

    def test_4_paper_perp_stop_slippage_4bp(self) -> None:
        self.assertEqual(float(self.settings["perp_exit"]["perp_stop_slippage_bp"]), 4.0)
        gov = RiskGovernor(self.db, self.settings)
        mon = MonitorAgent(self.db, gov, self.settings)

        def _insert_perp(pid: str, sym: str, side: str, entry: float, stop: float, target: float, qty: float):
            with self.db.connect() as conn:
                conn.execute(
                    """INSERT INTO positions (id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                       entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct,
                       max_bars, rule_hash, status, fees_usd, slippage_usd)
                       VALUES (?, ?, ?, 'perp', 'hyperliquid', ?, 'SOLANA', ?, ?, ?, ?, ?, ?, ?, ?, 0.015, 12, 'h', 'OPEN', 0.35, 0.10)""",
                    (pid, "t-" + pid, time.time(), sym, side, entry, stop, target, abs(entry - stop), qty, entry * qty, abs(entry - stop) * qty),
                )
            mon.rebuild_state()

        # LONG stop at 99.0 -> fills at 99.0 * (1 - 0.0004) = 98.9604, extra slip = 0.0396 * 10 = 0.396
        _insert_perp("P-LONG", "SOL", "LONG", 100.0, 99.0, 102.0, 10.0)
        ev_l = mon.check_bar("SOL", {"h": 100.1, "l": 98.5, "c": 98.8})
        self.assertEqual(len(ev_l), 1)
        self.assertEqual(ev_l[0]["exit_reason"], "STOP")
        self.assertAlmostEqual(ev_l[0]["exit_price"], 98.9604, places=6)
        with self.db.connect() as conn:
            rl = dict(conn.execute("SELECT * FROM positions WHERE id='P-LONG'").fetchone())
        self.assertAlmostEqual(rl["slippage_usd"], 0.10 + 0.396, places=4)
        self.assertAlmostEqual(rl["gross_pnl_usd"], -10.0, places=4)
        expected_net_l = round(-10.0 - rl["fees_usd"] - rl["slippage_usd"], 4)
        self.assertAlmostEqual(rl["net_pnl_usd"], expected_net_l, places=4)

        # SHORT stop at 101.0 -> fills at 101.0 * (1 + 0.0004) = 101.0404, extra slip = 0.0404 * 10 = 0.404
        _insert_perp("P-SHORT", "ETH", "SHORT", 100.0, 101.0, 98.0, 10.0)
        ev_s = mon.check_bar("ETH", {"h": 101.5, "l": 99.8, "c": 101.2})
        self.assertEqual(len(ev_s), 1)
        self.assertEqual(ev_s[0]["exit_reason"], "STOP")
        self.assertAlmostEqual(ev_s[0]["exit_price"], 101.0404, places=6)
        with self.db.connect() as conn:
            rs = dict(conn.execute("SELECT * FROM positions WHERE id='P-SHORT'").fetchone())
        self.assertAlmostEqual(rs["slippage_usd"], 0.10 + 0.404, places=4)
        expected_net_s = round(-10.0 - rs["fees_usd"] - rs["slippage_usd"], 4)
        self.assertAlmostEqual(rs["net_pnl_usd"], expected_net_s, places=4)

    def test_5_monitor_stall_telemetry_and_promotion_check(self) -> None:
        t1 = record_monitor_tick(self.db, gap_s=20.1, duration_s=0.4, now_ts=1000.0)
        self.assertEqual(t1["stall_count"], 0)
        self.assertAlmostEqual(t1["longest_gap_s"], 20.1, places=3)

        # Gap > 25s triggers stall
        t2 = record_monitor_tick(self.db, gap_s=28.5, duration_s=0.5, now_ts=1028.5)
        self.assertEqual(t2["stall_count"], 1)
        self.assertAlmostEqual(t2["longest_gap_s"], 28.5, places=3)

        # Duration > 5s triggers stall
        t3 = record_monitor_tick(self.db, gap_s=20.2, duration_s=6.3, now_ts=1055.0)
        self.assertEqual(t3["stall_count"], 2)
        self.assertAlmostEqual(t3["longest_gap_s"], 28.5, places=3)
        self.assertAlmostEqual(t3["last_tick_duration_s"], 6.3, places=3)

        saved = json.loads(self.db.get_meta("monitor_telemetry_json"))
        self.assertEqual(saved["stall_count"], 2)

        # Promotion check math: 5 trades -> drop top 3 winners + 2x slippage stress
        closed = [
            {"net_pnl_usd": 100.0, "slippage_usd": 2.0},
            {"net_pnl_usd": 80.0, "slippage_usd": 1.5},
            {"net_pnl_usd": 50.0, "slippage_usd": 1.0},
            {"net_pnl_usd": 20.0, "slippage_usd": 0.5},
            {"net_pnl_usd": -30.0, "slippage_usd": 1.0},
        ]
        promo = compute_promotion_check(closed)
        self.assertTrue(promo["meaningful"])
        self.assertAlmostEqual(promo["total_net_usd"], 220.0, places=4)
        self.assertAlmostEqual(promo["total_slippage_usd"], 6.0, places=4)
        # Drop 100, 80, 50 -> remaining 20 + (-30) = -10
        self.assertAlmostEqual(promo["drop_best_3_net_usd"], -10.0, places=4)
        # 2x slippage -> 220 - 6 = 214
        self.assertAlmostEqual(promo["stress_2x_slippage_net_usd"], 214.0, places=4)

    def test_6_applied_leverage_math(self) -> None:
        # Perp: $14,994 notional on $10,000 equity at 20x margin
        lp = compute_position_leverage("perp", 14994.0, 10000.0, perp_leverage=20.0)
        self.assertAlmostEqual(lp["applied_leverage"], 1.50, places=2)
        self.assertAlmostEqual(lp["margin_leverage"], 20.0, places=2)
        self.assertAlmostEqual(lp["margin_usd"], 749.70, places=2)

        # Meme (spot): $1,500 notional on $10,000 equity -> 0.15x applied, 1x margin, $1,500 margin used
        lm = compute_position_leverage("meme", 1500.0, 10000.0, perp_leverage=20.0)
        self.assertAlmostEqual(lm["applied_leverage"], 0.15, places=2)
        self.assertAlmostEqual(lm["margin_leverage"], 1.0, places=2)
        self.assertAlmostEqual(lm["margin_usd"], 1500.0, places=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
