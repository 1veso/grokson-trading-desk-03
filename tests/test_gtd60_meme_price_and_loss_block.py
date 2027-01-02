"""GTD-60: Jupiter price when DexScreener is unconfirmed, live Dex price on 3x confirmed drop,
POOL_GONE only after 3 empty answers without Jupiter, and the 24h meme loss block."""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import run as runmod
from agents.monitor import MonitorAgent
from db import DeskDB, load_settings
from governor import RiskGovernor


def _open_meme(db, mon, pid, symbol, mint, entry, stop, qty=100000.0):
    snap = {"mint": mint, "decimals": 6, "liq0": 200000.0}
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO positions (id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
               entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct, max_bars,
               rule_hash, status, fees_usd, slippage_usd, wallet_snap_json)
               VALUES (?,?,?,'meme','solana',?,'SOLANA_MEME','LONG',?,?,?,?,?,?,?,?,24,'v1','OPEN',0.5,0.0,?)""",
            (pid, pid, time.time(), symbol, entry, stop, entry * 1.1, abs(entry - stop), qty, entry * qty,
             abs(entry - stop) * qty, 0.015, json.dumps(snap)),
        )
    mon.rebuild_state()


def _closed_meme(db, pid, symbol, mint, net, closed_at, reason="STOP", snap=True):
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO positions (id, ticket_id, opened_at, closed_at, lane, venue, symbol, group_name, side,
               entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct, max_bars,
               rule_hash, status, exit_reason, exit_price, net_pnl_usd, wallet_snap_json)
               VALUES (?,?,?,?,'meme','solana',?,'SOLANA_MEME','LONG',1.0,0.94,1.1,0.06,100,100,6,0.015,24,'v1','CLOSED',?,0.95,?,?)""",
            (pid, pid.split("-P")[0], closed_at - 600, closed_at, symbol, reason, net,
             json.dumps({"mint": mint}) if snap else None),
        )


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(os.path.join(self.tmp.name, "desk.db"))
        self.db.init_schema()
        self.s = copy.deepcopy(load_settings())
        self.s["mode"] = "PAPER"
        self.gov = RiskGovernor(self.db, self.s)
        self.mon = MonitorAgent(self.db, self.gov, self.s)

    def tearDown(self):
        self.tmp.cleanup()

    def row(self, pid):
        with self.db.connect() as conn:
            r = conn.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone()
        return dict(r) if r else None

    def c_row(self, pid):
        with self.db.connect() as conn:
            return dict(conn.execute("SELECT * FROM ab_shadow_trades WHERE variant='C' AND source_position_id=?", (pid,)).fetchone())


ENTRY, STOP = 0.00618866, 0.00576


class TestJupiterWhenDexUnconfirmed(_Base):
    def test_dex_6139_jupiter_00037_closes_at_00037(self):
        _open_meme(self.db, self.mon, "P1", "CLAUDIA", "MintC1", ENTRY, STOP)
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: {"price": 0.0037}
        evt = self.mon.check_meme_price("P1", 61.39)
        self.assertIsNotNone(evt, "Jupiter 0.0037 is below the stop: must close")
        self.assertEqual(evt["exit_reason"], "STOP")
        self.assertAlmostEqual(float(evt["exit_price"]), 0.0037, places=10)
        self.assertAlmostEqual(float(self.row("P1")["exit_price"]), 0.0037, places=10)

    def test_jupiter_used_for_hud_mark_when_dex_unconfirmed_and_no_exit(self):
        _open_meme(self.db, self.mon, "P2", "TOK", "MintC2", 0.0100, 0.0050)
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: {"price": 0.0090}
        self.assertIsNone(self.mon.check_meme_price("P2", 50.0))
        self.assertAlmostEqual(self.mon.get_meme_mark("P2")["px"], 0.0090, places=10)
        self.assertAlmostEqual(float(self.mon.active_positions["P2"]["peak_price"]), 0.0100, places=10)

    def test_5m_bar_time_exit_uses_jupiter_price(self):
        _open_meme(self.db, self.mon, "P3", "TOK", "MintC3", 0.0100, 0.0050)
        with self.db.connect() as conn:
            conn.execute("UPDATE positions SET bars_held=23, max_bars=24 WHERE id='P3'")
        self.mon.rebuild_state()
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: {"price": 0.0095}
        evts = self.mon.check_bar("TOK", {"h": 50.0, "l": 50.0, "c": 50.0})
        self.assertEqual(len(evts), 1)
        self.assertEqual(evts[0]["exit_reason"], "TIME_12")
        self.assertAlmostEqual(float(evts[0]["exit_price"]), 0.0095, places=10)


