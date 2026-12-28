"""Unit tests for G1 Hybrid Perp Strategy, closed 1h HTF trend, exit tuning, and all 4 code bugfixes."""
from __future__ import annotations

import copy
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import feeds
from db import DeskDB, load_settings, opt_filter
from governor import RiskGovernor
from agents.scout import ScoutAgent, compute_ema_series
from agents.cost import CostGateAgent
from agents.planner import PlannerAgent
from agents.monitor import MonitorAgent


BASE = load_settings()
BASE["scout"]["perp_allow_shorts"] = True  # these tests cover the G1 Hybrid short path explicitly


def _make_1h_bars(closes, include_unclosed_last=False, unclosed_close=None):
    now_ms = int(time.time() * 1000)
    bars = []
    n = len(closes)
    for i, c in enumerate(closes):
        # Strictly closed bars ending at least 10s ago
        close_ms = now_ms - (n - i) * 3_600_000 - 10_000
        open_ms = close_ms - 3_599_999
        bars.append({"t": open_ms, "T": close_ms, "o": c, "h": c * 1.005, "l": c * 0.995, "c": c, "v": 1000.0})
    if include_unclosed_last:
        open_ms = now_ms - 600_000  # opened 10m ago
        close_ms = open_ms + 3_599_999  # closes in ~50m (unclosed!)
        uc = unclosed_close if unclosed_close is not None else closes[-1]
        bars.append({"t": open_ms, "T": close_ms, "o": uc, "h": uc * 1.01, "l": uc * 0.99, "c": uc, "v": 200.0})
    return bars


def _make_long_breakout_bars(count=40):
    now_ms = int(time.time() * 1000)
    bars = []
    px = 100.0
    for i in range(count):
        T = now_ms - (count + 1 - i) * 900_000
        o = px
        c = px + 0.5
        bars.append({"t": T - 900_000, "T": T, "o": o, "h": c + 0.1, "l": o - 0.1, "c": c, "v": 100.0})
        px = c
    T_sig = now_ms - 10_000
    bars.append({"t": T_sig - 900_000, "T": T_sig, "o": px, "h": px + 1.5, "l": px - 0.05, "c": px + 1.4, "v": 300.0})
    return bars


def _make_short_ema20_pullback_bars(count=40):
    """Downtrending 15m bars followed by a bounce into EMA20 and a bearish rejection bar closing below prev_low."""
    now_ms = int(time.time() * 1000)
    bars = []
    px = 150.0
    for i in range(count - 1):
        T = now_ms - (count + 1 - i) * 900_000
        o = px
        c = px - 0.6
        bars.append({"t": T - 900_000, "T": T, "o": o, "h": o + 0.15, "l": c - 0.15, "c": c, "v": 100.0})
        px = c
    # Compute EMA20 on current closed bars so we can craft an exact touch-and-reject bar
    ema_now = compute_ema_series([b["c"] for b in bars], 20)[-1]
    # Prev bar bounces close to EMA20
    T_prev = now_ms - 910_000
    prev_l = px - 0.1
    bars.append({"t": T_prev - 900_000, "T": T_prev, "o": px, "h": ema_now + 0.2, "l": prev_l, "c": ema_now - 0.3, "v": 100.0})
    # Signal bar touches EMA20 (high >= ema20), closes bearish (< open, < ema20, < prev_l), minimal lower wick
    T_sig = now_ms - 10_000
    sig_o = ema_now - 0.1
    sig_h = ema_now + 0.3
    sig_c = prev_l - 0.8
    sig_l = sig_c - 0.05
    bars.append({"t": T_sig - 900_000, "T": T_sig, "o": sig_o, "h": sig_h, "l": sig_l, "c": sig_c, "v": 90.0})
    return bars


def _make_raw_breakdown_short_bars(count=40):
    """Downtrending bars that break below L20 well below EMA20 (no bounce to EMA20)."""
    now_ms = int(time.time() * 1000)
    bars = []
    px = 150.0
    for i in range(count):
        T = now_ms - (count + 1 - i) * 900_000
        o = px
        c = px - 0.8
        bars.append({"t": T - 900_000, "T": T, "o": o, "h": o + 0.1, "l": c - 0.1, "c": c, "v": 100.0})
        px = c
    T_sig = now_ms - 10_000
    # Well below EMA20, breaks 20-bar low cleanly
    bars.append({"t": T_sig - 900_000, "T": T_sig, "o": px, "h": px + 0.1, "l": px - 2.0, "c": px - 1.9, "v": 300.0})
    return bars


