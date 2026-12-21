import json, os, sys, tempfile, threading, time, unittest, urllib.request, urllib.error
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE)

import feeds
import server
from db import DeskDB, load_settings
from governor import RiskGovernor
from agents.monitor import MonitorAgent
from controls import ManualCloseError, manual_close_position


def mk_db():
    d = DeskDB(os.path.join(tempfile.mkdtemp(), "mc.db"))
    d.init_schema()
    d.set_meta("paper_equity", "10000.000000")
    return d


def insert_pos(d, pid, lane, symbol, side, entry, stop, target, qty, fees, slip):
    with d.connect() as c:
        c.execute("""INSERT INTO positions (id,ticket_id,opened_at,lane,venue,symbol,group_name,side,entry_price,stop_price,
                     target_price,r_unit,qty,notional_usd,risk_usd,risk_pct,bars_held,max_bars,rule_hash,status,fees_usd,slippage_usd)
                     VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,3,12,'h','OPEN',?,?)""",
                  (pid, "t-" + pid, time.time(), lane, "hyperliquid" if lane == "perp" else "solana", symbol, lane, side,
                   entry, stop, target, abs(entry - stop), qty, entry * qty, abs(entry - stop) * qty, 0.01, fees, slip))


def settings():
    s = dict(load_settings()); s["mode"] = "PAPER"; return s


def row(d, pid):
    with d.connect() as c:
        return dict(c.execute("SELECT * FROM positions WHERE id=?", (pid,)).fetchone())


class ManualClose(unittest.TestCase):
    def setUp(self):
        self.p = mock.patch.object(feeds, "jupiter_sell_price", return_value=None); self.p.start()
        self.d = mk_db(); self.s = settings(); self.sent = []

    def tearDown(self):
        self.p.stop()

    def test_paper_short_perp_ondo(self):
        insert_pos(self.d, "ondo1", "perp", "ONDO", "SHORT", 1.00, 1.05, 0.90, 10000.0, 3.5, 1.0)
        res = manual_close_position(self.d, self.s, "ondo1", price_fn=lambda p: (0.95, "test"), notify_fn=self.sent.append)
        r = row(self.d, "ondo1")
        self.assertEqual(r["status"], "CLOSED"); self.assertEqual(r["exit_reason"], "MANUAL_CLOSE")
        self.assertAlmostEqual(r["net_pnl_usd"], 492.175, places=3)
        self.assertAlmostEqual(res["net_pnl_usd"], 492.175, places=3)
        self.assertAlmostEqual(res["equity"], 10492.175, delta=0.011)
        self.assertEqual(res["exit_reason"], "MANUAL_CLOSE"); self.assertEqual(res["side"], "SHORT")
        self.assertTrue(self.sent and self.sent[0].startswith("[PAPER] MANUAL CLOSE SHORT ONDO"))
        with self.d.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE event_type='POSITION_CLOSED' AND symbol='ONDO'").fetchone()[0], 1)

    def test_paper_long_meme(self):
        insert_pos(self.d, "meme1", "meme", "CHEESE", "LONG", 0.001, 0.0009, 0.0012, 200000.0, 0.5, 0.2)
        res = manual_close_position(self.d, self.s, "meme1", exit_price_override=0.0012, notify_fn=lambda t: (_ for _ in ()).throw(RuntimeError("tg down")))
        r = row(self.d, "meme1")
        self.assertEqual((r["status"], r["exit_reason"]), ("CLOSED", "MANUAL_CLOSE"))
        self.assertAlmostEqual(r["net_pnl_usd"], 38.7, places=4)
        self.assertAlmostEqual(RiskGovernor(self.d, self.s).get_equity(), 10038.7, places=3)
        self.assertTrue(res["ok"])

    def test_404_409_helper(self):
        with self.assertRaises(ManualCloseError) as cm:
            manual_close_position(self.d, self.s, "nope")
        self.assertEqual(cm.exception.status, 404)
        insert_pos(self.d, "x", "perp", "ETH", "LONG", 100, 95, 110, 1, 0, 0)
        manual_close_position(self.d, self.s, "x", exit_price_override=101, notify_fn=lambda t: None)
        with self.assertRaises(ManualCloseError) as cm:
            manual_close_position(self.d, self.s, "x", exit_price_override=101, notify_fn=lambda t: None)
        self.assertEqual(cm.exception.status, 409)

    def test_monitor_does_not_double_close(self):
        insert_pos(self.d, "ondo2", "perp", "ONDO", "SHORT", 1.00, 1.05, 0.90, 10000.0, 3.5, 1.0)
        mon = MonitorAgent(self.d, RiskGovernor(self.d, self.s), self.s)
        self.assertIn("ondo2", mon.active_positions)
        manual_close_position(self.d, self.s, "ondo2", exit_price_override=0.95, notify_fn=lambda t: None)
        eq = RiskGovernor(self.d, self.s).get_equity()
        evts = mon.check_bar("ONDO", {"h": 1.10, "l": 0.99, "c": 1.08})  # would hit the stop
        self.assertEqual([e for e in evts if e.get("position_id") == "ondo2"], [])
        self.assertNotIn("ondo2", mon.active_positions)
        r = row(self.d, "ondo2")
        self.assertEqual(r["exit_reason"], "MANUAL_CLOSE"); self.assertAlmostEqual(r["net_pnl_usd"], 492.175, places=3)
        self.assertAlmostEqual(RiskGovernor(self.d, self.s).get_equity(), eq, places=6)
        with self.d.connect() as c:
            self.assertEqual(c.execute("SELECT COUNT(*) FROM events WHERE event_type='POSITION_CLOSED'").fetchone()[0], 1)


class HttpEndpoint(unittest.TestCase):
    def test_http_200_409_404(self):
        d = mk_db(); s = settings()
        insert_pos(d, "ondo3", "perp", "ONDO", "SHORT", 1.00, 1.05, 0.90, 10000.0, 3.5, 1.0)
        with mock.patch.object(server, "DeskDB", lambda *a, **k: DeskDB(d.db_path)), \
             mock.patch.object(server, "load_settings", lambda *a, **k: s), \
             mock.patch("controls._send_telegram_best_effort", lambda *a: False):
            httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DeskHandler)
            t = threading.Thread(target=httpd.serve_forever, daemon=True); t.start()
            base = "http://127.0.0.1:%d" % httpd.server_address[1]

            def post(path, body):
                req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST", headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req, timeout=5) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())
            try:
                st, j = post("/api/positions/ondo3/close", {"exit_price_override": 0.95})
                self.assertEqual(st, 200); self.assertEqual(j["exit_reason"], "MANUAL_CLOSE")
                self.assertAlmostEqual(j["net_pnl_usd"], 492.175, places=3)
                self.assertEqual(post("/api/positions/ondo3/close", {})[0], 409)
                self.assertEqual(post("/api/positions/missing/close", {})[0], 404)
            finally:
                httpd.shutdown(); httpd.server_close()


if __name__ == "__main__":
    unittest.main()
