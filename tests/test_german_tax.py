"""Comprehensive tests for German (DE) dual-bucket tax ledger & calculator."""
from __future__ import annotations

import csv
import io
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import controls
import db as db_mod
import tax
from agents.monitor import MonitorAgent
from governor import RiskGovernor


def _base_settings(mode: str = "PAPER", **tax_overrides):
    s = db_mod.load_settings()
    s["mode"] = mode
    s["tax"] = dict(s.get("tax") or {})
    s["tax"].update(tax_overrides)
    return s


def _make_temp_db(tmp_dir: str) -> db_mod.DeskDB:
    return db_mod.DeskDB(Path(tmp_dir) / "test_tax.db")


class TestGermanTaxMath(unittest.TestCase):
    def setUp(self):
        tax.clear_fx_cache()

    def test_sec20_perp_below_and_above_sparer_pauschbetrag(self):
        settings = _base_settings()
        # Below €1,000 allowance -> €0
        c0 = tax.compute_bucket_tax(tax.BUCKET_PERP, 999.99, settings)
        self.assertEqual(c0["ytd_tax_eur"], 0.0)
        self.assertEqual(c0["loss_carryforward_eur"], 0.0)
        self.assertAlmostEqual(c0["effective_rate_pct"], 26.375, places=4)

        # €3,000 net -> €2,000 taxable * 26.375% = €527.50
        c1 = tax.compute_bucket_tax(tax.BUCKET_PERP, 3000.0, settings)
        self.assertEqual(c1["taxable_eur"], 2000.0)
        self.assertEqual(c1["ytd_tax_eur"], 527.50)

    def test_sec20_kirchensteuer_exact_formula(self):
        # 8% KiSt (BY/BW): e = 0.25 / 1.02, eff = e * 1.135 = 27.8186%
        r8 = tax.effective_abgeltungsteuer_rate(25.0, 5.5, 8.0)
        self.assertAlmostEqual(r8 * 100.0, 27.8186, places=4)
        # 9% KiSt (other states): e = 0.25 / 1.0225, eff = e * 1.145 = 27.9951%
        r9 = tax.effective_abgeltungsteuer_rate(25.0, 5.5, 9.0)
        self.assertAlmostEqual(r9 * 100.0, 27.9951, places=4)

        s8 = _base_settings(kirchensteuer_pct=8.0)
        c8 = tax.compute_bucket_tax(tax.BUCKET_PERP, 2000.0, s8)
        self.assertAlmostEqual(c8["ytd_tax_eur"], round(1000.0 * r8, 2), places=2)

    def test_sec23_spot_freigrenze_all_or_nothing(self):
        settings = _base_settings()
        # Below €1,000 Freigrenze -> €0
        c_below = tax.compute_bucket_tax(tax.BUCKET_SPOT, 999.99, settings)
        self.assertEqual(c_below["ytd_tax_eur"], 0.0)

        # At €1,000.00 Freigrenze -> ENTIRE €1,000 taxed at 42% = €420.00
        c_at = tax.compute_bucket_tax(tax.BUCKET_SPOT, 1000.0, settings)
        self.assertEqual(c_at["taxable_eur"], 1000.0)
        self.assertEqual(c_at["ytd_tax_eur"], 420.0)

        # At €1,500 -> €630.00
        c_above = tax.compute_bucket_tax(tax.BUCKET_SPOT, 1500.0, settings)
        self.assertEqual(c_above["ytd_tax_eur"], 630.0)

    def test_fx_fallback_when_offline(self):
        settings = _base_settings(fallback_usd_eur_rate=0.91)
        with mock.patch("tax._fetch_frankfurter_rate", side_effect=OSError("network down")):
            rate, src = tax.get_usd_eur_rate(settings, force_refresh=True)
        self.assertEqual(rate, 0.91)
        self.assertEqual(src, "fallback")