class TestSettingsAndSafety(unittest.TestCase):
    def test_settings_yaml_g1_defaults_and_safety(self):
        s = load_settings()
        self.assertEqual(s["mode"], "PAPER")
        self.assertEqual(int(s["max_same_side_perps"]), 3)
        sc = s["scout"]
        self.assertEqual(sc["perp_timeframe"], "5m")
        self.assertEqual(int(sc["preceding_bars"]), 20)
        self.assertAlmostEqual(float(sc["perp_stop_min_pct"]), 0.010, places=6)
        self.assertAlmostEqual(float(sc["perp_stop_max_pct"]), 0.030, places=6)
        self.assertAlmostEqual(float(sc["perp_atr_stop_mult"]), 1.5, places=6)
        self.assertAlmostEqual(float(sc["meme_stop_pct"]), 0.06, places=6)
        self.assertEqual(int(s["exits"]["time_bars"]), 24)
        self.assertAlmostEqual(float(s["hl_taker_fee_bp"]), 4.5, places=6)

        # Optional filters
        self.assertTrue(opt_filter(s, "perp_htf_trend_filter"))
        self.assertTrue(opt_filter(s, "use_btc_htf_trend_gate"))
        self.assertTrue(opt_filter(s, "use_short_pullback_ema"))
        self.assertTrue(opt_filter(s, "use_perp_adx_chop_filter"))
        self.assertTrue(opt_filter(s, "use_perp_anti_wick_filter"))

        # Exit tuning (S8): early cuts OFF, midway OFF, profit-aware time stop ON
        pe = s["perp_exit"]
        self.assertFalse(bool(pe["use_failed_breakout_exit"]))
        self.assertFalse(bool(pe["use_early_stall_exit"]))
        self.assertFalse(bool(pe["use_midway_risk_reduction"]))
        self.assertTrue(bool(pe["profit_aware_time_exit"]))
        self.assertAlmostEqual(float(pe["midway_reduce_r"]), 0.65, places=6)
        self.assertAlmostEqual(float(pe["midway_stop_r"]), -0.35, places=6)


class TestClosedHtfTrend(unittest.TestCase):
    def setUp(self):
        feeds._HTF_CACHE.clear()

    def test_drops_unclosed_live_bar_and_computes_up_down_neutral(self):
        # 60 closed bars trending UP, plus 1 unclosed crash bar that MUST be dropped
        up_closes = [100.0 + i * 0.5 for i in range(60)]
        bars_up = _make_1h_bars(up_closes, include_unclosed_last=True, unclosed_close=50.0)
        with mock.patch.object(feeds, "hl_candles", return_value=bars_up):
            res = feeds.hl_htf_trend("BTC", ttl_s=0.0)
        self.assertIsNotNone(res)
        self.assertTrue(res["closed_bars_used"])
        self.assertEqual(res["n"], 60)
        self.assertEqual(res["trend"], "UP")
        self.assertGreater(res["close"], res["ema20"])
        self.assertGreater(res["ema20"], res["ema20_prev3"])
        self.assertGreater(res["ema20_slope_bp"], 0.0)
        self.assertIn("ema50", res)

        # 60 closed bars trending DOWN, plus 1 unclosed pump bar that MUST be dropped
        dn_closes = [200.0 - i * 0.5 for i in range(60)]
        bars_dn = _make_1h_bars(dn_closes, include_unclosed_last=True, unclosed_close=300.0)
        with mock.patch.object(feeds, "hl_candles", return_value=bars_dn):
            res_dn = feeds.hl_htf_trend("ETH", ttl_s=0.0)
        self.assertEqual(res_dn["trend"], "DOWN")
        self.assertLess(res_dn["close"], res_dn["ema20"])
        self.assertLess(res_dn["ema20"], res_dn["ema20_prev3"])
        self.assertLess(res_dn["ema20_slope_bp"], 0.0)

        # Flat / conflicting slope -> NEUTRAL
        flat_closes = [100.0 for _ in range(60)]
        bars_flat = _make_1h_bars(flat_closes, include_unclosed_last=False)
        with mock.patch.object(feeds, "hl_candles", return_value=bars_flat):
            res_flat = feeds.hl_htf_trend("SOL", ttl_s=0.0)
        self.assertEqual(res_flat["trend"], "NEUTRAL")


