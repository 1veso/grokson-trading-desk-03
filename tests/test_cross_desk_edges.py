"""Comprehensive tests for the 4 cross-desk trading edges (GTD-16).

Uses isolated temporary SQLite databases so /workspace/desk/data/desk.db is never touched.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

DESK_DIR = Path(__file__).resolve().parents[1]
if str(DESK_DIR) not in sys.path:
    sys.path.insert(0, str(DESK_DIR))

from db import DeskDB, load_settings
from governor import RiskGovernor, group_for_symbol
from agents.verifier import VerifierAgent
from agents.monitor import MonitorAgent
import feeds
import smart_wallets


def _mock_dex(symbol: str, mint: str, pair: str = "PairTest111111111111111111111111111111111111") -> dict:
    return {
        "fetched_at": time.time(),
        "pairs": [
            {
                "chainId": "solana",
                "dexId": "pumpswap",
                "pairAddress": pair,
                "baseToken": {"symbol": symbol, "address": mint},
                "liquidity": {"usd": 120000.0, "base": 1000000.0, "quote": 600.0},
                "pairCreatedAt": (time.time() - 7200) * 1000.0,
                "priceChange": {"m5": 3.2},
            }
        ],
    }


def _mock_rpc(mint: str, extensions=None) -> dict:
    return {
        "found": True,
        "mint": mint,
        "mint_authority": None,
        "freeze_authority": None,
        "token_program": "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb" if extensions else "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "extensions": list(extensions or []),
        "decimals": 6,
    }


def _clean_rc(mint: str, **overrides) -> dict:
    base = {
        "found": True,
        "mint": mint,
        "rugged": False,
        "danger": [],
        "top1_pct": 7.5,
        "top10_pct": 32.0,
        "dev_pct": 1.0,
        "insiders": 0,
        "insider_networks": [],
        "token_extensions": [],
        "lp_locked_pct": 95.0,
    }
    base.update(overrides)
    return base


class TestCrossDeskEdges(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "desk_edges_test.db"
        self.kill_file = Path(self.tmp.name) / "KILL"
        self.db = DeskDB(self.db_path)
        self.settings = load_settings(DESK_DIR / "settings.yaml")
        self.gov = RiskGovernor(self.db, self.settings, kill_file=self.kill_file)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    # 1. Bot/Spam-Wallet Filter + 3 Clean Seed Watch Wallets
    def test_1_spam_wallet_filter_and_seed_watch_wallets(self) -> None:
        with self.db.connect() as conn:
            smart_wallets.ensure_schema(conn)
            # Idempotent re-run
            smart_wallets.ensure_schema(conn)
            rows = conn.execute(
                "SELECT wallet, label, source, qualified, is_bot FROM smart_wallets WHERE source = 'seed_watch'"
            ).fetchall()
            by_wallet = {str(r["wallet"]): dict(r) for r in rows}

        expected_seeds = {
            "DEdEW3SMPU2dCfXEcgj2YppmX9H3bnMDJaU4ctn2BQDQ": "King Solomon",
            "8MaVa9kdt3NW4Q5HyNAm1X5LbR8PQRVDc1W8NMVK88D5": "Daumen",
            "95TWoKkvv2z85EXBzd2z6NwbxH2f54AvwuCA9x3NoKep": "Killua",
        }
        self.assertEqual(len(by_wallet), 3)
        for addr, label in expected_seeds.items():
            self.assertIn(addr, by_wallet)
            self.assertEqual(by_wallet[addr]["label"], label)
            self.assertEqual(by_wallet[addr]["source"], "seed_watch")
            self.assertEqual(int(by_wallet[addr]["qualified"]), 0)
            self.assertEqual(int(by_wallet[addr]["is_bot"]), 0)

        # Spam wallet (>250 tx/day) excluded from confluence, leaving only 1 valid buyer -> FAILS
        mint = "MintBotTest111111111111111111111111111111111"
        w_human = "HumanBuyer1111111111111111111111111111111111"
        w_spam = "SpamBotWallet2222222222222222222222222222222"
        w_db_bot = "AlreadyBotWallet3333333333333333333333333333"

        with self.db.connect() as conn:
            smart_wallets.mark_wallet_bot(conn, w_db_bot, tx_per_day=900.0)

        res = smart_wallets.check_confluence(
            self.db,
            self.settings,
            "BOTTEST",
            mint,
            buyers_override=[w_human, w_spam, w_db_bot],
            tx_rate_override={w_human: 45.0, w_spam: 420.0},
        )
        self.assertFalse(res["passed"])
        self.assertEqual(res["distinct_buyers"], 1)
        self.assertEqual(res["filtered_bots"], 2)
        self.assertEqual(res["buyers"], [w_human])

        # Spam wallet persisted as is_bot=1 and can NEVER qualify even after 25 winning trades
        for i in range(25):
            smart_wallets.record_trade_outcome(self.db, self.settings, [w_spam], f"T{i%5}", f"Mint{i%5}", 15.0)
        with self.db.connect() as conn:
            bot_row = conn.execute("SELECT is_bot, qualified FROM smart_wallets WHERE wallet=?", (w_spam,)).fetchone()
            self.assertEqual(int(bot_row["is_bot"]), 1)
            self.assertEqual(int(bot_row["qualified"]), 0)
            st = smart_wallets.get_stats(conn)
            self.assertEqual(st["seed_watch_count"], 3)
            self.assertGreaterEqual(st["bot_filtered_count"], 2)

    # 2a. 24h Post-Exit Meme Lockout vs 60m Perp Cooldown
    def test_2a_meme_24h_lockout_and_perp_60m_cooldown(self) -> None:
        self.settings.setdefault("optional_entry_filters", {})["use_meme_rebuy_cooldown"] = True  # optional filter: enable explicitly to test it
        now = time.time()
        mint_a = "MintLockoutAAA111111111111111111111111111111"
        mint_b = "MintLockoutBBB222222222222222222222222222222"

        def insert_closed(pid: str, sym: str, lane: str, closed_ago_s: float, mint: str | None = None) -> None:
            snap = json.dumps({"mint": mint}) if mint else None
            with self.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO positions (
                        id, ticket_id, opened_at, closed_at, lane, venue, symbol, group_name, side,
                        entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct,
                        bars_held, max_bars, rule_hash, status, exit_reason, exit_price, wallet_snap_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'LONG', 1.0, 0.9, 1.2, 0.1, 100.0, 100.0, 10.0, 0.01,
                              2, 12, 'test', 'CLOSED', 'STOP', 0.9, ?)
                    """,
                    (
                        pid, f"t-{pid}", now - closed_ago_s - 600, now - closed_ago_s,
                        lane, "jupiter" if lane == "meme" else "hyperliquid",
                        sym, group_for_symbol(sym, lane), snap,
                    ),
                )

        # Meme closed 2h ago -> BLOCKED by 24h lockout (both by symbol and by mint)
        insert_closed("m-2h", "DOGEX", "meme", 2 * 3600, mint=mint_a)
        blk_sym = self.gov.can_open_symbol("DOGEX", "meme", mint=mint_a)
        self.assertIsNotNone(blk_sym)
        self.assertIn("reentry_cooldown", blk_sym)
        self.assertIn("24h", blk_sym)

        blk_mint = self.gov.can_open_symbol("DOGEX_RENAMED", "meme", mint=mint_a)
        self.assertIsNotNone(blk_mint)
        self.assertIn("reentry_cooldown", blk_mint)

        # Meme closed 25h ago -> ALLOWED
        insert_closed("m-25h", "CATX", "meme", 25 * 3600, mint=mint_b)
        self.assertIsNone(self.gov.can_open_symbol("CATX", "meme", mint=mint_b))

        # Perp closed 30m ago -> BLOCKED (<60m), Perp closed 65m ago -> ALLOWED
        insert_closed("p-30m", "SOL", "perp", 30 * 60)
        blk_p = self.gov.can_open_symbol("SOL", "perp", "LONG")
        self.assertIsNotNone(blk_p)
        self.assertIn("60m", blk_p)

        insert_closed("p-65m", "ETH", "perp", 65 * 60)
        self.assertIsNone(self.gov.can_open_symbol("ETH", "perp", "LONG"))

    # 2b. Live Executable Jupiter Quote on Paper Meme Exits + Safe Fallback
    def test_2b_paper_meme_exit_jupiter_quote_and_fallback(self) -> None:
        mon = MonitorAgent(self.db, self.gov, self.settings)
        mint = "MintJupExit111111111111111111111111111111111"

        def open_meme(pid: str) -> None:
            snap = json.dumps({"mint": mint, "decimals": 6})
            with self.db.connect() as conn:
                conn.execute(
                    """
                    INSERT INTO positions (
                        id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                        entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct,
                        bars_held, max_bars, rule_hash, status, fees_usd, slippage_usd, funding_usd,
                        initial_stop_price, peak_price, trailing_active, partial_taken, wallet_snap_json
                    ) VALUES (?, ?, ?, 'meme', 'jupiter', 'JUPM', 'SOLANA_MEME', 'LONG',
                              1.0, 0.90, 1.20, 0.10, 100.0, 100.0, 10.0, 0.01,
                              0, 12, 'test', 'OPEN', 0.25, 0.0, 0.0, 0.90, 1.0, 0, 0, ?)
                    """,
                    (pid, f"t-{pid}", time.time(), snap),
                )
            mon.rebuild_state()

        # Case 1: Live Jupiter quote returns realistic executable price (0.87 vs 0.90 stop line)
        open_meme("pos-jup-ok")
        mon._jupiter_sell_quote_fn = lambda m, q, decimals=6, timeout=3.5: {
            "price": 0.87, "usdc_out": 87.0, "price_impact_pct": 1.2, "quote_source": "jupiter_live"
        }
        evt_live = mon.check_meme_price("pos-jup-ok", 0.89)
        self.assertIsNotNone(evt_live)
        self.assertEqual(evt_live["exit_reason"], "STOP")
        self.assertAlmostEqual(evt_live["exit_price"], 0.87, places=6)
        self.assertEqual(evt_live["quote_source"], "jupiter_live")

        # Case 2: Jupiter fails/raises -> falls back safely to DexScreener/stop price (never hangs/throws)
        open_meme("pos-jup-fail")
        def _boom(*args, **kwargs):
            raise RuntimeError("jupiter 429")
        mon._jupiter_sell_quote_fn = _boom
        evt_fb = mon.check_meme_price("pos-jup-fail", 0.89)
        self.assertIsNotNone(evt_fb)
        self.assertEqual(evt_fb["exit_reason"], "STOP")
        self.assertAlmostEqual(evt_fb["exit_price"], 0.90, places=6)
        self.assertEqual(evt_fb["quote_source"], "dexscreener_fallback")

    # 3. BTC Macro Regime Overlay (BTC daily close vs 20d SMA)
    def test_3_btc_macro_regime_overlay(self) -> None:
        # RISK_OFF: 19 days @ 100k, latest day @ 90k -> SMA20 = 99.5k > 90k
        bars_off = [{"c": 100000.0} for _ in range(19)] + [{"c": 90000.0}]
        reg_off = feeds.fetch_btc_macro_regime(sma_days=20, candles_override=bars_off)
        self.assertEqual(reg_off["regime"], "RISK_OFF")
        self.assertEqual(reg_off["btc_close"], 90000.0)
        self.assertEqual(reg_off["sma20"], 99500.0)

        halving = {"macro_regime": {"enabled": True, "risk_off_long_mult": 0.5, "risk_off_meme_mult": 0.5}}
        self.assertAlmostEqual(feeds.macro_regime_size_mult(halving, "perp", "LONG", reg_off), 0.5)
        self.assertAlmostEqual(feeds.macro_regime_size_mult(halving, "meme", "LONG", reg_off), 0.5)
        self.assertAlmostEqual(feeds.macro_regime_size_mult(halving, "perp", "SHORT", reg_off), 1.0)
        # Live settings.yaml: risk-off halving disabled -> full size everywhere
        for lane, side in (("perp", "LONG"), ("perp", "SHORT"), ("meme", "LONG")):
            self.assertAlmostEqual(feeds.macro_regime_size_mult(self.settings, lane, side, reg_off), 1.0)
            self.assertAlmostEqual(feeds.macro_regime_size_mult(self.settings, lane, side, {"regime": "RISK_OFF"}), 1.0)

        # RISK_ON: 19 days @ 90k, latest day @ 105k -> SMA20 = 90.75k <= 105k
        bars_on = [{"c": 90000.0} for _ in range(19)] + [{"c": 105000.0}]
        reg_on = feeds.fetch_btc_macro_regime(sma_days=20, candles_override=bars_on)
        self.assertEqual(reg_on["regime"], "RISK_ON")
        self.assertAlmostEqual(feeds.macro_regime_size_mult(self.settings, "perp", "LONG", reg_on), 1.0)
        self.assertAlmostEqual(feeds.macro_regime_size_mult(self.settings, "meme", "LONG", reg_on), 1.0)
        self.assertAlmostEqual(feeds.macro_regime_size_mult(self.settings, "perp", "SHORT", reg_on), 1.0)

        # Fail-safe NEUTRAL on insufficient bars
        reg_neu = feeds.fetch_btc_macro_regime(sma_days=20, candles_override=[{"c": 95000.0}] * 5)
        self.assertEqual(reg_neu["regime"], "NEUTRAL")
        self.assertAlmostEqual(feeds.macro_regime_size_mult(self.settings, "perp", "LONG", reg_neu), 1.0)

    # 4. Hardened RugCheck Door
    def test_4_hardened_rugcheck_door(self) -> None:
        self.settings["optional_entry_filters"]["use_meme_max_top1_filter"] = True  # optional filter: enable explicitly to test it
        self.settings.setdefault("optional_entry_filters", {})["use_meme_max_insiders_filter"] = True  # optional filter: enable explicitly to test it
        ver = VerifierAgent(self.db, self.settings)
        mint = "MintRugHard111111111111111111111111111111111"
        dex = _mock_dex("HARD", mint)

        # 4a. Allowlisted Token-2022 metadata/group extensions -> PASS
        rpc_ok = _mock_rpc(mint, extensions=["metadataPointer", "tokenMetadata"])
        rc_ok = _clean_rc(mint, token_extensions={"metadataPointer": {"authority": "x"}, "transferFeeConfig": None})
        res_ok = ver.verify_solana_meme("HARD", mint, dex_data=dex, rpc_data=rpc_ok, rugcheck_data=rc_ok, require_rugcheck=True)
        self.assertEqual(res_ok["decision"], "PASS", f"Expected PASS, got {res_ok}")

        # 4b. Disallowed Token-2022 extension (permanentDelegate / transferFeeConfig / unknown) -> BLOCK
        for bad_ext in ("permanentDelegate", "transferFeeConfig", "transferHook", "unknownExoticExt"):
            rc_bad = _clean_rc(mint, token_extensions=[bad_ext])
            res_bad = ver.verify_solana_meme("HARD", mint, dex_data=dex, rpc_data=_mock_rpc(mint), rugcheck_data=rc_bad, require_rugcheck=True)
            self.assertEqual(res_bad["decision"], "BLOCK", f"Expected BLOCK for {bad_ext}")
            self.assertEqual(res_bad["failed_field"], "token2022_allowlist_extensions")

        # 4c. Non-empty insiderNetworks -> BLOCK
        rc_ins = _clean_rc(mint, insider_networks=[{"id": "net1", "size": 5}])
        res_ins = ver.verify_solana_meme("HARD", mint, dex_data=dex, rpc_data=_mock_rpc(mint), rugcheck_data=rc_ins, require_rugcheck=True)
        self.assertEqual(res_ins["decision"], "BLOCK")
        self.assertEqual(res_ins["failed_field"], "rugcheck_insider_networks")

        # 4d. Missing critical fields fail closed: found=False, top1_pct=None, top10_pct=None
        res_nf = ver.verify_solana_meme("HARD", mint, dex_data=dex, rpc_data=_mock_rpc(mint), rugcheck_data={"found": False}, require_rugcheck=True)
        self.assertEqual(res_nf["decision"], "BLOCK")
        self.assertEqual(res_nf["failed_field"], "rugcheck_indexed")

        res_t1 = ver.verify_solana_meme("HARD", mint, dex_data=dex, rpc_data=_mock_rpc(mint), rugcheck_data=_clean_rc(mint, top1_pct=None), require_rugcheck=True)
        self.assertEqual(res_t1["decision"], "BLOCK")
        self.assertEqual(res_t1["failed_field"], "rugcheck_top1_pct")

        res_t10 = ver.verify_solana_meme("HARD", mint, dex_data=dex, rpc_data=_mock_rpc(mint), rugcheck_data=_clean_rc(mint, top10_pct=None), require_rugcheck=True)
        self.assertEqual(res_t10["decision"], "BLOCK")
        self.assertEqual(res_t10["failed_field"], "rugcheck_top10_pct")


if __name__ == "__main__":
    unittest.main(verbosity=2)
