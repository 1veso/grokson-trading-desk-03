"""Regression tests for the 10,000x Solana meme entry-price bug (USELESS / CLAUDIA)."""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE)
sys.path.insert(0, HERE)

import feeds
import run as runmod
from agents import cost as costmod
from agents.cost import CostGateAgent
from agents.monitor import MonitorAgent
from db import DeskDB, load_settings
from governor import RiskGovernor


LIVE_CFG = {
    "max_quote_age_s": 10,
    "liquid_full_cycle_bp": 30,
    "max_cost_share_of_reward": 0.20,
    "meme_max_cost_share_of_reward": 0.30,
    "meme_full_cycle_bp": 350,
    "meme_exit_impact_pct": 2.0,
}


class StubGate(CostGateAgent):
    def __init__(self):
        self.db = None
        self.settings = {"cost_gate": LIVE_CFG}
        self.cfg = LIVE_CFG

    def _record(self, lane, sym, size, *a):
        return {"lane": lane, "symbol": sym, "size_usd": size, "total_cycle_bp": a[-3], "passed": a[-2], "reason": a[-1]}


class TestMemeEntryPriceBug(unittest.TestCase):
    def test_dexscreener_token_filters_quote_token_pairs(self):
        claudia_mint = "2j5SaS7xy776qCBpyPQbZjyQSAtKiFgrwjfErthnW2ZM"
        fake_resp = mock.MagicMock()
        fake_resp.raise_for_status.return_value = None
        fake_resp.json.return_value = {
            "pairs": [
                {
                    "chainId": "solana",
                    "dexId": "pumpswap",
                    "baseToken": {"address": "57651PAVutNCTppbhuS35BQJzBBM4LqG1PxB9XDDNzS7", "symbol": "57651"},
                    "quoteToken": {"address": claudia_mint, "symbol": "CLAUDIA"},
                    "priceUsd": "100.59",
                    "liquidity": {"usd": 9999999.0},
                },
                {
                    "chainId": "solana",
                    "dexId": "pumpswap",
                    "baseToken": {"address": claudia_mint, "symbol": "CLAUDIA"},
                    "quoteToken": {"address": "So11111111111111111111111111111111111111112", "symbol": "SOL"},
                    "priceUsd": "0.01043",
                    "liquidity": {"usd": 481435.17},
                },
            ]
        }
        with mock.patch.object(feeds.SESSION, "get", return_value=fake_resp):
            out = feeds.dexscreener_token(claudia_mint)
        self.assertEqual(len(out["pairs"]), 1)
        self.assertEqual(out["pairs"][0]["baseToken"]["address"], claudia_mint)
        self.assertEqual(out["pairs"][0]["priceUsd"], "0.01043")

    def test_useless_and_claudia_10000x_blocked_immediately_without_resize(self):
        gate = StubGate()
        # USELESS: DexScreener hallucinated $1,172.28 while Jupiter buys 6,964.82 tokens (6 dec) for $828.34 (~$0.1189)
        calls = []
        def rt_useless(mint, size_usd):
            calls.append(size_usd)
            return {
                "ok": True,
                "size_usd": size_usd,
                "tokens_out": int(round((size_usd / 0.11893) * 10**6)),
                "round_trip_loss_bp": 45.0,
                "sell_impact_pct": 0.25,
            }
        with mock.patch.object(costmod, "jupiter_round_trip", rt_useless):
            res = gate.find_largest_passing_meme_size(
                "USELESS", "Dz9mQ9NzkBcCsuGPFJ3r1bS4wgqKMHBPiVuniW8Mbonk", 828.34,
                expected_price_usd=1172.28, decimals=6,
            )
        self.assertFalse(res["passed"])
        self.assertIn("price_decimal_mismatch", res["reason"])
        self.assertEqual(calls, [828.34], "Should abort immediately on price_decimal_mismatch without resize retries")

        # CLAUDIA: DexScreener hallucinated $103.31 while Jupiter buys 79,176.52 tokens (6 dec) for $828.34 (~$0.01046)
        def rt_claudia(mint, size_usd):
            return {
                "ok": True,
                "size_usd": size_usd,
                "tokens_out": int(round((size_usd / 0.010462) * 10**6)),
                "round_trip_loss_bp": 65.0,
                "sell_impact_pct": 0.77,
            }
        with mock.patch.object(costmod, "jupiter_round_trip", rt_claudia):
            res_c = gate.evaluate_meme_live(
                "CLAUDIA", "2j5SaS7xy776qCBpyPQbZjyQSAtKiFgrwjfErthnW2ZM", 828.34,
                expected_price_usd=103.31, decimals=6,
            )
        self.assertFalse(res_c["passed"])
        self.assertIn("price_decimal_mismatch", res_c["reason"])

    def test_non_6_decimal_tokens_match_and_mismatch_guards(self):
        gate = StubGate()
        for dec in (2, 5, 6, 8, 9):
            real_px = 0.05
            size_usd = 500.0
            tokens_out = int(round((size_usd / real_px) * (10 ** dec)))
            rt = lambda m, s, t=tokens_out: {"ok": True, "size_usd": s, "tokens_out": t, "round_trip_loss_bp": 40.0, "sell_impact_pct": 0.3}
            with mock.patch.object(costmod, "jupiter_round_trip", rt):
                ok = gate.evaluate_meme_live("TOK", "mint", size_usd, expected_price_usd=0.0505, decimals=dec)
                self.assertTrue(ok["passed"], f"dec={dec} failed: {ok}")
                self.assertAlmostEqual(ok["implied_buy_price"], real_px, places=6)

                too_high = gate.evaluate_meme_live("TOK", "mint", size_usd, expected_price_usd=0.11, decimals=dec)
                self.assertFalse(too_high["passed"])
                self.assertIn("price_decimal_mismatch", too_high["reason"])

                too_low = gate.evaluate_meme_live("TOK", "mint", size_usd, expected_price_usd=0.02, decimals=dec)
                self.assertFalse(too_low["passed"])
                self.assertIn("price_decimal_mismatch", too_low["reason"])

                no_dec = gate.evaluate_meme_live("TOK", "mint", size_usd, expected_price_usd=0.05, decimals=None)
                self.assertFalse(no_dec["passed"])
                self.assertEqual(no_dec["reason"], "price_decimal_mismatch:unknown_decimals")

    def test_execute_meme_candidate_blocks_mismatch_and_persists_decimals_for_monitor(self):
        with tempfile.TemporaryDirectory() as td:
            db = DeskDB(os.path.join(td, "desk.db"))
            settings = load_settings()
            settings["mode"] = "PAPER"
            settings["use_meme_confluence_filter"] = False
            with mock.patch.object(runmod, "DeskDB", return_value=db), \
                 mock.patch.object(runmod, "load_settings", return_value=settings):
                desk = runmod.TradingDeskDaemon()
            desk.tg = mock.MagicMock()

            cand_bad = {
                "symbol": "USELESS",
                "lane": "meme",
                "mint": "Dz9mQ9NzkBcCsuGPFJ3r1bS4wgqKMHBPiVuniW8Mbonk",
                "close_price": 1172.28,
                "signal_low": 1172.28 * 0.92,
                "breakout_high": 1172.28 * 0.99,
                "bar_ts": int(time.time() * 1000),
                "liquidity_usd": 2_730_000.0,
                "dex_data": {"pairs": [{"pairAddress": "POOL_USELESS"}]},
            }
            ver_ok = {"decision": "PASS", "evidence": {"decimals": 6, "pool": "POOL_USELESS", "rugcheck": {"creator": None, "top10_accounts": []}}}
            rt_real = lambda m, s: {"ok": True, "size_usd": s, "tokens_out": int(round((s / 0.1186) * 10**6)), "round_trip_loss_bp": 45.0, "sell_impact_pct": 0.3}

            with mock.patch.object(desk.verifier, "verify_solana_meme", return_value=ver_ok), \
                 mock.patch.object(runmod.smart_wallets, "check_confluence", return_value={"passed": True, "buyers": 10, "distinct_buyers": 10, "min_distinct_buyers": 3, "smart_hits": 0, "boost_mult": 1.0, "tag": "", "note": "ok"}), \
                 mock.patch.object(runmod, "solana_wallet_snapshot", return_value={"mint": cand_bad["mint"], "creator": None, "dev0": 0.0, "dev0_pct": 0.0, "holders0": {}, "liq0": 2_730_000.0}), \
                 mock.patch.object(desk, "_refresh_macro_regime", return_value={"regime": "NEUTRAL"}), \
                 mock.patch.object(costmod, "jupiter_round_trip", rt_real):
                opened = desk._execute_meme_candidate(cand_bad)
            self.assertFalse(opened, "10,000x price mismatch must NEVER open a position")
            self.assertEqual(len(desk.monitor.active_positions), 0)

            # Now test a valid 9-decimal meme: opens, stores decimals=9 in wallet_snap_json, monitor uses decimals=9
            cand_good = {
                "symbol": "NINEDEC",
                "lane": "meme",
                "mint": "9DecMint111111111111111111111111111111111111",
                "close_price": 0.025,
                "signal_low": 0.025 * 0.92,
                "breakout_high": 0.025 * 0.99,
                "bar_ts": int(time.time() * 1000),
                "liquidity_usd": 350_000.0,
                "dex_data": {"pairs": [{"pairAddress": "POOL_9DEC"}]},
            }
            ver_9 = {"decision": "PASS", "evidence": {"decimals": 9, "pool": "POOL_9DEC", "rugcheck": {"creator": None, "top10_accounts": []}}}
            rt_9 = lambda m, s: {"ok": True, "size_usd": s, "tokens_out": int(round((s / 0.0251) * 10**9)), "round_trip_loss_bp": 45.0, "sell_impact_pct": 0.3}

            with mock.patch.object(desk.verifier, "verify_solana_meme", return_value=ver_9), \
                 mock.patch.object(runmod.smart_wallets, "check_confluence", return_value={"passed": True, "buyers": 10, "distinct_buyers": 10, "min_distinct_buyers": 3, "smart_hits": 0, "boost_mult": 1.0, "tag": "", "note": "ok"}), \
                 mock.patch.object(runmod, "solana_wallet_snapshot", return_value={"mint": cand_good["mint"], "creator": None, "dev0": 0.0, "dev0_pct": 0.0, "holders0": {}, "liq0": 350_000.0}), \
                 mock.patch.object(desk, "_refresh_macro_regime", return_value={"regime": "NEUTRAL"}), \
                 mock.patch.object(costmod, "jupiter_round_trip", rt_9):
                opened_good = desk._execute_meme_candidate(cand_good)
            self.assertTrue(opened_good)
            self.assertEqual(len(desk.monitor.active_positions), 1)
            pos = next(iter(desk.monitor.active_positions.values()))
            snap = json.loads(pos["wallet_snap_json"])
            self.assertEqual(snap["decimals"], 9)
            self.assertEqual(snap["pool"], "POOL_9DEC")

            seen_dec = []
            def fake_sell(mint, qty_ui, decimals=6, timeout=3.5):
                seen_dec.append(decimals)
                return {"price": 0.0252, "quote_source": "jupiter_live"}
            desk.monitor._jupiter_sell_quote_fn = fake_sell
            px, src = desk.monitor._resolve_meme_paper_exit_price(pos, 0.0250)
            self.assertEqual(seen_dec, [9])
            self.assertEqual(src, "jupiter_live")
            self.assertAlmostEqual(px, 0.0252)

    def test_monitor_liquidity_pulled_two_strike_guard_on_healthy_pool(self):
        with tempfile.TemporaryDirectory() as td:
            db = DeskDB(os.path.join(td, "desk.db"))
            settings = load_settings()
            gov = RiskGovernor(db, settings)
            mon = MonitorAgent(db, gov, settings)
            snap = {"mint": "MINT1", "liq0": 500_000.0, "decimals": 6}
            with db.connect() as conn:
                conn.execute(
                    """INSERT INTO positions (id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                       entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct,
                       bars_held, max_bars, stop_cloid, rule_hash, status, fees_usd, funding_usd, slippage_usd, wallet_snap_json)
                       VALUES ('P1','T1',?,'meme','solana','TEST','meme','LONG',0.10,0.092,0.12,0.008,1000,100,8,0.0008,0,12,NULL,'v1','OPEN',0.25,0,0,?)""",
                    (time.time(), json.dumps(snap)),
                )
            mon.rebuild_state()
            mon._jupiter_sell_quote_fn = lambda *a, **kw: None

            # Strike 1 on healthy pool ($200k >= $20k min_liq): should NOT liquidate immediately
            self.assertIsNone(mon.check_meme_tripwires("P1", 0.10, 200_000.0))
            self.assertIn("P1", mon.active_positions)

            # Recovery resets strike counter
            self.assertIsNone(mon.check_meme_tripwires("P1", 0.10, 480_000.0))
            self.assertIsNone(mon.check_meme_tripwires("P1", 0.10, 200_000.0))
            self.assertIn("P1", mon.active_positions)

            # Second consecutive drop closes with LIQUIDITY_PULLED
            evt = mon.check_meme_tripwires("P1", 0.10, 200_000.0)
            self.assertIsNotNone(evt)
            self.assertEqual(evt["exit_reason"], "LIQUIDITY_PULLED")

            # Real rug pull (liq < meme_liq_min) still closes on strike 1!
            with db.connect() as conn:
                conn.execute(
                    """INSERT INTO positions (id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                       entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct,
                       bars_held, max_bars, stop_cloid, rule_hash, status, fees_usd, funding_usd, slippage_usd, wallet_snap_json)
                       VALUES ('P2','T2',?,'meme','solana','RUG','meme','LONG',0.10,0.092,0.12,0.008,1000,100,8,0.0008,0,12,NULL,'v1','OPEN',0.25,0,0,?)""",
                    (time.time(), json.dumps(snap)),
                )
            mon.rebuild_state()
            evt2 = mon.check_meme_tripwires("P2", 0.05, 5_000.0)
            self.assertIsNotNone(evt2)
            self.assertEqual(evt2["exit_reason"], "LIQUIDITY_PULLED")


if __name__ == "__main__":
    unittest.main()
