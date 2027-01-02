"""Tests for Jupiter-first meme pricing, 1.2x entry guard, 25% DexScreener jump confirmation,
3-drop rug confirmation, shadow Strategy C parity, HUD 'no reliable price', and the Jan 2 DB repair script."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone, timedelta
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import ab_shadow
import controls
import run as runmod
import server
import tax
from agents import cost as costmod
from agents.cost import CostGateAgent
from agents.monitor import MonitorAgent, NO_RELIABLE_PRICE_MSG
from agents.reporter import group_closed_positions
from db import DeskDB, load_settings
from governor import RiskGovernor
from scripts import repair_jan2_dex_prices as repair_mod


LIVE_CFG = {
    "max_quote_age_s": 10,
    "liquid_full_cycle_bp": 30,
    "max_cost_share_of_reward": 0.20,
    "meme_max_cost_share_of_reward": 0.30,
    "meme_full_cycle_bp": 350,
    "meme_exit_impact_pct": 2.0,
}


class _StubGate(CostGateAgent):
    def __init__(self):
        self.db = None
        self.settings = {"cost_gate": LIVE_CFG}
        self.cfg = LIVE_CFG

    def _record(self, lane, sym, size, *a):
        return {"lane": lane, "symbol": sym, "size_usd": size, "total_cycle_bp": a[-3], "passed": a[-2], "reason": a[-1]}


def _open_meme(db: DeskDB, mon: MonitorAgent, pid: str, symbol: str, mint: str, entry: float, stop: float, qty: float = 10000.0):
    r_unit = abs(entry - stop)
    target = entry + 2.5 * r_unit
    snap = {"mint": mint, "decimals": 6, "liq0": 200000.0}
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO positions (
                id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                entry_price, stop_price, target_price, r_unit, qty, notional_usd,
                risk_usd, risk_pct, max_bars, rule_hash, status, fees_usd, slippage_usd, wallet_snap_json
            ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,24,'v1','OPEN',0.50,0.0,?)""",
            (pid, pid, time.time(), "meme", "solana", symbol, "SOLANA_MEME", "LONG",
             entry, stop, target, r_unit, qty, entry * qty, r_unit * qty, 0.015, json.dumps(snap)),
        )
    mon.rebuild_state()
    return mon.active_positions[pid]


