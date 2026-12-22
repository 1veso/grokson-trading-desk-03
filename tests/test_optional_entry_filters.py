"""Optional entry filters: OFF = original 10-spec baseline; each toggle re-enables ONLY its own filter; core safety stays ON."""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE / "tests"))

from db import DeskDB, load_settings, opt_filter, OPTIONAL_ENTRY_FILTERS
from agents.scout import ScoutAgent
from agents.verifier import VerifierAgent
from agents.cost import CostGateAgent
from governor import RiskGovernor, group_for_symbol
from test_cross_desk_edges import _mock_dex, _mock_rpc, _clean_rc

BASE = load_settings(HERE / "settings.yaml")
MINT = "MintOptFilt11111111111111111111111111111111"


def cfg(**on):
    s = copy.deepcopy(BASE)
    for k in OPTIONAL_ENTRY_FILTERS:
        s["optional_entry_filters"][k] = False
    for k, v in on.items():
        s["optional_entry_filters"][k] = v
    return s


def perp_bars(signal, age_s=10.0):
    now = int(time.time() * 1000)
    bars = []
    for i in range(20):
        t = now - (21 - i) * 300_000
        bars.append({"t": t - 300_000, "T": t - 300_000 + 299_999 - 600_000, "o": 99.5, "h": 100.0, "l": 99.0, "c": 99.5, "v": 100.0})
    o, h, l, c = signal
    T = now - int(age_s * 1000)
    bars.append({"t": T - 300_000, "T": T, "o": o, "h": h, "l": l, "c": c, "v": 300.0})
    return bars


GOOD = (99.5, 101.0, 99.4, 100.9)
PERP_CASES = {
    # toggle: (bars signal, extra kwargs, expected first_fail prefix)
    "reject_late_breakouts": (GOOD, {"age_s": 120.0}, {}, "late_breakout"),
    "perp_htf_trend_filter": (GOOD, {}, {"htf": {"close": 90.0, "ema20": 95.0, "ema50": 100.0}}, "htf_counter_trend"),
    "use_perp_min_body_ratio": ((100.8, 101.0, 99.4, 100.9), {}, {}, "weak_candle_body"),
    "use_perp_min_close_strength": ((99.5, 102.0, 99.4, 100.5), {}, {}, "weak_close_strength"),
    "use_perp_min_breakout_bp": ((99.5, 100.1, 99.45, 100.05), {}, {}, "weak_breakout_margin"),
    "use_perp_max_adverse_funding": (GOOD, {}, {"funding_rate_hourly": 0.001}, "crowded_funding"),
}


def meme_pair(age_min=120.0, m5=5.0, buys=10, sells=2, h1=12000.0):
    return {"baseToken": {"symbol": "OPTT", "address": MINT}, "liquidity": {"usd": 80000.0},
            "pairCreatedAt": (time.time() - age_min * 60) * 1000.0, "priceUsd": "0.01",
            "priceChange": {"m5": m5}, "volume": {"m5": h1 / 4.0, "h1": h1}, "txns": {"m5": {"buys": buys, "sells": sells}}}


MEME_SCOUT_CASES = {
    "use_meme_pool_age_filter": ({"age_min": 20.0}, "young_pool"),
    "use_meme_buy_ratio_filter": ({"buys": 6, "sells": 10}, "weak_buyer_flow"),
    "use_meme_vol_1h_filter": ({"h1": 1500.0}, "low_meme_vol_1h"),
    "use_meme_max_chase_filter": ({"m5": 31.0}, "max_5m_chase_exceeded"),
}

VERIFIER_CASES = {
    "use_meme_max_insiders_filter": ({"insiders": 3, "insider_networks": [{"id": "n", "size": 9}]}, None, "rugcheck_insiders"),
    "use_meme_max_top1_filter": ({"top1_pct": 18.0}, None, "rugcheck_top1_pct"),
    "use_meme_pool_age_filter": ({}, 20.0, "pool_age_min"),
}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.tmp.cleanup()