class TestGermanTaxLedgerAndIsolation(unittest.TestCase):
    def setUp(self):
        tax.clear_fx_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = _make_temp_db(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_perp_win_then_loss_tax_credit_and_carryforward(self):
        settings = _base_settings(mode="LIVE")
        now = time.time()
        # Win +€3,000 (rate=1.0 for clean math) -> tax = (3000 - 1000)*0.26375 = €527.50
        r1 = tax.record_trade_tax(
            self.db, settings,
            position_id="p1", event_kind="CLOSE", lane="perp", venue="hyperliquid",
            symbol="BTC", side="LONG", opened_at=now - 3600, closed_at=now,
            qty=1.0, entry_price=90000, exit_price=93000,
            gross_pnl_usd=3010.0, fees_usd=10.0, net_pnl_usd=3000.0,
            usd_eur_rate=1.0, fx_source="test",
        )
        self.assertEqual(r1["tax_delta_eur"], 527.50)
        self.assertEqual(r1["bucket_ytd_tax_eur"], 527.50)

        # Loss -€1,000 -> YTD net €2,000 -> tax €263.75 -> tax_delta = -€263.75
        r2 = tax.record_trade_tax(
            self.db, settings,
            position_id="p2", event_kind="CLOSE", lane="perp", venue="hyperliquid",
            symbol="ETH", side="SHORT", opened_at=now - 1800, closed_at=now + 10,
            qty=1.0, entry_price=3000, exit_price=4000,
            gross_pnl_usd=-995.0, fees_usd=5.0, net_pnl_usd=-1000.0,
            usd_eur_rate=1.0, fx_source="test",
        )
        self.assertEqual(r2["tax_delta_eur"], -263.75)
        self.assertEqual(r2["bucket_ytd_tax_eur"], 263.75)

        # Big loss -€2,500 -> YTD net -€500 -> tax €0 -> tax_delta = -€263.75 + loss carryforward €500
        r3 = tax.record_trade_tax(
            self.db, settings,
            position_id="p3", event_kind="CLOSE", lane="perp", venue="hyperliquid",
            symbol="SOL", side="LONG", opened_at=now - 1200, closed_at=now + 20,
            qty=10.0, entry_price=200, exit_price=-50,
            gross_pnl_usd=-2495.0, fees_usd=5.0, net_pnl_usd=-2500.0,
            usd_eur_rate=1.0, fx_source="test",
        )
        self.assertEqual(r3["tax_delta_eur"], -263.75)
        self.assertEqual(r3["bucket_ytd_tax_eur"], 0.0)

        summary = tax.get_tax_summary(self.db, settings, mode="LIVE")
        b20 = summary["buckets"][tax.BUCKET_PERP]
        self.assertEqual(b20["net_pnl_eur"], -500.0)
        self.assertEqual(b20["estimated_tax_eur"], 0.0)
        self.assertEqual(b20["loss_carryforward_eur"], 500.0)

    def test_sec23_exempt_ge_365_days_and_loss_reduction(self):
        settings = _base_settings(mode="LIVE")
        now = time.time()
        # Tax-exempt spot meme held >= 365 days (+€5,000) -> €0 tax, note has EXEMPT_HOLDING_GE_1Y
        r_ex = tax.record_trade_tax(
            self.db, settings,
            position_id="m_long", event_kind="CLOSE", lane="meme", venue="solana",
            symbol="BONK", side="LONG", opened_at=now - 370 * 86400, closed_at=now,
            qty=1000.0, entry_price=1.0, exit_price=6.0,
            gross_pnl_usd=5000.0, fees_usd=0.0, net_pnl_usd=5000.0,
            usd_eur_rate=1.0, fx_source="test",
        )
        self.assertEqual(r_ex["tax_delta_eur"], 0.0)
        self.assertEqual(r_ex["bucket_ytd_tax_eur"], 0.0)
        self.assertIn("EXEMPT_HOLDING_GE_1Y", r_ex["note"] or "")

        # Short-term spot win +€1,200 -> >= €1,000 Freigrenze -> €504.00 tax (exempt trade did NOT pollute pool!)
        r_st = tax.record_trade_tax(
            self.db, settings,
            position_id="m_st1", event_kind="CLOSE", lane="meme", venue="solana",
            symbol="SPEPE", side="LONG", opened_at=now - 600, closed_at=now + 5,
            qty=1000.0, entry_price=1.0, exit_price=2.2,
            gross_pnl_usd=1200.0, fees_usd=0.0, net_pnl_usd=1200.0,
            usd_eur_rate=1.0, fx_source="test",
        )
        self.assertEqual(r_st["tax_delta_eur"], 504.0)
        self.assertEqual(r_st["bucket_ytd_tax_eur"], 504.0)

        # Short-term spot loss -€300 -> taxable YTD drops to €900 (< €1,000 Freigrenze!) -> tax drops to €0 (delta -€504)
        r_loss = tax.record_trade_tax(
            self.db, settings,
            position_id="m_st2", event_kind="CLOSE", lane="meme", venue="solana",
            symbol="CHEESE", side="LONG", opened_at=now - 300, closed_at=now + 10,
            qty=100.0, entry_price=10.0, exit_price=7.0,
            gross_pnl_usd=-300.0, fees_usd=0.0, net_pnl_usd=-300.0,
            usd_eur_rate=1.0, fx_source="test",
        )
        self.assertEqual(r_loss["tax_delta_eur"], -504.0)
        self.assertEqual(r_loss["bucket_ytd_tax_eur"], 0.0)

    def test_strict_bucket_isolation_sec20_vs_sec23(self):
        settings = _base_settings(mode="LIVE")
        now = time.time()
        # +€3,000 profit in § 20 perps -> €527.50 tax
        tax.record_trade_tax(
            self.db, settings,
            position_id="iso_p1", event_kind="CLOSE", lane="perp", venue="hyperliquid",
            symbol="BTC", side="LONG", opened_at=now - 600, closed_at=now,
            qty=1.0, entry_price=100, exit_price=3100,
            gross_pnl_usd=3000.0, fees_usd=0.0, net_pnl_usd=3000.0,
            usd_eur_rate=1.0, fx_source="test",
        )
        # -€2,000 loss in § 23 memes -> MUST NOT reduce § 20 perp tax!
        tax.record_trade_tax(
            self.db, settings,
            position_id="iso_m1", event_kind="CLOSE", lane="meme", venue="solana",
            symbol="RUGX", side="LONG", opened_at=now - 600, closed_at=now + 5,
            qty=100.0, entry_price=20.0, exit_price=0.0,
            gross_pnl_usd=-2000.0, fees_usd=0.0, net_pnl_usd=-2000.0,
            usd_eur_rate=1.0, fx_source="test",
        )
        s = tax.get_tax_summary(self.db, settings, mode="LIVE")
        self.assertEqual(s["buckets"][tax.BUCKET_PERP]["estimated_tax_eur"], 527.50)
        self.assertEqual(s["buckets"][tax.BUCKET_SPOT]["estimated_tax_eur"], 0.0)
        self.assertEqual(s["buckets"][tax.BUCKET_SPOT]["loss_carryforward_eur"], 2000.0)
        self.assertEqual(s["totals"]["estimated_tax_eur"], 527.50)

        # Reverse direction: +€2,000 in § 23 memes and -€3,000 in § 20 perps in a fresh DB
        with tempfile.TemporaryDirectory() as tmp2:
            db2 = _make_temp_db(tmp2)
            tax.record_trade_tax(
                db2, settings,
                position_id="rev_m1", event_kind="CLOSE", lane="meme", venue="solana",
                symbol="WIF", side="LONG", opened_at=now - 600, closed_at=now,
                qty=100.0, entry_price=1.0, exit_price=21.0,
                gross_pnl_usd=2000.0, fees_usd=0.0, net_pnl_usd=2000.0,
                usd_eur_rate=1.0, fx_source="test",
            )
            tax.record_trade_tax(
                db2, settings,
                position_id="rev_p1", event_kind="CLOSE", lane="perp", venue="hyperliquid",
                symbol="ETH", side="SHORT", opened_at=now - 600, closed_at=now + 5,
                qty=1.0, entry_price=1000.0, exit_price=4000.0,
                gross_pnl_usd=-3000.0, fees_usd=0.0, net_pnl_usd=-3000.0,
                usd_eur_rate=1.0, fx_source="test",
            )
            s2 = tax.get_tax_summary(db2, settings, mode="LIVE")
            self.assertEqual(s2["buckets"][tax.BUCKET_SPOT]["estimated_tax_eur"], 840.0)
            self.assertEqual(s2["buckets"][tax.BUCKET_PERP]["loss_carryforward_eur"], 3000.0)
            self.assertEqual(s2["totals"]["estimated_tax_eur"], 840.0)

    def test_strict_paper_vs_live_isolation_and_csv_export(self):
        settings = _base_settings(mode="PAPER")
        now = time.time()
        # Record a PAPER trade and a LIVE trade
        tax.record_trade_tax(
            self.db, settings,
            position_id="paper_1", event_kind="CLOSE", lane="perp", venue="hyperliquid",
            symbol="SOL", side="LONG", opened_at=now - 300, closed_at=now,
            qty=10.0, entry_price=100, exit_price=400,
            gross_pnl_usd=3000.0, fees_usd=0.0, net_pnl_usd=3000.0,
            mode="PAPER", usd_eur_rate=0.92, fx_source="test",
        )
        tax.record_trade_tax(
            self.db, settings,
            position_id="live_1", event_kind="CLOSE", lane="meme", venue="solana",
            symbol="CBUCKS", side="LONG", opened_at=now - 300, closed_at=now + 2,
            qty=1000.0, entry_price=0.01, exit_price=1.51,
            gross_pnl_usd=1500.0, fees_usd=0.0, net_pnl_usd=1500.0,
            mode="LIVE", usd_eur_rate=0.92, fx_source="test",
        )
        live_sum = tax.get_tax_summary(self.db, settings, mode="LIVE")
        paper_sum = tax.get_tax_summary(self.db, settings, mode="PAPER")
        self.assertEqual(live_sum["totals"]["trades"], 1)
        self.assertEqual(paper_sum["totals"]["trades"], 1)
        self.assertEqual(live_sum["recent"][0]["symbol"], "CBUCKS")
        self.assertEqual(paper_sum["recent"][0]["symbol"], "SOL")

        live_csv = tax.export_tax_csv(self.db, settings, mode="LIVE")
        rows = list(csv.DictReader(io.StringIO(live_csv)))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["symbol"], "CBUCKS")
        self.assertEqual(rows[0]["mode"], "LIVE")
        self.assertEqual(rows[0]["tax_bucket"], tax.BUCKET_SPOT)
        self.assertIn("closed_at_cet", rows[0])
        self.assertIn("tax_delta_eur", rows[0])

    def test_idempotent_backfill_closed_positions(self):
        settings = _base_settings(mode="PAPER")
        now = time.time()
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO positions (id, ticket_id, opened_at, closed_at, lane, venue, symbol, group_name, side,
                   entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct, bars_held, max_bars,
                   stop_cloid, rule_hash, status, exit_reason, exit_price, gross_pnl_usd, fees_usd, funding_usd, slippage_usd, net_pnl_usd)
                   VALUES ('bf1-P2R','t1',?,?, 'meme','solana','SPEPE','SOLANA_MEME','LONG',
                           1.0,0.9,1.2,0.1,40,40,4,0.004,2,12,NULL,'rh','CLOSED','PARTIAL_2R',1.2,8.0,0.2,0.0,0.0,7.8)""",
                (now - 600, now - 100),
            )
            conn.execute(
                """INSERT INTO positions (id, ticket_id, opened_at, closed_at, lane, venue, symbol, group_name, side,
                   entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct, bars_held, max_bars,
                   stop_cloid, rule_hash, status, exit_reason, exit_price, gross_pnl_usd, fees_usd, funding_usd, slippage_usd, net_pnl_usd)
                   VALUES ('bf1','t1',?,?, 'meme','solana','SPEPE','SOLANA_MEME','LONG',
                           1.0,1.0,1.2,0.1,60,60,6,0.006,4,12,NULL,'rh','CLOSED','TRAILING_STOP',1.15,9.0,0.3,0.0,0.0,8.7)""",
                (now - 600, now),
            )
        with mock.patch("tax._fetch_frankfurter_rate", return_value=0.92):
            n1 = tax.backfill_closed_positions(self.db, settings)
            n2 = tax.backfill_closed_positions(self.db, settings)
        self.assertEqual(n1, 2)
        self.assertEqual(n2, 0)
        summary = tax.get_tax_summary(self.db, settings, mode="PAPER")
        self.assertEqual(summary["totals"]["trades"], 2)
        kinds = {r["position_id"]: r["event_kind"] for r in summary["recent"]}
        self.assertEqual(kinds["bf1-P2R"], "PARTIAL")
        self.assertEqual(kinds["bf1"], "CLOSE")


class TestMonitorAndControlsTaxHooks(unittest.TestCase):
    def setUp(self):
        tax.clear_fx_cache()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = _make_temp_db(self.tmp.name)
        self.settings = _base_settings(mode="PAPER")
        self.gov = RiskGovernor(self.db, self.settings)

    def tearDown(self):
        self.tmp.cleanup()

    def _insert_open_position(self, pos_id: str, lane: str = "perp", symbol: str = "BTC"):
        now = time.time() - 600
        venue = "hyperliquid" if lane == "perp" else "solana"
        grp = "BTC" if lane == "perp" else "SOLANA_MEME"
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO positions (id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                   entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct, bars_held, max_bars,
                   stop_cloid, rule_hash, status, fees_usd, funding_usd, slippage_usd)
                   VALUES (?,?,?,?,?,?,?,'LONG',100.0,95.0,110.0,5.0,10.0,1000.0,50.0,0.005,0,12,NULL,'rh','OPEN',0.35,0.0,0.0)""",
                (pos_id, f"tk-{pos_id}", now, lane, venue, symbol, grp),
            )
            row = conn.execute("SELECT * FROM positions WHERE id=?", (pos_id,)).fetchone()
        return dict(row)

    def test_monitor_partial_and_close_write_tax_ledger_without_double_count(self):
        self._insert_open_position("pos_hook_1", lane="perp", symbol="BTC")
        mon = MonitorAgent(self.db, self.gov, self.settings)
        pos = mon.active_positions["pos_hook_1"]
        with mock.patch("tax._fetch_frankfurter_rate", return_value=0.92):
            p_evt = mon._take_partial(pos, px=110.0, frac=0.30)
            c_evt = mon._close_position(pos, exit_px=112.0, reason="TRAILING_STOP", bars_held=4)

        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM tax_ledger ORDER BY id ASC").fetchall()]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["position_id"], "pos_hook_1-P2R")
        self.assertEqual(rows[0]["event_kind"], "PARTIAL")
        self.assertAlmostEqual(rows[0]["net_pnl_usd"], float(p_evt["net_pnl_usd"]), places=3)

        self.assertEqual(rows[1]["position_id"], "pos_hook_1")
        self.assertEqual(rows[1]["event_kind"], "CLOSE")
        self.assertAlmostEqual(rows[1]["net_pnl_usd"], float(c_evt["net_pnl_usd"]), places=3)

        # Backfill after live recording must add 0 rows (no double counting!)
        self.assertEqual(tax.backfill_closed_positions(self.db, self.settings), 0)

    def test_manual_close_writes_tax_ledger(self):
        self._insert_open_position("pos_manual_1", lane="meme", symbol="CBUCKS")
        with mock.patch("tax._fetch_frankfurter_rate", return_value=0.92):
            res = controls.manual_close_position(
                self.db, self.settings, "pos_manual_1",
                exit_price_override=120.0, notify_fn=lambda _: True,
            )
        self.assertTrue(res["ok"])
        with self.db.connect() as conn:
            rows = [dict(r) for r in conn.execute("SELECT * FROM tax_ledger WHERE position_id='pos_manual_1'").fetchall()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["tax_bucket"], tax.BUCKET_SPOT)
        self.assertEqual(rows[0]["event_kind"], "CLOSE")
        self.assertIn("MANUAL_CLOSE", rows[0]["note"] or "")


if __name__ == "__main__":
    unittest.main()