class TestMemeJupiterPricing(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(os.path.join(self.tmp.name, "desk.db"))
        self.db.init_schema()
        self.settings = copy.deepcopy(load_settings())
        self.settings["mode"] = "PAPER"
        self.gov = RiskGovernor(self.db, self.settings)
        self.mon = MonitorAgent(self.db, self.gov, self.settings)

    def tearDown(self):
        self.tmp.cleanup()

    def test_claudia_spike_0062_6139_0061_ignored_across_peak_stop_partial_hud_and_shadow_c(self):
        """CLAUDIA: prices 0.0062, 61.39, 0.0061 -> 61.39 spike must be ignored and not change peak/stop/partial/HUD/shadow C."""
        mint = "2j5SaS7xy776qCBpyPQbZjyQSAtKiFgrwjfErthnW2ZM"
        _open_meme(self.db, self.mon, "POS-CLAUDIA", "CLAUDIA", mint, entry=0.0062, stop=0.005828, qty=100000.0)
        # Jupiter says real price is still 0.0062 when DexScreener hallucinates 61.39
        self.mon._jupiter_sell_quote_fn = lambda m, q, decimals=6, timeout=3.5: {"price": 0.0062, "quote_source": "jupiter_live"}

        # 1) Normal tick at 0.0062
        ev1 = self.mon.check_meme_price("POS-CLAUDIA", 0.0062)
        self.assertIsNone(ev1)
        self.assertAlmostEqual(self.mon.get_meme_mark("POS-CLAUDIA")["px"], 0.0062, places=6)

        # 2) Bogus 61.39 spike (>25% move, not confirmed by Jupiter 0.0062) -> IGNORED
        ev2 = self.mon.check_meme_price("POS-CLAUDIA", 61.39)
        self.assertIsNone(ev2)
        pos = self.mon.active_positions["POS-CLAUDIA"]
        self.assertAlmostEqual(float(pos["peak_price"]), 0.0062, places=6)
        self.assertAlmostEqual(float(pos["stop_price"]), 0.005828, places=6)
        self.assertEqual(int(pos["partial_taken"]), 0)
        self.assertEqual(int(pos["trailing_active"]), 0)
        self.assertAlmostEqual(self.mon.get_meme_mark("POS-CLAUDIA")["px"], 0.0062, places=6)

        # Shadow C must also be completely untouched by 61.39
        with self.db.connect() as conn:
            c_row = dict(conn.execute("SELECT * FROM ab_shadow_trades WHERE variant='C' AND source_position_id='POS-CLAUDIA'").fetchone())
        self.assertAlmostEqual(float(c_row["peak_price"]), 0.0062, places=6)
        self.assertAlmostEqual(float(c_row["stop_price"]), 0.005828, places=6)
        self.assertEqual(c_row["status"], "OPEN")

        # 3) Normal tick at 0.0061 -> accepted normally
        ev3 = self.mon.check_meme_price("POS-CLAUDIA", 0.0061)
        self.assertIsNone(ev3)
        self.assertAlmostEqual(self.mon.get_meme_mark("POS-CLAUDIA")["px"], 0.0061, places=6)
        self.assertAlmostEqual(float(self.mon.active_positions["POS-CLAUDIA"]["peak_price"]), 0.0062, places=6)

    def test_entry_01808_vs_jupiter_00914_blocked_and_within_1_2x_fills_at_jupiter(self):
        """Entry: DexScreener 0.1808 vs Jupiter 0.0914 (>1.2x) must be blocked; <=1.2x fills at Jupiter price."""
        gate = _StubGate()
        size_usd = 500.0
        jup_px = 0.0914
        tokens_out = int(round((size_usd / jup_px) * 10**6))
        rt = lambda m, s: {"ok": True, "size_usd": s, "tokens_out": tokens_out, "round_trip_loss_bp": 40.0, "sell_impact_pct": 0.3}
        with mock.patch.object(costmod, "jupiter_round_trip", rt):
            res_blocked = gate.evaluate_meme_live("USELESS", "MintUseless", size_usd, expected_price_usd=0.1808, decimals=6)
            self.assertFalse(res_blocked["passed"])
            self.assertIn("price_decimal_mismatch", res_blocked["reason"])

            # Just over 1.2x -> blocked
            res_121 = gate.evaluate_meme_live("USELESS", "MintUseless", size_usd, expected_price_usd=jup_px * 1.21, decimals=6)
            self.assertFalse(res_121["passed"])

            # Within 1.2x -> passes
            res_ok = gate.evaluate_meme_live("USELESS", "MintUseless", size_usd, expected_price_usd=jup_px * 1.10, decimals=6)
            self.assertTrue(res_ok["passed"])

        # End-to-end _execute_meme_candidate: 0.1808 vs 0.0914 blocked; 0.1000 vs 0.0914 fills at 0.0914 (Jupiter!)
        with mock.patch.object(runmod, "DeskDB", return_value=self.db),              mock.patch.object(runmod, "load_settings", return_value=self.settings):
            desk = runmod.TradingDeskDaemon()
        desk.tg = mock.MagicMock()

        def _make_cand(dex_px):
            return {
                "symbol": "USELESS",
                "lane": "meme",
                "mint": "Dz9mQ9NzkBcCsuGPFJ3r1bS4wgqKMHBPiVuniW8Mbonk",
                "close_price": dex_px,
                "signal_low": dex_px * 0.94,
                "breakout_high": dex_px * 0.99,
                "bar_ts": int(time.time() * 1000),
                "liquidity_usd": 500_000.0,
                "dex_data": {"pairs": [{"pairAddress": "POOL_U"}]},
            }

        ver_ok = {"decision": "PASS", "evidence": {"decimals": 6, "pool": "POOL_U", "rugcheck": {"creator": None, "top10_accounts": []}}}
        rt_jup = lambda m, s: {"ok": True, "size_usd": s, "tokens_out": int(round((s / jup_px) * 10**6)), "round_trip_loss_bp": 45.0, "sell_impact_pct": 0.3}

        with mock.patch.object(desk.verifier, "verify_solana_meme", return_value=ver_ok),              mock.patch.object(runmod.smart_wallets, "check_confluence", return_value={"passed": True, "buyers": 5, "distinct_buyers": 5, "min_distinct_buyers": 2, "smart_hits": 0, "boost_mult": 1.0, "tag": "", "note": "ok"}),              mock.patch.object(runmod, "solana_wallet_snapshot", return_value={"mint": "Dz9mQ9NzkBcCsuGPFJ3r1bS4wgqKMHBPiVuniW8Mbonk", "creator": None, "dev0": 0.0, "dev0_pct": 0.0, "holders0": {}, "liq0": 500_000.0}),              mock.patch.object(desk, "_refresh_macro_regime", return_value={"regime": "NEUTRAL"}),              mock.patch.object(costmod, "jupiter_round_trip", rt_jup):
            opened_bad = desk._execute_meme_candidate(_make_cand(0.1808))
            self.assertFalse(opened_bad, "0.1808 vs Jupiter 0.0914 must be blocked")
            self.assertEqual(len(desk.monitor.active_positions), 0)

            # Now DexScreener 0.1000 vs Jupiter 0.0914 (ratio 1.094x <= 1.2x) -> opens at Jupiter 0.0914 (NOT max(dex, jup))
            opened_ok = desk._execute_meme_candidate(_make_cand(0.1000))
            self.assertTrue(opened_ok)
            pos = next(iter(desk.monitor.active_positions.values()))
            self.assertAlmostEqual(float(pos["entry_price"]), jup_px, places=4)

    def test_close_now_at_1799_84_with_jupiter_00914_books_00914(self):
        """CLOSE NOW with DexScreener 1799.84 and Jupiter 0.0914 must book 0.0914."""
        mint = "Dz9mQ9NzkBcCsuGPFJ3r1bS4wgqKMHBPiVuniW8Mbonk"
        _open_meme(self.db, self.mon, "POS-USELESS", "USELESS", mint, entry=0.0950, stop=0.0893, qty=10000.0)

        with mock.patch("feeds.jupiter_sell_price", return_value={"price": 0.0914, "quote_source": "jupiter_live"}):
            res = controls.manual_close_position(
                self.db, self.settings, "POS-USELESS",
                price_fn=lambda p: (1799.84, "dexscreener"),
                notify_fn=lambda _: True,
            )
        self.assertTrue(res["ok"])
        self.assertAlmostEqual(float(res["exit_price"]), 0.0914, places=6)
        with self.db.connect() as conn:
            row = dict(conn.execute("SELECT * FROM positions WHERE id='POS-USELESS'").fetchone())
        self.assertEqual(row["status"], "CLOSED")
        self.assertAlmostEqual(float(row["exit_price"]), 0.0914, places=6)
        self.assertLess(float(row["net_pnl_usd"]), 0.0)

    def test_no_jupiter_quote_dex_above_last_good_keeps_open_and_shows_no_reliable_price(self):
        """No Jupiter quote + DexScreener above last good price -> keep trade open and show 'no reliable price'."""
        mint = "MintNoJup1111111111111111111111111111111111"
        _open_meme(self.db, self.mon, "POS-NOJUP", "NOJUP", mint, entry=0.10, stop=0.094, qty=1000.0)

        # Manual CLOSE NOW with no Jupiter quote and DexScreener 1799.84 (> last good 0.10)
        with mock.patch("feeds.jupiter_sell_price", return_value=None):
            with self.assertRaises(controls.ManualCloseError) as ctx:
                controls.manual_close_position(
                    self.db, self.settings, "POS-NOJUP",
                    price_fn=lambda p: (1799.84, "dexscreener"),
                    notify_fn=lambda _: True,
                )
        self.assertEqual(ctx.exception.message, NO_RELIABLE_PRICE_MSG)
        with self.db.connect() as conn:
            row = dict(conn.execute("SELECT * FROM positions WHERE id='POS-NOJUP'").fetchone())
        self.assertEqual(row["status"], "OPEN")
        marks = json.loads(self.db.get_meta("meme_marks_json", "{}"))
        self.assertEqual(marks["POS-NOJUP"]["price_status"], NO_RELIABLE_PRICE_MSG)

    def test_no_jupiter_quote_drop_seen_3_times_closes_rug(self):
        """No Jupiter quote: a >25% drop seen 3 times in a row counts as real so rugs still close."""
        mint = "MintRug333333333333333333333333333333333333"
        _open_meme(self.db, self.mon, "POS-RUG", "RUGTOK", mint, entry=0.0100, stop=0.0094, qty=10000.0)
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: None

        # Drop 1: ignored, stays open, shows 'no reliable price'
        self.assertIsNone(self.mon.check_meme_price("POS-RUG", 0.0040))
        self.assertIn("POS-RUG", self.mon.active_positions)
        self.assertEqual(self.mon.get_meme_price_status("POS-RUG"), NO_RELIABLE_PRICE_MSG)

        # Drop 2: still ignored, stays open
        self.assertIsNone(self.mon.check_meme_price("POS-RUG", 0.0038))
        self.assertIn("POS-RUG", self.mon.active_positions)

        # Drop 3: confirmed real -> closes the rug!
        evt = self.mon.check_meme_price("POS-RUG", 0.0035)
        self.assertIsNotNone(evt)
        self.assertEqual(evt["exit_reason"], "STOP")
        self.assertNotIn("POS-RUG", self.mon.active_positions)
        with self.db.connect() as conn:
            c_row = dict(conn.execute("SELECT * FROM ab_shadow_trades WHERE variant='C' AND source_position_id='POS-RUG'").fetchone())
        self.assertEqual(c_row["status"], "CLOSED")

    def test_shadow_strategy_c_orphan_follows_same_jupiter_and_3drop_rules(self):
        """Shadow Strategy C (orphan polling after A closed) follows the exact same Jupiter / 25% / 3-drop rules."""
        mint = "MintShadowC11111111111111111111111111111111"
        _open_meme(self.db, self.mon, "POS-SC", "SHADC", mint, entry=0.0100, stop=0.0094, qty=10000.0)
        # Close Strategy A artificially so C is an orphan
        self.mon.active_positions.pop("POS-SC", None)
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: None

        # 1) Bogus spike 61.39 with no Jupiter quote -> ignored by orphan C
        evts = self.mon.ab_tick("POS-SC", 61.39, 61.39, 61.39, bar=False)
        self.assertEqual(evts, [])
        with self.db.connect() as conn:
            c_row = dict(conn.execute("SELECT * FROM ab_shadow_trades WHERE variant='C' AND source_position_id='POS-SC'").fetchone())
        self.assertEqual(c_row["status"], "OPEN")
        self.assertAlmostEqual(float(c_row["peak_price"]), 0.0100, places=6)

        # 2) Drop 3x with no Jupiter -> orphan C closes on 3rd drop
        self.assertEqual(self.mon.ab_tick("POS-SC", 0.0040, 0.0040, 0.0040, bar=False), [])
        self.assertEqual(self.mon.ab_tick("POS-SC", 0.0038, 0.0038, 0.0038, bar=False), [])
        evts3 = self.mon.ab_tick("POS-SC", 0.0035, 0.0035, 0.0035, bar=False)
        self.assertEqual(len(evts3), 1)
        self.assertEqual(evts3[0]["exit_reason"], "STOP")


class TestJan2RepairScript(unittest.TestCase):
    def _build_synthetic_db(self, db_path: str, *, prior_pnl: float = -4570.7255) -> DeskDB:
        """Create a synthetic desk.db reproducing CLAUDIA + USELESS + prior trades + a post-09:40 CET trade.
        With start_equity = 10000.0, prior_pnl = -4570.7255, and repaired CLAUDIA = -15.3245, USELESS = 0.0:
          realized equity after Jan 2 09:40 CET close = 10000.0 - 4570.7255 - 15.3245 = 5413.95!
        """
        db = DeskDB(db_path)
        db.init_schema()
        settings = copy.deepcopy(load_settings())
        cet = timezone(timedelta(hours=1))
        ts_dec31 = datetime(2026, 12, 31, 18, 0, 0, tzinfo=cet).timestamp()
        ts_jan1_claudia = datetime(2027, 1, 1, 14, 20, 0, tzinfo=cet).timestamp()
        ts_jan2_open = datetime(2027, 1, 2, 9, 36, 7, tzinfo=cet).timestamp()
        ts_jan2_partial = datetime(2027, 1, 2, 9, 37, 17, tzinfo=cet).timestamp()
        ts_jan2_close = datetime(2027, 1, 2, 9, 40, 19, tzinfo=cet).timestamp()
        ts_jan2_later = datetime(2027, 1, 2, 13, 15, 0, tzinfo=cet).timestamp()

        claudia_bogus_net = round(repair_mod.CLAUDIA_FIXED_NET + repair_mod.EXPECTED_JAN1_SUBTRACT, 4)  # +8,231,708.3255
        useless_partial_net = -255.15
        useless_close_net = round(repair_mod.EXPECTED_JAN2_SUBTRACT - useless_partial_net, 4)  # +14,848,926.30
        later_trade_net = 120.50

        with db.connect() as conn:
            ab_shadow.ensure_schema(conn)
            # Prior closed trade (sets realized equity before CLAUDIA/USELESS)
            conn.execute(
                """INSERT INTO positions (id,ticket_id,opened_at,closed_at,lane,venue,symbol,group_name,side,
                   entry_price,stop_price,target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,
                   rule_hash,status,exit_reason,exit_price,gross_pnl_usd,fees_usd,funding_usd,slippage_usd,net_pnl_usd)
                   VALUES ('POS-PRIOR','T-PRIOR',?,?,'perp','hyperliquid','SOL','SOLANA','LONG',
                   100.0,98.0,104.0,2.0,100.0,10000.0,200.0,0.02,4,24,'v1','CLOSED','STOP',95.0,?,10.0,0.0,0.0,?)""",
                (ts_dec31 - 600, ts_dec31, prior_pnl + 10.0, prior_pnl),
            )
            # CLAUDIA bogus closing leg (Jan 1)
            conn.execute(
                """INSERT INTO positions (id,ticket_id,opened_at,closed_at,lane,venue,symbol,group_name,side,
                   entry_price,stop_price,target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,
                   rule_hash,status,exit_reason,exit_price,gross_pnl_usd,fees_usd,funding_usd,slippage_usd,net_pnl_usd,
                   initial_stop_price,peak_price)
                   VALUES (?,'TKT-323D6AA43B',?,?,'meme','solana','CLAUDIA','SOLANA_MEME','LONG',
                   0.0062,0.005828,0.00713,0.000372,134000.0,830.8,49.85,0.015,2,24,'v1','CLOSED','TRAILING_STOP',
                   61.39,?,20600.0,0.0,0.0,?,0.005828,61.39)""",
                (repair_mod.CLAUDIA_ID, ts_jan1_claudia - 300, ts_jan1_claudia, claudia_bogus_net + 20600.0, claudia_bogus_net),
            )
            # USELESS bogus partial leg + closing leg (Jan 2 09:37 & 09:40 CET)
            conn.execute(
                """INSERT INTO positions (id,ticket_id,opened_at,closed_at,lane,venue,symbol,group_name,side,
                   entry_price,stop_price,target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,
                   rule_hash,status,exit_reason,exit_price,gross_pnl_usd,fees_usd,funding_usd,slippage_usd,net_pnl_usd,
                   initial_stop_price,peak_price)
                   VALUES (?,'TKT-0D741ED49C',?,?,'meme','solana','USELESS','SOLANA_MEME','LONG',
                   0.1808,0.169952,0.202496,0.010848,2757.25,498.51,29.91,0.0,1,24,'v1','CLOSED','PARTIAL_2R',
                   0.0914,-246.5,8.65,0.0,0.0,?,0.169952,0.1808)""",
                (f"{repair_mod.USELESS_ID}-P2R", ts_jan2_open, ts_jan2_partial, useless_partial_net),
            )
            conn.execute(
                """INSERT INTO positions (id,ticket_id,opened_at,closed_at,lane,venue,symbol,group_name,side,
                   entry_price,stop_price,target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,
                   rule_hash,status,exit_reason,exit_price,gross_pnl_usd,fees_usd,funding_usd,slippage_usd,net_pnl_usd,
                   initial_stop_price,peak_price)
                   VALUES (?,'TKT-0D741ED49C',?,?,'meme','solana','USELESS','SOLANA_MEME','LONG',
                   0.1808,1547.86,0.202496,0.010848,8271.75,1495.51,89.73,0.015,1,24,'v1','CLOSED','MANUAL_CLOSE',
                   1799.84,?,37216.06,0.0,0.0,?,0.169952,1799.84)""",
                (repair_mod.USELESS_ID, ts_jan2_open, ts_jan2_close, useless_close_net + 37216.06, useless_close_net),
            )
            # Later afternoon trade after 09:40 CET (must NOT affect the 09:40 CET equity check!)
            conn.execute(
                """INSERT INTO positions (id,ticket_id,opened_at,closed_at,lane,venue,symbol,group_name,side,
                   entry_price,stop_price,target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,
                   rule_hash,status,exit_reason,exit_price,gross_pnl_usd,fees_usd,funding_usd,slippage_usd,net_pnl_usd)
                   VALUES ('POS-LATER','T-LATER',?,?,'perp','hyperliquid','ETH','ETH_CHAIN','LONG',
                   3000.0,2950.0,3100.0,50.0,2.5,7500.0,125.0,0.015,3,24,'v1','CLOSED','TRAILING_STOP',
                   3050.0,125.0,4.5,0.0,0.0,?)""",
                (ts_jan2_later - 600, ts_jan2_later, later_trade_net),
            )
            # Shadow A & C rows for CLAUDIA and USELESS
            for v in ("A", "C"):
                conn.execute(
                    """INSERT INTO ab_shadow_trades (variant,source_position_id,symbol,mint,entry_price,initial_stop_price,
                       stop_price,peak_price,size_usd,qty,status,exit_price,exit_reason,gross_pnl_usd,fees_usd,slippage_usd,net_pnl_usd,opened_at,closed_at)
                       VALUES (?,?,'CLAUDIA','MintC',0.0062,0.005828,50.0,61.39,830.8,134000.0,'CLOSED',61.39,'TRAILING_STOP',8252308.32,20600.0,0.0,?, ?, ?)""",
                    (v, repair_mod.CLAUDIA_ID, claudia_bogus_net, ts_jan1_claudia - 300, ts_jan1_claudia),
                )
                conn.execute(
                    """INSERT INTO ab_shadow_trades (variant,source_position_id,symbol,mint,entry_price,initial_stop_price,
                       stop_price,peak_price,size_usd,qty,status,exit_price,exit_reason,gross_pnl_usd,fees_usd,slippage_usd,net_pnl_usd,opened_at,closed_at)
                       VALUES (?,?,'USELESS','MintU',0.1808,0.169952,1547.86,1799.84,1994.02,11029.0,'CLOSED',1799.84,'MANUAL_CLOSE',14885895.86,37224.71,0.0,?, ?, ?)""",
                    (v, repair_mod.USELESS_ID, repair_mod.EXPECTED_JAN2_SUBTRACT, ts_jan2_open, ts_jan2_close),
                )

        bogus_total_eq = 10000.0 + prior_pnl + claudia_bogus_net + repair_mod.EXPECTED_JAN2_SUBTRACT + later_trade_net
        db.set_meta("paper_equity", f"{bogus_total_eq:.6f}")
        db.set_meta("daily_date_utc", "2027-01-02")
        db.set_meta("daily_pnl_usd", f"{repair_mod.EXPECTED_JAN2_SUBTRACT + later_trade_net:.6f}")
        tax.backfill_closed_positions(db, settings)
        return db

    def test_dry_run_apply_idempotency_and_tax_shadow_repair(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "desk.db")
            self._build_synthetic_db(db_path)

            # 1) --dry-run must NOT modify DB or create backup
            dry = repair_mod.run_repair(db_path, apply=False)
            self.assertFalse(dry["applied"])
            self.assertIsNone(dry["backup_path"])
            self.assertAlmostEqual(dry["realized_equity_at_0940_after"], 5413.95, places=2)
            self.assertAlmostEqual(dry["total_delta"], -23_080_394.80, places=2)
            with sqlite3.connect(db_path) as conn:
                eq_still_bogus = float(conn.execute("SELECT value FROM meta WHERE key='paper_equity'").fetchone()[0])
            self.assertGreater(eq_still_bogus, 20_000_000.0)

            # 2) --apply backs up, repairs atomically, verifies 5413.95
            applied = repair_mod.run_repair(db_path, apply=True)
            self.assertTrue(applied["applied"])
            self.assertTrue(os.path.exists(applied["backup_path"]))
            self.assertGreater(os.path.getsize(applied["backup_path"]), 0)
            self.assertAlmostEqual(applied["realized_equity_at_0940_after"], 5413.95, places=2)
            self.assertAlmostEqual(applied["paper_equity_after"], 5413.95 + 120.50, places=2)
            self.assertAlmostEqual(applied["daily_pnl_after"], 120.50, places=2)

            # Verify positions, shadow C, tax_ledger, and one-trade grouping
            db = DeskDB(db_path)
            with db.connect() as conn:
                cl = dict(conn.execute("SELECT * FROM positions WHERE id=?", (repair_mod.CLAUDIA_ID,)).fetchone())
                self.assertAlmostEqual(float(cl["exit_price"]), 0.0061214062, places=10)
                self.assertAlmostEqual(float(cl["gross_pnl_usd"]), -10.5135, places=4)
                self.assertAlmostEqual(float(cl["fees_usd"]), 4.8110, places=4)
                self.assertAlmostEqual(float(cl["net_pnl_usd"]), -15.3245, places=4)

                us_rows = [dict(r) for r in conn.execute("SELECT * FROM positions WHERE id=? OR id LIKE ?", (repair_mod.USELESS_ID, f"{repair_mod.USELESS_ID}-%")).fetchall()]
                self.assertEqual(len(us_rows), 2)
                for r in us_rows:
                    self.assertEqual(r["exit_reason"], "VOID")
                    self.assertEqual(float(r["net_pnl_usd"]), 0.0)
                    self.assertEqual(float(r["gross_pnl_usd"]), 0.0)
                    self.assertEqual(float(r["fees_usd"]), 0.0)

                # Grouped closed positions treat USELESS as one VOID net=0 trade
                grouped = group_closed_positions(conn.execute("SELECT * FROM positions WHERE status='CLOSED'").fetchall())
                us_grp = next(g for g in grouped if g["id"] == repair_mod.USELESS_ID)
                self.assertEqual(us_grp["exit_reason"], "VOID")
                self.assertEqual(float(us_grp["net_pnl_usd"]), 0.0)

                # Shadow C repaired & voided
                sc_c = dict(conn.execute("SELECT * FROM ab_shadow_trades WHERE variant='C' AND source_position_id=?", (repair_mod.CLAUDIA_ID,)).fetchone())
                self.assertAlmostEqual(float(sc_c["exit_price"]), 0.0061214062, places=10)
                self.assertLess(float(sc_c["net_pnl_usd"]), 0.0)
                sc_u = dict(conn.execute("SELECT * FROM ab_shadow_trades WHERE variant='C' AND source_position_id=?", (repair_mod.USELESS_ID,)).fetchone())
                self.assertEqual(sc_u["exit_reason"], "VOID")
                self.assertEqual(float(sc_u["net_pnl_usd"]), 0.0)

            # Tax totals clean (no €21.8M / €9.16M fake reserve)
            tsum = tax.get_tax_summary(db, load_settings(), mode="PAPER", year=2027)
            self.assertEqual(float(tsum["totals"]["estimated_tax_eur"]), 0.0)
            self.assertLess(abs(float(tsum["totals"]["net_pnl_eur"])), 500.0)

            # 3) Idempotency: second --apply changes nothing
            second = repair_mod.run_repair(db_path, apply=True)
            self.assertTrue(second["already_repaired"])
            self.assertFalse(second["applied"])
            self.assertAlmostEqual(second["paper_equity_after"], 5413.95 + 120.50, places=2)

    def test_repair_rolls_back_if_realized_equity_check_fails(self):
        with tempfile.TemporaryDirectory() as td:
            db_path = os.path.join(td, "desk.db")
            # Wrong prior_pnl so realized equity @ 09:40 CET is 8000 instead of 5413.95
            self._build_synthetic_db(db_path, prior_pnl=-1984.6755)
            with self.assertRaises(RuntimeError) as ctx:
                repair_mod.run_repair(db_path, apply=True, tolerance=5.0)
            self.assertIn("SAFETY CHECK FAILED", str(ctx.exception))
            # DB must remain untouched (rolled back)
            with sqlite3.connect(db_path) as conn:
                eq = float(conn.execute("SELECT value FROM meta WHERE key='paper_equity'").fetchone()[0])
            self.assertGreater(eq, 20_000_000.0)


if __name__ == "__main__":
    unittest.main()