class TestConfirmedDropBooksLiveDex(_Base):
    def test_three_drops_at_00020_book_00020(self):
        _open_meme(self.db, self.mon, "P1", "CLAUDIA", "MintD1", ENTRY, STOP)
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: None
        self.assertIsNone(self.mon.check_meme_price("P1", 0.0020))
        self.assertIsNone(self.mon.check_meme_price("P1", 0.0020))
        evt = self.mon.check_meme_price("P1", 0.0020)
        self.assertIsNotNone(evt)
        self.assertEqual(evt["exit_reason"], "STOP")
        self.assertAlmostEqual(float(evt["exit_price"]), 0.0020, places=10)
        self.assertAlmostEqual(float(self.row("P1")["exit_price"]), 0.0020, places=10)
        self.assertAlmostEqual(float(self.c_row("P1")["exit_price"]), 0.0020, places=10)


class TestPoolGone(_Base):
    def test_empty_with_jupiter_quote_keeps_running_and_jupiter_drives_stop(self):
        _open_meme(self.db, self.mon, "P1", "TOK", "MintE1", 0.0100, 0.0094)
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: {"price": 0.0098}
        for _ in range(4):
            self.assertIsNone(self.mon.check_meme_tripwires("P1", 0.0, 0.0))
        self.assertIn("P1", self.mon.active_positions)
        self.assertEqual(self.row("P1")["status"], "OPEN")
        self.assertAlmostEqual(self.mon.get_meme_mark("P1")["px"], 0.0098, places=10)
        # Jupiter below the stop -> normal STOP at the Jupiter price
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: {"price": 0.0090}
        evt = self.mon.check_meme_tripwires("P1", 0.0, 0.0)
        self.assertIsNotNone(evt)
        self.assertEqual(evt["exit_reason"], "STOP")
        self.assertAlmostEqual(float(evt["exit_price"]), 0.0090, places=10)

    def test_three_empty_without_jupiter_books_zero_and_counter_resets_on_good_answer(self):
        _open_meme(self.db, self.mon, "P1", "TOK", "MintE2", 0.0100, 0.0094)
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: None
        self.assertIsNone(self.mon.check_meme_tripwires("P1", 0.0, 0.0))
        self.assertIsNone(self.mon.check_meme_tripwires("P1", 0.0, 0.0))
        self.assertEqual(self.row("P1")["status"], "OPEN")
        # good DexScreener answer resets the empty counter
        self.assertIsNone(self.mon.check_meme_tripwires("P1", 0.0100, 200000.0))
        self.assertIsNone(self.mon.check_meme_price("P1", 0.0100))
        self.assertIsNone(self.mon.check_meme_tripwires("P1", 0.0, 0.0))
        self.assertIsNone(self.mon.check_meme_tripwires("P1", 0.0, 0.0))
        self.assertEqual(self.row("P1")["status"], "OPEN")
        evt = self.mon.check_meme_tripwires("P1", 0.0, 0.0)
        self.assertIsNotNone(evt)
        self.assertEqual(evt["exit_reason"], "POOL_GONE")
        self.assertEqual(float(evt["exit_price"]), 0.0)
        self.assertEqual(self.c_row("P1")["exit_reason"], "POOL_GONE")

    def test_shadow_c_orphan_pool_gone_rules(self):
        _open_meme(self.db, self.mon, "P1", "TOK", "MintE3", 0.0100, 0.0094)
        self.mon.active_positions.pop("P1")
        # Jupiter quote on empty Dex: C stays open
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: {"price": 0.0098}
        for _ in range(4):
            self.assertEqual(self.mon.ab_tripwire("P1", {"mint": "MintE3", "decimals": 6}, 0.0, 0.0), [])
        self.assertEqual(self.c_row("P1")["status"], "OPEN")
        # no Jupiter: 2 empty, good answer resets, then 3 empty -> POOL_GONE at 0
        self.mon._jupiter_sell_quote_fn = lambda *a, **k: None
        self.assertEqual(self.mon.ab_tripwire("P1", {"mint": "MintE3"}, 0.0, 0.0), [])
        self.assertEqual(self.mon.ab_tripwire("P1", {"mint": "MintE3"}, 0.0, 0.0), [])
        self.mon.ab_tripwire("P1", {"mint": "MintE3", "liq0": 0.0}, 0.0100, 200000.0)
        self.mon.ab_tick("P1", 0.0100, 0.0100, 0.0100)
        self.assertEqual(self.mon.ab_tripwire("P1", {"mint": "MintE3"}, 0.0, 0.0), [])
        self.assertEqual(self.mon.ab_tripwire("P1", {"mint": "MintE3"}, 0.0, 0.0), [])
        self.assertEqual(self.c_row("P1")["status"], "OPEN")
        evts = self.mon.ab_tripwire("P1", {"mint": "MintE3"}, 0.0, 0.0)
        self.assertEqual(len(evts), 1)
        self.assertEqual(evts[0]["exit_reason"], "POOL_GONE")
        self.assertEqual(float(evts[0]["exit_price"]), 0.0)