class TestDefaults(Base):
    def test_settings_paper_and_all_optional_off(self):
        self.assertEqual(BASE["mode"], "PAPER")
        for k in OPTIONAL_ENTRY_FILTERS:
            self.assertIn(k, BASE["optional_entry_filters"], k)
            if k in ("perp_htf_trend_filter", "use_btc_htf_trend_gate", "use_short_pullback_ema", "use_perp_adx_chop_filter", "use_perp_anti_wick_filter", "use_perp_fresh_signal_only", "use_perp_tight_slippage"):
                self.assertTrue(opt_filter(BASE, k), k)
            else:
                self.assertFalse(opt_filter(BASE, k), k)
        self.assertTrue(opt_filter(BASE, "use_rugcheck_no_danger"))
        self.assertTrue(opt_filter(BASE, "use_token2022_extension_filter"))
        # thresholds preserved for later re-enable
        sc, tw = BASE["scout"], BASE["meme_tripwires"]
        self.assertEqual(float(sc["perp_min_breakout_bp"]), 10.0)
        self.assertEqual(float(sc["perp_min_body_ratio"]), 0.45)
        self.assertEqual(float(sc["perp_min_close_strength"]), 0.60)
        self.assertEqual(float(sc["perp_max_adverse_funding_bp"]), 1.5)
        self.assertEqual(float(sc["meme_min_buy_ratio"]), 0.58)
        self.assertEqual(int(sc["meme_min_buys_5m"]), 5)
        self.assertEqual(float(sc["meme_pool_age_min"]), 60)
        self.assertEqual(int(tw["max_insiders"]), 1)
        self.assertEqual(float(tw["max_top1_pct"]), 10.0)
        self.assertEqual(int(BASE["meme_confluence"]["min_distinct_buyers"]), 2)
        self.assertEqual(float(BASE["meme_no_rebuy_after_exit_hours"]), 24)
        self.assertEqual(int(sc["perp_min_24h_vol_usd"]), 5_000_000)
        self.assertEqual(int(sc["perp_universe_size"]), 30)

    def test_omitted_block_defaults(self):
        s = copy.deepcopy(BASE); s.pop("optional_entry_filters")
        s["scout"].pop("perp_htf_trend_filter", None); s["scout"].pop("reject_late_breakouts", None)
        for k in OPTIONAL_ENTRY_FILTERS:
            self.assertFalse(opt_filter(s, k), k)
        self.assertTrue(opt_filter(s, "use_rugcheck_no_danger"))
        self.assertTrue(opt_filter(s, "use_token2022_extension_filter"))


class TestPerpFilters(Base):
    def _eval(self, s, case):
        sig, bkw, kw, _ = case
        return ScoutAgent(self.db, s).evaluate_bars("BTC", perp_bars(sig, **bkw), lane="perp", spread_bp=1.0,
                                                    vol_24h_usd=50_000_000.0, **kw)

    def test_each_perp_filter_off_passes_on_blocks(self):
        for tog, case in PERP_CASES.items():
            with self.subTest(tog=tog):
                off = self._eval(cfg(), case)
                self.assertTrue(off["passed"], f"{tog} OFF should pass: {off['first_fail']}")
                on = self._eval(cfg(**{tog: True}), case)
                self.assertFalse(on["passed"])
                self.assertTrue(str(on["first_fail"]).startswith(case[3]), on["first_fail"])
                # other toggles ON (except this one) don't catch it
                others = {k: True for k in PERP_CASES if k != tog}
                if tog in ("use_perp_min_body_ratio", "use_perp_min_close_strength", "use_perp_min_breakout_bp"):
                    continue  # candle-shape cases overlap by construction
                sig, bkw, kw, why = case
                kw2 = dict({"htf": {"close": 102.0, "ema20": 100.0, "ema50": 99.0}}, **kw)
                self.assertTrue(self._eval(cfg(**others), (sig, bkw, kw2, why))["passed"], tog)

    def test_core_perp_gates_still_block(self):
        s = cfg()
        sc = ScoutAgent(self.db, s)
        self.assertTrue(sc.evaluate_bars("BTC", perp_bars(GOOD), spread_bp=50.0, vol_24h_usd=5e7)["first_fail"].startswith("wide_spread"))
        self.assertTrue(sc.evaluate_bars("BTC", perp_bars(GOOD), spread_bp=1.0, vol_24h_usd=1e6)["first_fail"].startswith("low_24h_vol"))
        self.assertTrue(sc.evaluate_bars("BTC", perp_bars(GOOD), spread_bp=1.0, vol_24h_usd=5e7, quote_age_s=30)["first_fail"].startswith("stale_quote"))


