"""Unit & integration tests for Solana [COPY_SIGNAL] watcher, KOLscan refresh, safety gates, and /api/state."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

DESK_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(DESK_DIR))

import copy_signals
import smart_wallets
from db import DeskDB, load_settings
from agents.scout import ScoutAgent
from agents.verifier import VerifierAgent


def _mem_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    copy_signals.ensure_schema(conn)
    return conn


def _make_swap_tx(sig: str, ts: float, wallet: str, bought_mint: str, sol_spent: float, token_amt: float = 1000.0) -> dict:
    return {
        "signature": sig,
        "timestamp": ts,
        "feePayer": wallet,
        "fee": 5000,
        "tokenTransfers": [
            {
                "mint": bought_mint,
                "tokenAmount": token_amt,
                "fromUserAccount": "PoolAddr1111111111111111111111111111111111",
                "toUserAccount": wallet,
            }
        ],
        "nativeTransfers": [
            {
                "fromUserAccount": wallet,
                "toUserAccount": "PoolAddr1111111111111111111111111111111111",
                "amount": int(sol_spent * 1e9),
            }
        ],
        "accountData": [],
    }


def _sample_pair(price: float = 0.01, liq: float = 120_000.0, vol_1h: float = 60_000.0, vol_5m: float = 15_000.0, chg_5m: float = 3.0, buys: int = 20, sells: int = 5) -> dict:
    return {
        "baseToken": {"symbol": "TESTMEME"},
        "priceUsd": str(price),
        "liquidity": {"usd": liq},
        "pairCreatedAt": int((time.time() - 7200) * 1000),
        "priceChange": {"m5": chg_5m},
        "volume": {"m5": vol_5m, "h1": vol_1h},
        "txns": {"m5": {"buys": buys, "sells": sells}},
    }


class TestCopySignals(unittest.TestCase):
    def setUp(self):
        self.settings = load_settings()
        copy_signals._LAST_SEEN_SIG.clear()

    def test_buy_parsing_exclusions_dust_and_dedup(self):
        now = time.time()
        w1 = "W111111111111111111111111111111111111111111"
        meme_mint = "MEME111111111111111111111111111111111111111"
        txs = [
            # Excluded USDC buy -> must ignore
            _make_swap_tx("sig_usdc", now - 30, w1, "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", 2.0),
            # Excluded wSOL buy -> must ignore
            _make_swap_tx("sig_wsol", now - 25, w1, copy_signals.WSOL_MINT, 2.0),
            # Dust buy (0.05 SOL < 0.25) -> must ignore
            _make_swap_tx("sig_dust", now - 20, w1, meme_mint, 0.05),
            # Old buy outside 15m window -> must ignore
            _make_swap_tx("sig_old", now - 1500, w1, meme_mint, 1.5),
            # Valid buy
            _make_swap_tx("sig_good", now - 10, w1, meme_mint, 1.2),
            # Duplicate signature -> must deduplicate
            _make_swap_tx("sig_good", now - 10, w1, meme_mint, 1.2),
        ]
        buys = copy_signals.extract_wallet_buys_from_txs(txs, w1, cutoff_ts=now - 900, min_buy_sol=0.25)
        self.assertEqual(len(buys), 1)
        self.assertEqual(buys[0]["tx_sig"], "sig_good")
        self.assertEqual(buys[0]["mint"], meme_mint)
        self.assertAlmostEqual(buys[0]["sol_amount"], 1.2, places=3)

    def test_multi_vs_single_classification_and_rank_boosts(self):
        conn = _mem_conn()
        now = time.time()
        w1 = "DEdEW3SMPU2dCfXEcgj2YppmX9H3bnMDJaU4ctn2BQDQ"
        w2 = "8MaVa9kdt3NW4Q5HyNAm1X5LbR8PQRVDc1W8NMVK88D5"
        m_multi = "MULTI11111111111111111111111111111111111111"
        m_single = "SINGL11111111111111111111111111111111111111"

        tx_map = {
            w1: [
                _make_swap_tx("sig_m1", now - 60, w1, m_multi, 1.5),
                _make_swap_tx("sig_s1", now - 50, w1, m_single, 0.8),
            ],
            w2: [
                _make_swap_tx("sig_m2", now - 40, w2, m_multi, 2.0),
            ],
        }
        res = copy_signals.poll_watched_wallets(
            conn, self.settings, fetch_fn=lambda w: tx_map.get(w, []), now_ts=now
        )
        self.assertEqual(res["active_mints"], 2)
        self.assertEqual(res["new_buys"], 3)

        # Polling again with same txs must not double-count buys
        res2 = copy_signals.poll_watched_wallets(
            conn, self.settings, fetch_fn=lambda w: tx_map.get(w, []), now_ts=now + 5
        )
        self.assertEqual(res2["new_buys"], 0)

        active = copy_signals.get_active_copy_signals(conn, self.settings, now_ts=now + 5)
        self.assertEqual(active[m_multi]["entry_mode"], "multi_wallet")
        self.assertEqual(active[m_multi]["wallet_count"], 2)
        self.assertEqual(active[m_single]["entry_mode"], "single_wallet_breakout")
        self.assertEqual(active[m_single]["wallet_count"], 1)

        # Verify Scout rank boosts & breakout behavior
        with tempfile.TemporaryDirectory() as td:
            db = DeskDB(Path(td) / "test.db")
            scout = ScoutAgent(db, self.settings)

            # Flat 5m price (+0.2%): multi_wallet PASSES with 1.60x boost, single_wallet FAILS no_5m_breakout
            flat_pair = _sample_pair(chg_5m=0.2, vol_5m=3000.0)
            sig_multi = scout.evaluate_meme_pool("MULTI", m_multi, flat_pair, copy_signal=active[m_multi])
            self.assertTrue(sig_multi["passed"], f"multi_wallet should pass without 5m breakout: {sig_multi}")
            self.assertIn("[COPY_SIGNAL x2]", sig_multi["trigger_tag"])
            self.assertGreaterEqual(sig_multi["rank_score"], 1.60)

            sig_single_flat = scout.evaluate_meme_pool("SINGL", m_single, flat_pair, copy_signal=active[m_single])
            self.assertFalse(sig_single_flat["passed"])
            self.assertIn("no_5m_breakout", sig_single_flat["first_fail"])

            # Breakout 5m (+4.0%): single_wallet PASSES and gets 1.25x boost over baseline
            brk_pair = _sample_pair(chg_5m=4.0, vol_5m=20_000.0)
            sig_base = scout.evaluate_meme_pool("BASE", m_single, brk_pair)
            sig_single_brk = scout.evaluate_meme_pool("SINGL", m_single, brk_pair, copy_signal=active[m_single])
            self.assertTrue(sig_base["passed"])
            self.assertTrue(sig_single_brk["passed"])
            self.assertIn("[COPY_SIGNAL x1]", sig_single_brk["trigger_tag"])
            self.assertAlmostEqual(sig_single_brk["rank_score"], round(sig_base["rank_score"] * 1.25, 4), places=3)

    def test_kolscan_refresh_rejects_bots_and_preserves_existing_stats(self):
        conn = _mem_conn()
        now = time.time()
        existing_w = "DEdEW3SMPU2dCfXEcgj2YppmX9H3bnMDJaU4ctn2BQDQ"
        # Give existing wallet custom stats that must NOT be overwritten
        conn.execute(
            "UPDATE smart_wallets SET closed_trades=14, wins=9, net_pnl_usd=420.5 WHERE wallet=?",
            (existing_w,),
        )
        human_w = "HumAn111111111111111111111111111111111111111"
        bot_w = "BotTt111111111111111111111111111111111111111"
        conc_w = "ConCc111111111111111111111111111111111111111"

        payload = {
            "initLeaderboard": [
                {"wallet_address": existing_w, "name": "King Solomon", "wins": 10, "losses": 2, "profit": 50.0, "timeframe": 7},
                {"wallet_address": human_w, "name": "CleanHuman", "wins": 8, "losses": 3, "profit": 35.0, "timeframe": 7},
                {"wallet_address": bot_w, "name": "SpamBot", "wins": 50, "losses": 40, "profit": 90.0, "timeframe": 7},
                {"wallet_address": conc_w, "name": "OneHit", "wins": 1, "losses": 0, "profit": 80.0, "single_token_profit_share": 0.92, "timeframe": 7},
            ]
        }
        fake_html = f'<script>self.__next_f.push([1,{json.dumps(json.dumps(payload))}])</script>'
        rates = {human_w: 42.5, bot_w: 980.0, conc_w: 12.0}

        res = copy_signals.refresh_kolscan_wallets(
            conn, self.settings, force=True, fetch_html_fn=lambda: fake_html, rate_fn=lambda w: rates.get(w), now_ts=now
        )
        self.assertEqual(res["added"], 1)
        self.assertEqual(res["rejected_bots"], 1)
        self.assertEqual(res["rejected_concentration"], 1)

        # Verify clean human added as seed_watch
        h_row = conn.execute("SELECT source, qualified, is_bot, tx_per_day FROM smart_wallets WHERE wallet=?", (human_w,)).fetchone()
        self.assertIsNotNone(h_row)
        self.assertEqual(h_row["source"], "seed_watch")
        self.assertEqual(h_row["qualified"], 0)
        self.assertEqual(h_row["is_bot"], 0)
        self.assertAlmostEqual(h_row["tx_per_day"], 42.5, places=1)

        # Verify bot marked is_bot=1
        b_row = conn.execute("SELECT is_bot, qualified FROM smart_wallets WHERE wallet=?", (bot_w,)).fetchone()
        self.assertEqual(b_row["is_bot"], 1)
        self.assertEqual(b_row["qualified"], 0)

        # Verify existing wallet stats preserved
        ex_row = conn.execute("SELECT closed_trades, wins, net_pnl_usd FROM smart_wallets WHERE wallet=?", (existing_w,)).fetchone()
        self.assertEqual(ex_row["closed_trades"], 14)
        self.assertEqual(ex_row["wins"], 9)
        self.assertAlmostEqual(ex_row["net_pnl_usd"], 420.5, places=2)

        # Verify 24h throttle skips immediate second call
        res_skip = copy_signals.refresh_kolscan_wallets(
            conn, self.settings, force=False, fetch_html_fn=lambda: fake_html, rate_fn=lambda w: rates.get(w), now_ts=now + 60
        )
        self.assertTrue(res_skip["skipped"])

    def test_safety_gates_not_bypassed_by_copy_signal(self):
        self.settings.setdefault("optional_entry_filters", {})["use_meme_max_chase_filter"] = True  # optional filter: enable explicitly to test it
        with tempfile.TemporaryDirectory() as td:
            db = DeskDB(Path(td) / "test.db")
            scout = ScoutAgent(db, self.settings)
            verifier = VerifierAgent(db, self.settings)
            mint = "SAFE111111111111111111111111111111111111111"
            multi_cs = {
                "entry_mode": "multi_wallet",
                "wallet_count": 3,
                "labels": ["King Solomon", "xander", "Daumen"],
                "rank_boost": 1.60,
            }

            # 1. >25% 5m chase cap MUST still block multi_wallet copy signal
            chase_pair = _sample_pair(chg_5m=31.5)
            sig = scout.evaluate_meme_pool("CHASE", mint, chase_pair, copy_signal=multi_cs)
            self.assertFalse(sig["passed"])
            self.assertIn("max_5m_chase_exceeded", sig["first_fail"])

            # 2. Token-2022 transferFeeConfig MUST still block in Verifier
            fake_mint_info = {
                "found": True,
                "token_program": "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
                "mint_authority": None,
                "freeze_authority": None,
                "decimals": 6,
                "extensions": ["transferFeeConfig"],
            }
            pair = _sample_pair(chg_5m=3.0)
            pair["baseToken"] = {"symbol": "TAXCOIN", "address": mint}
            pair["pairAddress"] = "Pool111111111111111111111111111111111111111"
            pair["liquidity"] = {"usd": 120_000.0, "base": 100000.0, "quote": 400.0}
            fake_dex = {"mint": mint, "pairs": [pair], "fetched_at": time.time()}
            fake_rc = {"ok": True, "rugged": False, "top10_pct": 18.0, "top1_pct": 4.0, "dev_pct": 0.0, "lp_locked_pct": 95.0, "insider_networks": 0, "insider_supply_pct": 0.0, "token_extensions": ["transferFeeConfig"]}
            with patch("agents.verifier.solana_get_mint_info", return_value=fake_mint_info),                  patch("agents.verifier.rugcheck_report", return_value=fake_rc):
                ver = verifier.verify_solana_meme("TAXCOIN", mint, dex_data=fake_dex, require_rugcheck=True)
            self.assertEqual(ver["decision"], "BLOCK")
            self.assertEqual(ver["failed_field"], "token2022_allowlist_extensions")

    def test_api_state_includes_copy_signals(self):
        import server
        st = server.build_live_state()
        self.assertIn("copy_signals", st)
        cs = st["copy_signals"]
        for key in ("watched_wallets", "last_poll_ts", "total_detections", "kolscan_last_refresh_ts", "recent"):
            self.assertIn(key, cs)
        self.assertIsInstance(cs["recent"], list)


if __name__ == "__main__":
    unittest.main()
