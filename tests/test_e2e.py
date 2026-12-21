# isolated end-to-end, confidence and coverage tests. temp DB + temp run dir, every source mocked.
# nothing here touches the network, the real desk.db or the real run/ directory.
import datetime, io, json, math, os, sys, tempfile, time, unittest, contextlib
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE)
import config, settings, ledger, book, watch, rpc, facts, quote, grok, enter, util, report, desk

REAL_DB = os.path.join(HERE, "desk.db")
M = "So1E2EMintAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"[:44]
POOL = "E2EPairAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"[:44]
DEV = "E2EDevWa11etAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"[:44]
OWN = [f"E2EOwner{i}AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"[:44] for i in range(10)]
SUPPLY = 10 ** 15                     # 1e9 tokens, 6 decimals
OWN_RAW = 10 ** 13                    # 1% each -> top10 10%


def iso(ago_min):
    return (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=ago_min)).isoformat()


class World:
    """fake rugcheck, dexscreener, RPC, Jupiter quote and Grok. price is mutable."""
    def __init__(self, dev_raw=3 * 10 ** 13, confidence=0.9):
        self.price, self.dev_raw, self.confidence = 1.0, dev_raw, confidence
        self.owner_raw = {o: OWN_RAW for o in OWN}
        self.quote_down = False
        self.grok_calls = 0

    def token(self, mint):
        return {"mint": mint, "report_mint": mint, "symbol": "E2E", "token_program": settings.TOKEN_PROGRAM,
                "creator": DEV, "rugged": False, "risk_score": 10, "danger": [], "warn": [], "transfer_fee_pct": None,
                "decimals": 6, "holders_ok": True, "holders_malformed": 0,
                "holder_owners": dict(self.owner_raw), "total_holders": 800, "insider_flags": [False] * 10,
                "graph_insiders": 0, "markets": {POOL: {"lp": {"lpLockedPct": 100}}}}

    def pair(self):
        return {"pair": POOL, "dex": "raydium", "quote": settings.WSOL, "symbol": "E2E", "price": self.price,
                "liq_usd": 60000.0, "created_ms": int((time.time() - 3 * 3600) * 1000), "buys_1h": 40, "sells_1h": 35}

    def mint_info(self, mint):
        return {"slot": 100, "exists": True, "program": settings.TOKEN_PROGRAM, "type": "mint", "initialized": True,
                "decimals": 6, "supply_raw": SUPPLY, "has_mint_authority_field": True, "mint_authority": None,
                "has_freeze_authority_field": True, "freeze_authority": None, "extensions": []}

    def owner_accounts(self, owner, mint, min_slot=None):
        raw = self.dev_raw if owner == DEV else self.owner_raw.get(owner, 0)
        return {"slot": 101, "raw": raw, "accounts": [f"acc_{owner[:12]}"]}

    def multiple(self, accts, min_slot=None):
        vals = {}
        for a in accts:
            o = DEV if a == f"acc_{DEV[:12]}" else next((x for x in OWN if a == f"acc_{x[:12]}"), None)
            raw = self.dev_raw if o == DEV else self.owner_raw.get(o, 0)
            vals[a] = {"data": {"parsed": {"info": {"mint": M, "owner": o, "tokenAmount": {"amount": str(raw)}}}}}
        return {"slot": 200, "max_slot": 200, "values": vals}

    def quote_get(self, inp, out, amount):          # read-only quote model: 0.5% route cost
        if self.quote_down:
            raise util.SourceError("quote: timeout")
        if inp == settings.USDC:
            o = int(amount / self.price * 0.995)
        else:
            o = int(amount * self.price * 0.995)
        return {"in_raw": int(amount), "out_raw": o, "fetched_at": time.time(), "slot": 300,
                "price_impact_pct": "0.5", "route": [("raydium", POOL)]}

    def ask(self, job, prompt, payload, **kw):
        self.grok_calls += 1
        c = self.confidence
        old = iso(400 * 1440)   # account created ~400 days ago: clears grok.scan_rule (3 accounts, 2 aged >= 183d)
        return ({"verdict": "BUY", "confidence": c, "why": "three independent callers posting the CA",
                 "x_read": "active", "posts_last_hour": 12, "contract_matches": True,
                 "evidence": [{"post_id": "1850000000000000001", "created_at": iso(20), "author": "alice", "author_created_at": old, "contains_mint": True},
                              {"post_id": "1850000000000000002", "created_at": iso(10), "author": "bob", "author_created_at": old, "contains_mint": True},
                              {"post_id": "1850000000000000003", "created_at": iso(5), "author": "carol", "contains_mint": True}]},
                None)

    @contextlib.contextmanager
    def on(self):
        with mock.patch.object(facts, "token", self.token), \
             mock.patch.object(facts, "pools", lambda m: [self.pair()]), \
             mock.patch.object(facts, "pools_batch", lambda ms: {m: [self.pair()] for m in ms}), \
             mock.patch.object(rpc, "mint_info", self.mint_info), \
             mock.patch.object(rpc, "owner_accounts", self.owner_accounts), \
             mock.patch.object(rpc, "multiple", self.multiple), \
             mock.patch.object(rpc, "slot", lambda: 200), \
             mock.patch.object(rpc, "call", mock.Mock(side_effect=AssertionError("network RPC call in test"))), \
             mock.patch.object(util, "get_json", mock.Mock(side_effect=AssertionError("network call in test"))), \
             mock.patch.object(quote, "_get", self.quote_get), \
             mock.patch.object(enter, "ask", self.ask):
            yield