class TestMemeScoutFilters(Base):
    def test_each_meme_scout_filter(self):
        for tog, (kw, reason) in MEME_SCOUT_CASES.items():
            with self.subTest(tog=tog):
                off = ScoutAgent(self.db, cfg()).evaluate_meme_pool("OPTT", MINT, meme_pair(**kw))
                self.assertTrue(off["passed"], f"{tog} OFF: {off['first_fail']}")
                on = ScoutAgent(self.db, cfg(**{tog: True})).evaluate_meme_pool("OPTT", MINT, meme_pair(**kw))
                self.assertFalse(on["passed"]); self.assertIn(reason, on["first_fail"])

    def test_core_meme_liquidity_floor(self):
        p = meme_pair(); p["liquidity"]["usd"] = 5000.0
        self.assertIn("low_meme_liq", ScoutAgent(self.db, cfg()).evaluate_meme_pool("OPTT", MINT, p)["first_fail"])


class TestVerifierFilters(Base):
    def _v(self, s, rc_over=None, age_min=None, rpc=None, dex_over=None):
        dex = _mock_dex("OPTT", MINT)
        if age_min is not None:
            dex["pairs"][0]["pairCreatedAt"] = (time.time() - age_min * 60) * 1000.0
        if dex_over:
            dex["pairs"][0].update(dex_over)
        return VerifierAgent(self.db, s).verify_solana_meme("OPTT", MINT, dex_data=dex, rpc_data=rpc or _mock_rpc(MINT),
                                                            rugcheck_data=_clean_rc(MINT, **(rc_over or {})), require_rugcheck=True)

    def test_each_verifier_filter(self):
        for tog, (rc, age, field) in VERIFIER_CASES.items():
            with self.subTest(tog=tog):
                self.assertEqual(self._v(cfg(), rc, age)["decision"], "PASS", tog)
                on = self._v(cfg(**{tog: True}), rc, age)
                self.assertEqual(on["decision"], "BLOCK"); self.assertEqual(on["failed_field"], field)

    def test_insider_networks_supply_cap_optional(self):
        rc = {"insider_networks": [{"id": "n"}], "insider_supply_pct": 40.0}
        self.assertEqual(self._v(cfg(), rc)["decision"], "PASS")
        on = self._v(cfg(use_meme_max_insiders_filter=True), rc)
        self.assertEqual(on["failed_field"], "rugcheck_insider_networks")

    def test_chase_in_verifier_optional(self):
        self.assertEqual(self._v(cfg(), dex_over={"priceChange": {"m5": 40.0}})["decision"], "PASS")
        self.assertEqual(self._v(cfg(use_meme_max_chase_filter=True), dex_over={"priceChange": {"m5": 40.0}})["failed_field"], "max_5m_chase_exceeded")

    def test_core_safety_blocks_with_all_optional_off(self):
        s = cfg()
        bad_mint = _mock_rpc(MINT); bad_mint["mint_authority"] = "Auth111"
        self.assertEqual(self._v(s, rpc=bad_mint)["failed_field"], "mint_authority_revoked")
        bad_freeze = _mock_rpc(MINT); bad_freeze["freeze_authority"] = "Frz111"
        self.assertEqual(self._v(s, rpc=bad_freeze)["failed_field"], "freeze_authority_revoked")
        self.assertEqual(self._v(s, {"lp_locked_pct": 5.0})["failed_field"], "rugcheck_lp_locked")
        self.assertEqual(self._v(s, {"rugged": True})["failed_field"], "rugcheck_not_rugged")
        self.assertEqual(self._v(s, {"danger": [{"name": "Honeypot"}]})["failed_field"], "rugcheck_no_danger")
        self.assertEqual(self._v(s, {"top10_pct": 80.0})["failed_field"], "rugcheck_top10_pct")
        self.assertEqual(self._v(s, {"dev_pct": 30.0})["failed_field"], "rugcheck_dev_pct")
        t22 = self._v(s, {"token_extensions": ["transferHook"]})
        self.assertEqual(t22["failed_field"], "token2022_allowlist_extensions")
        self.assertEqual(self._v(s, {"found": False})["failed_field"] if False else VerifierAgent(self.db, s).verify_solana_meme(
            "OPTT", MINT, dex_data=_mock_dex("OPTT", MINT), rpc_data=_mock_rpc(MINT), rugcheck_data={"found": False}, require_rugcheck=True)["failed_field"], "rugcheck_indexed")


