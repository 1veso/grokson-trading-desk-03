"""Scale-out ignores peaks stored before this version started; one position counts as one trade;
position card shows +0.75R/+1.5R levels and sold state; RPC recovery probe runs outside the perp stop loop."""
from __future__ import annotations
import inspect, os, sys, tempfile, time, unittest
from pathlib import Path
from unittest import mock
DESK_ROOT = Path(__file__).resolve().parent.parent
if str(DESK_ROOT) not in sys.path:
    sys.path.insert(0, str(DESK_ROOT))
import server
from db import DeskDB, load_settings
from governor import RiskGovernor
from agents.monitor import MonitorAgent
from agents.reporter import ReporterAgent, group_closed_positions

ENTRY, RISK = 100.0, 2.0


def _ins(db, pid, status, qty, risk, net=0.0, lane="perp", side="LONG", exit_reason=None, closed_at=None, peak=None, partial=0):
    sg = -1 if side == "SHORT" else 1
    with db.connect() as c:
        c.execute("""INSERT INTO positions (id,ticket_id,opened_at,closed_at,lane,venue,symbol,group_name,side,entry_price,stop_price,
                     target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,rule_hash,status,fees_usd,slippage_usd,
                     net_pnl_usd,gross_pnl_usd,exit_reason,exit_price,peak_price,partial_taken)
                     VALUES (?,?,?,?,?,'hyperliquid','SOL','SOLANA',?,?,?,?,?,?,?,?,0.01,0,24,'h',?,0,0,?,?,?,?,?,?)""",
                  (pid, "t-" + pid, time.time() - 3600, closed_at, lane, side, ENTRY, ENTRY - sg * RISK, ENTRY + sg * 3 * RISK, RISK,
                   qty, qty * 100, risk, status, net, net, exit_reason, ENTRY + 1 if status == "CLOSED" else None, peak, partial))


class ScaleOutIgnoresStoredPeak(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = DeskDB(os.path.join(self.tmp, "t.db")); self.db.init_schema()
        self.db.set_meta("paper_equity", "10000.000000")
        self.s = load_settings(DESK_ROOT / "settings.yaml")
        self.gov = RiskGovernor(self.db, self.s)

    def legs(self):
        with self.db.connect() as c:
            return [r["id"] for r in c.execute("SELECT id FROM positions WHERE status='CLOSED'")]

    def px(self, side, r):
        return ENTRY + (-1 if side == "SHORT" else 1) * r * RISK

    def test_peak_before_update_now_plus_0_2r_sells_nothing(self):
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side):
                self.setUp()
                _ins(self.db, "p1", "OPEN", 10, 20, side=side, peak=self.px(side, 1.6), partial=0)
                m = MonitorAgent(self.db, self.gov, self.s)  # this version starts
                ev = m.check_perp_live({"SOL": self.px(side, 0.2)})
                self.assertEqual(ev, [])
                self.assertEqual(self.legs(), [])
                pos = m.active_positions["p1"]
                self.assertAlmostEqual(float(pos["qty"]), 10.0)
                self.assertEqual(int(pos["partial_taken"] or 0), 0)
                # stored peak is untouched for the trail logic
                self.assertAlmostEqual(float(pos["peak_price"]), self.px(side, 1.6))
                # a restart of this version still does not sell on the stored peak
                m2 = MonitorAgent(self.db, self.gov, self.s)
                self.assertEqual([e for e in m2.check_perp_live({"SOL": self.px(side, 0.2)}) if e.get("partial")], [])
                self.assertEqual([l for l in self.legs() if "-P" in l], [])

    def test_level_reached_after_start_sells(self):
        for side in ("LONG", "SHORT"):
            with self.subTest(side=side):
                self.setUp()
                _ins(self.db, "p1", "OPEN", 10, 20, side=side, peak=ENTRY)
                m = MonitorAgent(self.db, self.gov, self.s)
                self.assertEqual(m.check_perp_live({"SOL": self.px(side, 0.2)}), [])
                ev = m.check_perp_live({"SOL": self.px(side, 0.8)})
                self.assertEqual([e["exit_reason"] for e in ev], ["PARTIAL_075R"])

    def test_post_start_peak_still_counts_after_pullback_and_restart(self):
        _ins(self.db, "p1", "OPEN", 10, 20, peak=ENTRY)
        m = MonitorAgent(self.db, self.gov, self.s)
        m.check_perp_live({"SOL": self.px("LONG", 0.5)})
        # peak seen after start is remembered by this version across a restart
        m._scale_peaks["p1"] = self.px("LONG", 0.8)
        m._save_scale_peaks()
        m2 = MonitorAgent(self.db, self.gov, self.s)
        ev = m2.check_perp_live({"SOL": self.px("LONG", 0.3)})
        self.assertEqual([e["exit_reason"] for e in ev], ["PARTIAL_075R"])

    def test_bar_started_before_version_start_is_not_a_scale_observation(self):
        _ins(self.db, "p1", "OPEN", 10, 20, peak=self.px("LONG", 1.6))
        m = MonitorAgent(self.db, self.gov, self.s)
        t0 = int((m._scale_started_at - 600) * 1000)
        ev = m.check_bar("SOL", {"t": t0, "T": t0 + 299999, "h": self.px("LONG", 1.6), "l": self.px("LONG", 0.2), "c": self.px("LONG", 0.2)})
        self.assertEqual([e for e in ev if e.get("partial")], [])
        self.assertEqual(self.legs(), [])