class TestG1HybridScout(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "t.db")
        self.s = copy.deepcopy(BASE)
        self.scout = ScoutAgent(self.db, self.s)

    def tearDown(self):
        self.tmp.cleanup()

    def test_g1_long_breakout_requires_coin_and_btc_1h_up(self):
        bars = _make_long_breakout_bars(40)
        up = {"trend": "UP", "close": 120.0, "ema20": 115.0, "ema50": 110.0}
        dn = {"trend": "DOWN", "close": 80.0, "ema20": 85.0, "ema50": 90.0}
        neu = {"trend": "NEUTRAL", "close": 100.0, "ema20": 100.0, "ema50": 100.0}

        r_ok = self.scout.evaluate_bars("SOL", bars, lane="perp", spread_bp=1.0, vol_24h_usd=50e6, htf=up, btc_htf_trend=up)
        self.assertTrue(r_ok["passed"], r_ok["first_fail"])
        self.assertEqual(r_ok["side"], "LONG")
        self.assertEqual(r_ok["entry_setup"], "LONG_BREAKOUT")

        r_btc_dn = self.scout.evaluate_bars("SOL", bars, lane="perp", spread_bp=1.0, vol_24h_usd=50e6, htf=up, btc_htf_trend=dn)
        self.assertFalse(r_btc_dn["passed"])
        self.assertTrue(str(r_btc_dn["first_fail"]).startswith("btc_htf_mismatch"), r_btc_dn["first_fail"])

        r_btc_neu = self.scout.evaluate_bars("SOL", bars, lane="perp", spread_bp=1.0, vol_24h_usd=50e6, htf=up, btc_htf_trend=neu)
        self.assertFalse(r_btc_neu["passed"])
        self.assertTrue(str(r_btc_neu["first_fail"]).startswith("btc_htf_mismatch"), r_btc_neu["first_fail"])

    def test_g1_short_pullback_ema20_passes_and_does_not_chase_breakdown(self):
        up = {"trend": "UP", "close": 120.0, "ema20": 115.0, "ema50": 110.0}
        dn = {"trend": "DOWN", "close": 80.0, "ema20": 85.0, "ema50": 90.0}

        # Pullback-to-EMA20 bearish rejection passes when coin & BTC 1h are DOWN
        pb_bars = _make_short_ema20_pullback_bars(40)
        r_ok = self.scout.evaluate_bars("SOL", pb_bars, lane="perp", spread_bp=1.0, vol_24h_usd=50e6, htf=dn, btc_htf_trend=dn)
        self.assertTrue(r_ok["passed"], r_ok["first_fail"])
        self.assertEqual(r_ok["side"], "SHORT")
        self.assertEqual(r_ok["entry_setup"], "SHORT_EMA20_PULLBACK")

        # Blocked when BTC 1h is UP
        r_btc_up = self.scout.evaluate_bars("SOL", pb_bars, lane="perp", spread_bp=1.0, vol_24h_usd=50e6, htf=dn, btc_htf_trend=up)
        self.assertFalse(r_btc_up["passed"])
        self.assertTrue(str(r_btc_up["first_fail"]).startswith("btc_htf_mismatch"), r_btc_up["first_fail"])

        # Raw breakdown low well below EMA20 is NOT chased when use_short_pullback_ema is True
        bd_bars = _make_raw_breakdown_short_bars(40)
        r_bd = self.scout.evaluate_bars("SOL", bd_bars, lane="perp", spread_bp=1.0, vol_24h_usd=50e6, htf=dn, btc_htf_trend=dn)
        self.assertFalse(r_bd["passed"])
        self.assertTrue(str(r_bd["first_fail"]).startswith("no_breakout"), r_bd["first_fail"])

    def test_bugfix4_meme_stop_pct_8_percent(self):
        pair = {
            "baseToken": {"symbol": "M8STOP", "address": "Mint1111111111111111111111111111111111111111"},
            "liquidity": {"usd": 80000.0},
            "pairCreatedAt": (time.time() - 120 * 60) * 1000.0,
            "priceUsd": "1.0",
            "priceChange": {"m5": 5.0},
            "volume": {"m5": 2500.0, "h1": 10000.0},
            "txns": {"m5": {"buys": 10, "sells": 2}},
        }
        res = self.scout.evaluate_meme_pool("M8STOP", "Mint1111111111111111111111111111111111111111", pair)
        self.assertAlmostEqual(res["signal_low"], 0.94, places=6)


