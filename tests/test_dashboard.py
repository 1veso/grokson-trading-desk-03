# dashboard read-model + server tests. temp DB + temp run dir only; nothing touches desk.db, run/ or the network.
import contextlib, hashlib, io, json, os, re, sys, tempfile, threading, time, unittest, urllib.request
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "dashboard"))
import config, settings, ledger, book, report, desk, util   # noqa: E402

_orig = (book.watcher_running, desk._lock_held, desk._alive)
import readmodel as rm      # noqa: E402  (installs read-only lock shims at import)
# Load dashboard/server.py by path: readmodel puts the desk root first on sys.path, so a plain
# `import server` would bind the live HUD server (server.py), which has no serve().
import importlib.util       # noqa: E402
_spec = importlib.util.spec_from_file_location("dashboard_server", os.path.join(HERE, "dashboard", "server.py"))
server = importlib.util.module_from_spec(_spec); _spec.loader.exec_module(server)
book.watcher_running, desk._lock_held, desk._alive = _orig   # keep other test modules unaffected

REAL_DB = os.path.join(HERE, "desk.db")
OWNERS = [f"DashOwner{i}" for i in range(10)]
MINTS = {k: (f"Dash{i}Mint" + "A" * 44)[:44] for i, k in enumerate(("open", "partial", "closed", "stale"), 1)}  # base58-valid


def snap():
    cohort = {o: {"raw0": "1000", "accounts": [f"acc_{o}"], "slot": 100} for o in OWNERS}
    return {"creator": "DashDev", "dev0_raw": "100", "dev_accounts": ["acc_dev"], "dev0_pct": 0.1,
            "cohort": cohort, "cohort0_sum": "10000", "supply_raw": "100000", "slot_min": 100, "slot_max": 100,
            "commitment": "confirmed", "at": time.time()}


def pool(mint):
    return {"pair": ("Pool" + mint)[:44], "dex": "raydium", "quote": settings.WSOL, "price": 1.0, "liq_usd": 50000.0,
            "buys_1h": 10, "sells_1h": 10, "symbol": "TST"}


def digest(p):
    h = hashlib.sha256()
    for f in (p, p + "-wal"):
        if os.path.exists(f):
            with open(f, "rb") as fh:
                h.update(fh.read())
            h.update(str(os.stat(f).st_mtime_ns).encode())
    return h.hexdigest()