class TestMemeLossBlock(_Base):
    def test_loss_blocks_24h_by_symbol_and_mint_then_allowed(self):
        now = time.time()
        _closed_meme(self.db, "L1", "LOSER", "MintL", -12.0, now - 3600)
        self.assertEqual(self.gov.can_open_symbol("LOSER", "meme", mint="MintL"), "loss_block_24h:LOSER")
        # same mint under another symbol is blocked too
        self.assertEqual(self.gov.can_open_symbol("RENAMED", "meme", mint="MintL"), "loss_block_24h:RENAMED")
        # after 24h allowed
        with self.db.connect() as conn:
            conn.execute("UPDATE positions SET closed_at=? WHERE id='L1'", (now - 25 * 3600,))
        self.assertIsNone(self.gov.can_open_symbol("LOSER", "meme", mint="MintL"))

    def test_win_and_void_not_blocked(self):
        now = time.time()
        _closed_meme(self.db, "W1", "WINNER", "MintW", 15.0, now - 3600)
        self.assertIsNone(self.gov.can_open_symbol("WINNER", "meme", mint="MintW"))
        _closed_meme(self.db, "V1", "VOIDED", "MintV", 0.0, now - 3600, reason="VOID")
        self.assertIsNone(self.gov.can_open_symbol("VOIDED", "meme", mint="MintV"))

    def test_loss_across_legs_partial_positive_total_negative_blocked(self):
        now = time.time()
        _closed_meme(self.db, "M1-P2R", "LEGGY", "MintM", 5.0, now - 3000, reason="PARTIAL_2R", snap=False)
        _closed_meme(self.db, "M1", "LEGGY", "MintM", -9.0, now - 1800, reason="TRAILING_STOP")
        self.assertEqual(self.gov.can_open_symbol("LEGGY", "meme", mint="MintM"), "loss_block_24h:LEGGY")

    def test_tape_shows_loss_block_reason_from_5m_path(self):
        now = time.time()
        _closed_meme(self.db, "L1", "LOSER", "MintL", -12.0, now - 3600)
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO signals(ts, lane, symbol, mint, bar_ts, close_price, breakout_high, rel_vol, spread_bp,
                   depth_ratio, rank_score, status, first_fail, payload_json)
                   VALUES (?,'meme','LOSER','MintL',0,1,1,1,0,0,1,'PASS',NULL,'{}')""",
                (now,),
            )
        with mock.patch.object(runmod, "DeskDB", return_value=self.db), \
             mock.patch.object(runmod, "load_settings", return_value=self.s):
            desk = runmod.TradingDeskDaemon()
        desk.tg = mock.MagicMock()
        cand = {"symbol": "LOSER", "lane": "meme", "mint": "MintL", "passed": True, "rank_score": 1.0}
        desk._execute_candidates([cand], {}, {}, {"regime": "NEUTRAL"})
        with self.db.connect() as conn:
            payload = json.loads(conn.execute("SELECT payload_json FROM signals WHERE mint='MintL'").fetchone()[0])
        self.assertEqual(payload["entry_outcome"]["reason"], "loss_block_24h:LOSER")
        import server
        with self.db.connect() as conn:
            conn.row_factory = __import__("sqlite3").Row
            srow = conn.execute("SELECT * FROM signals WHERE mint='MintL'").fetchone()
        self.assertIn("NOT OPENED: loss_block_24h:LOSER", server._format_signal_row(srow).get("reason", "") + server._signal_reason(srow, "PASS", payload))


if __name__ == "__main__":
    unittest.main()