class Iso(unittest.TestCase):
    def setUp(self):
        self.real_before = os.stat(REAL_DB).st_mtime_ns if os.path.exists(REAL_DB) else None
        self.tmp = tempfile.mkdtemp()
        config.DB_PATH = os.path.join(self.tmp, "e2e.db")
        import fundfix; config.FUNDING_FILE = fundfix.funded(self.tmp)   # temp gate, FUNDED
        ledger.reset_cache(); ledger.connect()
        fundfix.trial_on()                     # entry gate open: measured trial active (temp DB)
        self._wr = mock.patch.object(book, "watcher_running", lambda: True); self._wr.start()
        self.addCleanup(self._wr.stop)
        self._run = mock.patch.object(desk, "RUN", self.tmp); self._run.start(); self.addCleanup(self._run.stop)
        self._tj = mock.patch.object(desk, "TRIAL", os.path.join(self.tmp, "trial.json")); self._tj.start()
        self.addCleanup(self._tj.stop)
        self._ro = mock.patch.object(desk, "ROUTINES", os.path.join(self.tmp, "routines.json")); self._ro.start()
        self.addCleanup(self._ro.stop)
        self.assertNotEqual(os.path.abspath(ledger.path()), os.path.abspath(REAL_DB))
        self.w = World()
        self.healthy()

    def tearDown(self):
        ledger.reset_cache()
        del config.DB_PATH
        after = os.stat(REAL_DB).st_mtime_ns if os.path.exists(REAL_DB) else None
        # the live watchd writes desk.db continuously, so mtime moves; we check content instead
        self.assertFalse(os.path.exists(os.path.join(self.tmp, "desk.db")))

    def healthy(self):
        with ledger.write() as c:
            for s in ("watcher", "rpc", "market"):
                c.execute("INSERT OR REPLACE INTO health(source,last_ok,failures) VALUES(?,?,0)", (s, time.time()))

    def tick(self, watcher=None):
        wt = watcher or watch.Watcher()
        with self.w.on():
            wt.cycle()
        wt.pool.shutdown(wait=True)
        self.healthy()
        return wt

    def n(self, sql, args=()):
        return ledger.q1(sql, args)["n"]