class OnePositionOneTrade(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "t.db")
        self.db = DeskDB(self.path); self.db.init_schema()
        self.db.set_meta("paper_equity", "10000.000000")
        self.s = load_settings(DESK_ROOT / "settings.yaml")
        now = time.time()
        # p1: 30% at +0.75R (+4.5), 50% at +1.5R (+15), rest stopped (-4) => +15.5 on original risk 20 => +0.775R, win
        _ins(self.db, "p1-P075", "CLOSED", 3, 6, net=4.5, exit_reason="PARTIAL_075R", closed_at=now - 300)
        _ins(self.db, "p1-P150", "CLOSED", 5, 10, net=15.0, exit_reason="PARTIAL_15R", closed_at=now - 200)
        _ins(self.db, "p1", "CLOSED", 2, 4, net=-4.0, exit_reason="STOP", closed_at=now - 100)
        # p2: plain loser -1R
        _ins(self.db, "p2", "CLOSED", 10, 20, net=-20.0, exit_reason="STOP", closed_at=now - 50)
        # p3: still open, first leg already sold -> not a finished trade
        _ins(self.db, "p3-P075", "CLOSED", 3, 6, net=4.5, exit_reason="PARTIAL_075R", closed_at=now - 10)
        _ins(self.db, "p3", "OPEN", 7, 14)

    def test_group_helper(self):
        with self.db.connect() as c:
            rows = c.execute("SELECT * FROM positions WHERE status='CLOSED' ORDER BY closed_at").fetchall()
        g = {r["id"]: r for r in group_closed_positions(rows)}
        self.assertEqual(sorted(g), ["p1", "p2"])
        self.assertAlmostEqual(g["p1"]["net_pnl_usd"], 15.5)
        self.assertAlmostEqual(g["p1"]["risk_usd"], 20.0)
        self.assertEqual(g["p1"]["legs"], 3)

    def test_reporter_counts_positions(self):
        rep = ReporterAgent(self.db, RiskGovernor(self.db, self.s), self.s)
        t = rep.pnl_attribution()["totals"]
        self.assertEqual(t["trades"], 2)
        self.assertEqual(t["wins"], 1)
        self.assertAlmostEqual(t["win_rate_pct"], 50.0)
        self.assertAlmostEqual(t["avg_r"], round((15.5 / 20.0 + -1.0) / 2, 2))
        self.assertAlmostEqual(t["net_usd"], -4.5)

    def test_hud_counts_positions(self):
        with mock.patch.object(server, "DB_PATH", Path(self.path)), \
             mock.patch.object(server, "get_cached_mids", return_value={"mids": {"SOL": 100.0}, "ok": True, "updated_at": time.time()}):
            st = server.build_live_state()
        self.assertEqual(st["closed_trades_count"], 2)
        ids = sorted(t["id"] for t in st["recent_closed_trades"])
        self.assertEqual(ids, ["p1", "p2"])
        p1 = next(t for t in st["recent_closed_trades"] if t["id"] == "p1")
        self.assertAlmostEqual(p1["net_pnl_usd"], 15.5)
        self.assertAlmostEqual(p1["r_multiple"], 0.775, places=3)
        self.assertEqual(st["promotion_check"]["closed_trades"], 2)

    def test_telegram_profit_report_counts_positions(self):
        import telegram_bot
        tg = telegram_bot.TelegramController.__new__(telegram_bot.TelegramController)
        tg.db = self.db
        tg.governor = RiskGovernor(self.db, self.s)
        txt = tg._format_profit_report()
        self.assertIn("Closed: 2 (1W / 1L, 50% win)", txt)