class Dash(unittest.TestCase):
    def setUp(self):
        self.real_before = digest(REAL_DB) if os.path.exists(REAL_DB) else None
        self.tmp = tempfile.mkdtemp()
        config.DB_PATH = os.path.join(self.tmp, "dash.db")
        import fundfix; config.FUNDING_FILE = fundfix.funded(self.tmp)   # temp gate, FUNDED
        ledger.reset_cache(); ledger.connect()
        for target, val in ((desk, "RUN"), (desk, "TRIAL"), (desk, "ROUTINES")):
            v = {"RUN": self.tmp, "TRIAL": os.path.join(self.tmp, "trial.json"), "ROUTINES": os.path.join(self.tmp, "routines.json")}[val]
            p = mock.patch.object(target, val, v); p.start(); self.addCleanup(p.stop)
        for obj, name, fn in ((book, "watcher_running", rm._watcher_running_ro), (desk, "_lock_held", rm._lock_held_ro),
                              (desk, "_alive", rm._alive_ro)):
            p = mock.patch.object(obj, name, fn); p.start(); self.addCleanup(p.stop)
        self.assertNotEqual(os.path.abspath(ledger.path()), os.path.abspath(REAL_DB))
        self.now = time.time()
        with ledger.write() as c:
            for s in ("watcher", "rpc", "market"):
                c.execute("INSERT OR REPLACE INTO health(source,last_ok,failures) VALUES(?,?,0)", (s, self.now))

    def tearDown(self):
        ledger.reset_cache()
        del config.DB_PATH
        # the live desk.db is written by watchd continuously; only check this suite never created files in it
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "desk.db")))

    def heartbeat(self, age):
        with open(os.path.join(self.tmp, "heartbeat.json"), "w") as f:
            json.dump({"pid": 999999, "alive_at": self.now - age, "ok_at": self.now - age, "cycle": 5,
                       "cycle_sec": 0.5, "last_error": None, "open_positions": 0, "paper": True}, f)

    def open_pos(self, key, qty=25_000_000, cost=25.0):
        m = MINTS[key]
        p = {"mint": m, "symbol": key.upper(), "decimals": 6, "snap": snap(), "pool": pool(m), "price": 1.0,
             "price_at": time.time(), "x_read": "ok", "check_id": abs(hash(key)) % 10 ** 9, "evidence": []}
        with ledger.write() as c:
            return book._insert_position(c, p, qty, cost, f"paper-entry:{key}", "test")

    def mark(self, pid, price, age=1):
        with ledger.write() as c:
            c.execute("UPDATE positions SET mark_price=?, mark_at=?, peak=MAX(peak,?) WHERE id=?",
                      (price, self.now - age, price, pid))

    def exit(self, pid, reason, kind, frac, fill=None):
        with mock.patch.object(config, "PAPER", False):
            with ledger.write() as c:
                rid = book.create_exit(c, book.position(pid, c), reason, kind, frac)
            if fill:
                book.apply_fill(rid, fill[0], fill[1], f"manual:{pid}:{reason}", "manual")
        return rid

    def book_of_four(self):
        a = self.open_pos("open"); self.mark(a, 1.2)                              # +5.00 unrealized
        b = self.open_pos("partial")
        self.exit(b, "take_profit", "partial", 0.5, (12_500_000, 20.0))          # realized 20 - 12.5 = +7.50
        self.mark(b, 1.4)                                                        # 12.5 x 1.4 - 12.5 = +5.00
        c = self.open_pos("closed")
        self.exit(c, "stop", "full", 1.0, (25_000_000, 17.0))                    # realized -8.00
        d = self.open_pos("stale"); self.mark(d, 3.0, age=settings.get("PRICE_STALE_SEC") + 30)   # unpriced
        return a, b, c, d

    def report_totals(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            txt = report.run()
        hist = txt.split("== all history")[1]
        realized = float(re.search(r"realized pnl \$([+-][\d.]+)", hist).group(1))
        unreal = float(re.search(r"unrealized \$([+-][\d.]+) on priced holdings", txt).group(1))
        unpriced = re.search(r"stale/unpriced: (.*)", txt).group(1)
        return realized, unreal, unpriced

    # ---------------------------------------------------------------- tests
    def test_totals_match_report(self):
        self.book_of_four()
        realized, unreal, unpriced = self.report_totals()
        s = rm.snapshot()
        m = s["money"]
        self.assertTrue(s["ok"])
        self.assertAlmostEqual(m["realized_usd"], realized, places=2)
        self.assertAlmostEqual(m["unrealized_usd"], unreal, places=2)
        self.assertAlmostEqual(m["realized_usd"], -0.5, places=6)                  # +7.50 - 8.00
        self.assertAlmostEqual(m["unrealized_usd"], 10.0, places=6)
        self.assertAlmostEqual(m["net_usd"], 9.5, places=6)                      # no double-subtraction of costs
        self.assertEqual(m["unpriced_symbols"], ["STALE"]); self.assertIn("STALE", unpriced)
        self.assertFalse(m["net_complete"])
        self.assertEqual((m["entry_fills"], m["exit_fills"], m["fills_total"]), (4, 2, 6))
        self.assertAlmostEqual(m["open_basis_usd"], 25 + 12.5 + 25, places=6)
        by = {p["symbol"]: p for p in s["positions"]}
        self.assertEqual(by["CLOSED"]["status"], "closed")
        self.assertIsNone(by["STALE"]["unrealized_usd"])
        self.assertIn("tripwires", by["OPEN"]); self.assertNotIn("tripwires", by["CLOSED"])
        dev = next(t for t in by["OPEN"]["tripwires"] if t["rule"] == "dev_balance_drop")
        self.assertEqual(dev["state"], "disarmed")                               # 0.1% < arm threshold
        self.assertIn("does NOT protect", dev["explicit"])
        self.assertIn("NOT confirmed", dev["evidence_kind"])
        perf = s["performance"]
        self.assertEqual([round(p["cum_realized_usd"], 2) for p in perf["points"]], [7.5, -0.5])
        self.assertFalse(perf["equity_available"])

    def test_empty_state(self):
        self.heartbeat(5)
        s = rm.snapshot()
        self.assertTrue(s["ok"])
        m = s["money"]
        self.assertEqual((m["fills_total"], m["open_positions"]), (0, 0))
        self.assertEqual(m["unrealized_usd"], 0.0)                                # nothing held: 0 exposure, not missing
        self.assertEqual(s["positions"], []); self.assertEqual(s["pending"], []); self.assertEqual(s["performance"]["points"], [])
        src = {x["name"]: x for x in s["sources"]}
        for n in ("rugcheck", "jupiter", "xai"):
            self.assertEqual(src[n]["state"], "unavailable")                     # no observation: never "0" or "ok"
        self.assertFalse(s["trial"]["active"]); self.assertNotIn("remaining_sec", s["trial"])
        self.assertEqual(len(s["trial"]["checks"]), len(desk.activation_checks(self.now)))
        self.assertEqual(len(s["components"]), 5)
        sp = s["spend"]
        self.assertEqual(sp["budget_usd_per_day"], settings.get("XAI_DAILY_BUDGET_USD"))
        self.assertIn("not a guaranteed maximum", sp["caveat"])
        scan = next(r for r in s["schedules"]["routines"] if r.get("desk_flag") == "scan")
        self.assertTrue(scan["enabled"]); self.assertIsNone(scan["last_run"]); self.assertFalse(scan["observed"])
        self.assertEqual(scan["observed_text"], "first scheduled run not yet observed")
        self.assertTrue(s["readiness"]["missing"])                         # no evidence in an empty ledger
        self.assertFalse(s["readiness"]["entries_permitted"])
        rep = next(r for r in s["schedules"]["routines"] if r["key"] == "report")
        self.assertTrue(rep["enabled"]); self.assertIsNotNone(rep["next_run"])

    def test_stale_heartbeat(self):
        self.heartbeat(settings.get("HEARTBEAT_STALE_SEC") + 400)
        s = rm.snapshot()
        w = s["runtime"]["watchd"]
        self.assertTrue(w["stale"]); self.assertGreater(w["heartbeat_age_sec"], settings.get("HEARTBEAT_STALE_SEC"))
        self.assertFalse(w["running"])                                           # no lock holder in the temp run dir
        self.assertNotEqual(s["runtime"]["status_rc"], 0)
        ww = next(c for c in s["components"] if c["name"] == "Wallet Watch")
        self.assertEqual(ww["state"], "down")

    def test_pending_exit_request(self):
        pid = self.open_pos("open"); self.mark(pid, 0.5)
        rid = self.exit(pid, "stop", "full", 1.0)
        s = rm.snapshot()
        self.assertEqual([r["id"] for r in s["pending"]], [rid])
        self.assertEqual(s["pending"][0]["stage"], "exit signal: awaiting fill")
        self.assertEqual(s["money"]["exit_fills"], 0); self.assertEqual(s["money"]["realized_usd"], 0)
        p = s["positions"][0]
        self.assertEqual(p["pending"], [rid]); self.assertAlmostEqual(p["qty_ui"], 25.0)   # a signal is not a fill
        ex = next(c for c in s["components"] if c["name"] == "Paper Execution")
        self.assertEqual(ex["state"], "pending")
        items = rm.activity_since(None)["items"]
        self.assertFalse([i for i in items if i["t"] == "tr" and i["kind"] != "fill_open"])

    def test_filled_exit(self):
        pid = self.open_pos("closed")
        rid = self.exit(pid, "stop", "full", 1.0, (25_000_000, 17.0))
        s = rm.snapshot()
        er = next(r for r in s["exit_requests"] if r["id"] == rid)
        self.assertEqual((er["status"], er["stage"]), ("filled", "completed exit"))
        self.assertEqual(len(er["fills"]), 1); self.assertEqual(s["pending"], [])
        self.assertAlmostEqual(s["money"]["realized_usd"], -8.0)
        a1 = rm.activity_since(None)
        fills = [i for i in a1["items"] if i["t"] == "tr"]
        self.assertEqual(sorted(i["kind"] for i in fills), ["fill_close", "fill_open"])
        self.assertTrue(all(i["fill"] for i in fills))
        self.assertEqual(len({i["uid"] for i in a1["items"]}), len(a1["items"]))      # unique uids
        self.assertEqual(rm.activity_since(a1["cursor"])["items"], [])               # cursor: nothing new twice

    def test_server_is_read_only_and_redacts(self):
        key, rpc = "xai-TESTSECRETabcdefghijklmnop", "https://rpc.example.com/?api-key=SEKRETabc123456"
        stack = contextlib.ExitStack(); self.addCleanup(stack.close)
        stack.enter_context(mock.patch.dict(os.environ, {"XAI_API_KEY": key}))
        stack.enter_context(mock.patch.object(config, "RPC_URL", rpc))
        self.book_of_four()
        with ledger.write() as c:
            c.execute("INSERT INTO grok_calls(time,job,status,http_status,model,error) VALUES(?,?,?,?,?,?)",
                      (self.now, "verify", "http_error", 401, config.MODEL, f"bad key {key} via {rpc} Bearer {key}"))
            c.execute("INSERT INTO events(time,kind,severity,message,data) VALUES(?,?,?,?,?)",
                      (self.now, "degraded", "warn", f"rpc {rpc} failed", json.dumps({"url": rpc})))
        ledger.q1("PRAGMA wal_checkpoint(TRUNCATE)")
        before = digest(ledger.path())
        srv = server.serve("127.0.0.1", 0)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True); th.start()
        self.addCleanup(srv.server_close); self.addCleanup(srv.shutdown)
        base = f"http://127.0.0.1:{port}"
        out = []
        paths = ["/", "/static/app.js", "/api/ping", "/api/snapshot", "/api/activity", "/api/activity?ev=0&gc=0",
                 f"/api/token?mint={MINTS['open']}&range=all", f"/api/token?mint={MINTS['closed']}&range=24h",
                 "/api/report.txt"] + [f"/api/export/{n}" for n in rm.EXPORTS]
        for _ in range(2):
            for p in paths:
                with urllib.request.urlopen(base + p, timeout=10) as r:
                    self.assertEqual(r.status, 200, p); out.append(r.read().decode())
        req = urllib.request.Request(base + "/api/snapshot", data=b"x", method="POST")
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(e.exception.code, 405)
        blob = "\n".join(out)
        for secret in ("TESTSECRET", "SEKRETabc123456", key, rpc):
            self.assertNotIn(secret, blob)
        self.assertIn("<redacted>", blob)
        snap = json.loads(out[3])
        self.assertTrue(snap["ok"]); self.assertEqual(snap["config"]["paper"], config.PAPER)
        self.assertAlmostEqual(snap["money"]["realized_usd"], -0.5, places=6)
        self.assertIn("costs.csv", rm.EXPORTS)
        self.assertEqual(digest(ledger.path()), before)                         # db + wal bytes and mtimes unchanged
        if self.real_before is not None:
            self.assertTrue(os.path.exists(REAL_DB))

    def test_ro_connection_cannot_write(self):
        c = rm.ro_connect()
        import sqlite3
        with self.assertRaises(sqlite3.Error):
            c.execute("INSERT INTO events(time,kind,severity,message) VALUES(1,'x','info','x')")
        c.close()


if __name__ == "__main__":
    unittest.main()