class TestGovernorAndCost(Base):
    def _closed_meme(self, sym, ago):
        now = time.time()
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO positions (id, ticket_id, opened_at, closed_at, lane, venue, symbol, group_name, side,
                   entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct,
                   bars_held, max_bars, rule_hash, status, exit_reason, exit_price, wallet_snap_json)
                   VALUES (?, ?, ?, ?, 'meme', 'jupiter', ?, ?, 'LONG', 1.0, 0.9, 1.2, 0.1, 100.0, 100.0, 10.0, 0.01,
                   2, 12, 'test', 'CLOSED', 'STOP', 0.9, ?)""",
                ("p1", "t-p1", now - ago - 600, now - ago, sym, group_for_symbol(sym, "meme"), json.dumps({"mint": MINT})))

    def test_rebuy_cooldown_optional(self):
        self._closed_meme("OPTT", 3600)
        kf = Path(self.tmp.name) / "KILL"
        self.assertIsNone(RiskGovernor(self.db, cfg(), kill_file=kf).can_open_symbol("OPTT", "meme", mint=MINT))
        self.assertIsNotNone(RiskGovernor(self.db, cfg(use_meme_rebuy_cooldown=True), kill_file=kf).can_open_symbol("OPTT", "meme", mint=MINT))

    def test_governor_core_blocks(self):
        kf = Path(self.tmp.name) / "KILL"
        kf.write_text("1")
        self.assertEqual(RiskGovernor(self.db, cfg(), kill_file=kf).can_open_symbol("BTC", "perp", "LONG"), "kill_switch_engaged")
        kf.unlink()
        self.db.set_meta("breaker_daily_loss", "1")
        self.assertEqual(RiskGovernor(self.db, cfg(), kill_file=kf).can_open_symbol("BTC", "perp", "LONG"), "daily_loss_paused")

    def test_cost_gate_still_blocks(self):
        s = cfg()
        class G(CostGateAgent):
            def __init__(self):
                self.db = None; self.settings = s; self.cfg = s["cost_gate"]
            def _record(self, lane, sym, size, *a):
                return {"passed": a[-2], "reason": a[-1]}
        stale = {"fetched_at": time.time() - 30, "mid": 100.0, "best_ask": 100.01, "best_bid": 99.99, "spread_bp": 2.0,
                 "asks": [(100.01, 1000.0)], "bids": [(99.99, 1000.0)]}
        self.assertTrue(G().evaluate_perp("BTC", stale, 500, reward_bp=200)["reason"].startswith("stale_quote"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