class TestBugfixes123(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "t.db")
        self.s = copy.deepcopy(BASE)
        self.gov = RiskGovernor(self.db, self.s)

    def tearDown(self):
        self.tmp.cleanup()

    def test_bugfix1_taker_fee_4_5_bp_in_cost_and_monitor(self):
        cg = CostGateAgent(self.db, self.s)
        book = {
            "coin": "BTC",
            "bids": [(99.99, 1000.0)],
            "asks": [(100.01, 1000.0)],
            "best_bid": 99.99,
            "best_ask": 100.01,
            "mid": 100.0,
            "spread_bp": 2.0,
            "fetched_at": time.time(),
        }
        res = cg.evaluate_perp("BTC", book, 1000.0, reward_bp=200.0)
        self.assertAlmostEqual(res["fees_bp"], 9.0, places=4)

        # Monitor exit fee uses hl_taker_fee_bp (4.5 bp -> 0.00045)
        mon = MonitorAgent(self.db, self.gov, self.s)
        with self.db.connect() as c:
            c.execute(
                """
                INSERT INTO positions(id, ticket_id, lane, venue, symbol, group_name, side, qty, entry_price, stop_price, target_price, r_unit, notional_usd, risk_usd, risk_pct, fees_usd, slippage_usd, funding_usd, max_bars, rule_hash, status, opened_at)
                VALUES('P_FEE', 'T_FEE', 'perp', 'paper_hl', 'BTC', 'BTC', 'LONG', 10.0, 100.0, 98.0, 104.0, 2.0, 1000.0, 20.0, 0.002, 0.45, 0.0, 0.0, 16, 'test', 'OPEN', ?)
                """,
                (time.time(),),
            )
        mon.rebuild_state()
        ev = mon.check_bar("BTC", {"h": 100.2, "l": 97.5, "c": 97.8})
        self.assertEqual(len(ev), 1)
        # Stop at 98.0 with 4 bp slippage -> exit_px = 98.0 * (1 - 0.0004) = 97.9608
        # Exit fee = 97.9608 * 10 * 0.00045 = 0.4408; total fees = 0.45 + 0.4408 = 0.8908
        with self.db.connect() as c:
            row = dict(c.execute("SELECT fees_usd FROM positions WHERE id='P_FEE'").fetchone())
        self.assertAlmostEqual(row["fees_usd"], round(0.45 + 97.9608 * 10.0 * 0.00045, 4), places=4)

    def test_bugfix2_planner_honors_cost_gate_resized_notional(self):
        self.s["risk_per_trade"]["liquid"] = 0.03
        pl = PlannerAgent(self.db, self.gov, self.s)
        # Full size for 1% stop on $10k equity (3.0% risk = $300) is $30,000 notional (capped)
        full_tkt = pl.build_ticket("SOL", "perp", 100.0, 100.0, 99.0, int(time.time() * 1000), 12.0, side="LONG")
        self.assertAlmostEqual(full_tkt["notional_usd"], 30000.0, places=2)

        # Cost gate resizes down to $3,750
        resized_tkt = pl.build_ticket(
            "SOL", "perp", 100.0, 100.0, 99.0, int(time.time() * 1000), 12.0, side="LONG", max_notional_usd=3750.0
        )
        self.assertLessEqual(resized_tkt["notional_usd"], 3750.0)
        self.assertAlmostEqual(resized_tkt["notional_usd"], 3750.0, places=2)
        self.assertAlmostEqual(resized_tkt["qty"], 37.5, places=4)
        self.assertAlmostEqual(resized_tkt["risk_usd"], 37.5, places=2)
        self.assertAlmostEqual(resized_tkt["risk_pct"], 0.00375, places=6)

    def test_bugfix3_short_invalidation_in_planner(self):
        now_ms = int(time.time() * 1000)
        short_tkt = {
            "side": "SHORT",
            "stop_price": 102.0,
            "worst_entry": 99.5,
            "invalidate_below": 98.0,
            "expiry_bar_ts": now_ms + 60_000,
        }
        # Valid inside [worst_entry, stop_price)
        self.assertIsNone(PlannerAgent.is_expired_or_invalidated(short_tkt, 100.0, now_ms))
        # Invalidated when price rises to/above stop_price
        r_stop = PlannerAgent.is_expired_or_invalidated(short_tkt, 102.5, now_ms)
        self.assertIsNotNone(r_stop)
        self.assertTrue(r_stop.startswith("INVALIDATED:short_price"), r_stop)
        # Invalidated when price drops past worst_entry chase limit
        r_chase = PlannerAgent.is_expired_or_invalidated(short_tkt, 99.0, now_ms)
        self.assertIsNotNone(r_chase)
        self.assertTrue(r_chase.startswith("INVALIDATED:short_price"), r_chase)


if __name__ == "__main__":
    unittest.main()