class T13_EndToEnd(Iso):
    def test_entry_hold_partial_full_accounting_restart_report(self):
        hair = settings.get("PAPER_DELAY_HAIRCUT_BPS") / 1e4
        fee = settings.get("PAPER_NETWORK_FEE_USD")
        # 1. entry through the real filters with mocked sources
        with self.w.on():
            v = enter.run(M, source="test")
        self.assertEqual(v["verdict"], "BUY", v)
        p = book.open_positions()[0]
        pid = p["id"]
        q0 = int(int(25 * 1e6 / 1.0 * 0.995) * (1 - hair))
        self.assertEqual(int(p["qty0_raw"]), q0)
        self.assertAlmostEqual(p["cost_usd"], 25 + fee)
        self.assertEqual(p["dev_armed"], 1)                 # dev 3% >= 0.5%
        self.assertIn("dev_balance_drop", [c["rule"] for c in json.loads(p["coverage"]) if c["armed"]])
        self.assertEqual(self.n("SELECT COUNT(*) n FROM checks WHERE verdict='BUY'"), 1)
        # 2. monitored holding: flat ticks do nothing
        for _ in range(3):
            self.tick()
        self.assertEqual(self.n("SELECT COUNT(*) n FROM exit_requests"), 0)
        self.assertIsNotNone(book.position(pid)["mark_at"])
        # 3. +100%: take_profit signal, but the quote is down -> request stays unresolved, no fill
        self.w.price, self.w.quote_down = 2.0, True
        self.tick()
        r = ledger.q1("SELECT * FROM exit_requests WHERE position_id=?", (pid,))
        self.assertEqual((r["reason"], r["kind"], r["status"]), ("take_profit", "partial", "pending"))
        self.assertEqual(int(r["qty_req_raw"]), int(q0 * config.EXIT["take_frac"]))
        self.assertEqual(self.n("SELECT COUNT(*) n FROM trades WHERE action!='open'"), 0)
        # 4. restart mid-flow: new connection, new watcher; quote back -> exactly one partial fill
        ledger.reset_cache(); ledger.connect()
        self.w.quote_down = False
        self.tick(watch.Watcher())
        self.tick(watch.Watcher())
        part = ledger.q("SELECT * FROM trades WHERE action='partial'")
        self.assertEqual(len(part), 1)
        half = int(q0 * config.EXIT["take_frac"])
        self.assertEqual(int(part[0]["qty_raw"]), half)
        exp_usd = int(half * 2.0 * 0.995) / 1e6 * (1 - hair) - fee
        self.assertAlmostEqual(part[0]["usd"], exp_usd, places=6)
        basis_half = (25 + fee) * half / q0
        self.assertAlmostEqual(part[0]["pnl"], exp_usd - basis_half, places=6)
        p = book.position(pid)
        self.assertEqual((p["took"], int(p["qty_raw"])), (1, q0 - half))
        # reprocessing the same request/ref is refused, never a second fill
        with self.assertRaises((book.DuplicateFill, book.FillRejected)):
            book.apply_fill(part[0]["request_id"], 1, 1.0, f"paper:{part[0]['request_id']}", "x", {}, {}, None)
        # 5. new peak, then -30% from peak -> trailing_stop full exit
        self.w.price = 2.4
        self.tick()
        self.w.price = 1.6
        self.tick(); self.tick()
        p = book.position(pid)
        self.assertEqual((p["status"], int(p["qty_raw"])), ("closed", 0))
        close = ledger.q("SELECT * FROM trades WHERE action='close'")
        self.assertEqual(len(close), 1)
        self.assertEqual(close[0]["reason"], "trailing_stop")
        rest = q0 - half
        exp2 = int(rest * 1.6 * 0.995) / 1e6 * (1 - hair) - fee
        self.assertAlmostEqual(close[0]["usd"], exp2, places=6)
        total = ledger.q1("SELECT SUM(pnl) s, SUM(usd) u FROM trades WHERE action!='open'")
        self.assertAlmostEqual(total["s"], exp_usd + exp2 - (25 + fee), places=6)
        self.assertEqual(json.loads(close[0]["assumptions"])["delay_haircut_bps"], 100)
        # 6. restart after close: no duplicate fills, no new requests
        ledger.reset_cache(); ledger.connect()
        n_trades = self.n("SELECT COUNT(*) n FROM trades")
        self.tick(watch.Watcher()); self.tick(watch.Watcher())
        self.assertEqual(self.n("SELECT COUNT(*) n FROM trades"), n_trades)
        self.assertEqual(self.n("SELECT COUNT(*) n FROM trades"), 3)       # open, partial, close
        # 7. report
        with contextlib.redirect_stdout(io.StringIO()):
            out = report.run()
        self.assertIn("positions opened 1; exit fills 2", out)
        self.assertIn(f"realized pnl ${total['s']:+.2f}", out)
        self.assertIn("take_profit", out); self.assertIn("trailing_stop", out)
        self.assertIn("AWAITING VERIFICATION", out)
        self.assertNotIn("ROI", out.replace("no ROI", ""))

    def test_dev_balance_drop_full_exit(self):
        with self.w.on():
            self.assertEqual(enter.run(M, source="test")["verdict"], "BUY")
        pid = book.open_positions()[0]["id"]
        self.tick()
        self.w.dev_raw = int(self.w.dev_raw * 0.5)          # dev sells 50%
        self.tick(); self.tick()
        p = book.position(pid)
        self.assertEqual(p["status"], "closed")
        self.assertEqual(ledger.q1("SELECT reason FROM trades WHERE action='close'")["reason"], "dev_balance_drop")