class ScaleLevelsOnCard(unittest.TestCase):
    def test_levels_and_sold_state(self):
        tmp = tempfile.mkdtemp(); path = os.path.join(tmp, "t.db")
        db = DeskDB(path); db.init_schema(); db.set_meta("paper_equity", "10000")
        _ins(db, "a", "OPEN", 10, 20)
        _ins(db, "b", "OPEN", 7, 14, partial=1)
        _ins(db, "b-P075", "CLOSED", 3, 6, net=4.5, exit_reason="PARTIAL_075R", closed_at=time.time())
        _ins(db, "s", "OPEN", 2, 4, side="SHORT", partial=2)
        _ins(db, "s-P075", "CLOSED", 3, 6, net=4.5, side="SHORT", exit_reason="PARTIAL_075R", closed_at=time.time())
        _ins(db, "s-P150", "CLOSED", 5, 10, net=15, side="SHORT", exit_reason="PARTIAL_15R", closed_at=time.time())
        _ins(db, "m", "OPEN", 1, 1, lane="meme")
        with mock.patch.object(server, "DB_PATH", Path(path)), \
             mock.patch.object(server, "get_cached_mids", return_value={"mids": {"SOL": 100.0}, "ok": True, "updated_at": time.time()}):
            st = server.build_live_state()
        pos = {p["id"]: p for p in st["positions"]}
        a = pos["a"]["scale_out_levels"]
        self.assertEqual([lv["r"] for lv in a], [0.75, 1.5])
        self.assertAlmostEqual(a[0]["price"], 101.5); self.assertAlmostEqual(a[1]["price"], 103.0)
        self.assertEqual([lv["sold"] for lv in a], [False, False])
        self.assertEqual([lv["sold"] for lv in pos["b"]["scale_out_levels"]], [True, False])
        s = pos["s"]["scale_out_levels"]
        self.assertAlmostEqual(s[0]["price"], 98.5); self.assertAlmostEqual(s[1]["price"], 97.0)
        self.assertEqual([lv["sold"] for lv in s], [True, True])
        self.assertNotIn("scale_out_levels", pos["m"])
        html = (DESK_ROOT / "static" / "index.html").read_text()
        self.assertIn("p.scale_out_levels", html)
        self.assertIn("SOLD", html)


class RpcProbeOwnThread(unittest.TestCase):
    def test_probe_not_in_perp_stop_loop(self):
        import run
        src_perp = inspect.getsource(run.DeskRunner._perp_exit_loop) if hasattr(run, "DeskRunner") else None
        if src_perp is None:
            cls = next(c for _, c in inspect.getmembers(run, inspect.isclass) if hasattr(c, "_perp_exit_loop"))
            src_perp = inspect.getsource(cls._perp_exit_loop)
            src_rpc = inspect.getsource(cls._rpc_recover_loop)
            src_run = inspect.getsource(cls.run_forever)
        self.assertNotIn("_rpc_recover_tick", src_perp)
        self.assertIn("_rpc_recover_tick", src_rpc)
        self.assertIn("rpc-recovery", src_run)


if __name__ == "__main__":
    unittest.main()