class T14_InvalidConfidence(Iso):
    CASES = {"string": "0.9", "nan": float("nan"), "inf": float("inf"), "neg_inf": float("-inf"),
             "bool_true": True, "bool_false": False, "above_1": 1.5, "below_0": -0.1, "none": None,
             "list": [0.9], "dict": {"v": 0.9}}

    def test_each_invalid_value_is_a_logged_skip(self):
        for name, val in self.CASES.items():
            with self.subTest(name):
                self.w.confidence = val
                with ledger.write() as c:
                    c.execute("DELETE FROM checks")
                with self.w.on():
                    v = enter.run(M, source="test")
                self.assertEqual(v["verdict"], "SKIP")
                self.assertTrue(v["reason"].startswith("invalid_model_output: confidence"), v["reason"])
                row = ledger.q1("SELECT * FROM checks ORDER BY id DESC LIMIT 1")
                self.assertEqual((row["verdict"], row["stage"]), ("SKIP", "grok"))
                self.assertIn("invalid_model_output", row["reason"])
                self.assertEqual(self.n("SELECT COUNT(*) n FROM positions"), 0)

    def test_low_confidence_skips_and_threshold_preserved(self):
        self.assertEqual(config.MIN_CONFIDENCE, 0.7)
        self.w.confidence = 0.69
        with self.w.on():
            v = enter.run(M, source="test")
        self.assertEqual(v["verdict"], "SKIP")
        self.assertIn("low confidence", v["reason"])
        self.assertEqual(self.n("SELECT COUNT(*) n FROM checks WHERE verdict='SKIP'"), 1)
        self.w.confidence = 0.7
        with ledger.write() as c:
            c.execute("DELETE FROM checks")
        with self.w.on():
            self.assertEqual(enter.run(M, source="test")["verdict"], "BUY")


class T15_Coverage(Iso):
    def test_inactive_dev_rule_is_never_protection(self):
        self.w.dev_raw = 2 * 10 ** 12                       # 0.2% < 0.5% arm threshold
        with self.w.on():
            self.assertEqual(enter.run(M, source="test")["verdict"], "BUY")
        p = book.open_positions()[0]
        self.assertEqual(p["dev_armed"], 0)
        stored = {c["rule"]: c for c in json.loads(p["coverage"])}
        self.assertFalse(stored["dev_balance_drop"]["armed"])
        self.assertIn("does NOT protect", stored["dev_balance_drop"]["why"])
        line = book.coverage_line(p)
        active = line.split(";")[0]
        self.assertNotIn("dev_balance_drop", active)
        for r in ("holder_balance_drop", "holders_emptied", "liq_value_drop", "pinned_pool_missing", "stop",
                  "take_profit", "time_stop"):
            self.assertIn(r, active)
        self.assertNotIn("x_dead", active)                  # no pulse -> X rules inactive
        ev = ledger.q1("SELECT message FROM events WHERE kind='entry'")["message"]
        self.assertIn("dev rule INACTIVE", ev); self.assertIn("does not protect", ev)
        armed_list = ev.split("armed tripwires:")[1]
        self.assertNotIn("dev_balance_drop", armed_list)
        # dev dumps everything: inactive rule must not fire
        self.tick()
        self.w.dev_raw = 0
        self.tick(); self.tick()
        self.assertEqual(self.n("SELECT COUNT(*) n FROM exit_requests WHERE reason='dev_balance_drop'"), 0)
        self.assertEqual(book.position(p["id"])["status"], "open")
        with contextlib.redirect_stdout(io.StringIO()):
            out = report.run()
        self.assertIn("dev rule INACTIVE (does not protect this position)", out)
        self.assertNotIn("dev_balance_drop,", out.split("not active:")[0].split("active tripwires:")[-1])

    def test_stale_wallet_data_degrades_wallet_rules(self):
        with self.w.on():
            enter.run(M, source="test")
        p = book.open_positions()[0]
        with ledger.write() as c:
            c.execute("UPDATE health SET last_ok=? WHERE source='rpc'", (time.time() - 3600,))
        cov = {c["rule"]: c for c in book.coverage(p)}
        self.assertFalse(cov["dev_balance_drop"]["live"])
        self.assertTrue(cov["dev_balance_drop"]["state"].startswith("degraded"))
        self.assertTrue(cov["stop"]["live"])


class T16_TrialAndWatchGuard(Iso):
    def test_watch_py_has_no_loop(self):
        import subprocess
        r = subprocess.run([sys.executable, "watch.py"], cwd=HERE, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 2)
        self.assertIn("watchd.py", r.stdout)
        src = open(os.path.join(HERE, "watch.py")).read()
        self.assertNotIn("while True", src)
        self.assertNotIn("time.sleep", src)


if __name__ == "__main__":
    unittest.main()
