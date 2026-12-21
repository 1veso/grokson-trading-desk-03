# commissioning relabel, measured-trial activation gate, budget admission/reconciliation, gap + entry block.
# temp DB and temp run dir only. no network: requests.post is replaced in every budget test.
import contextlib, io, json, os, sys, threading, time, unittest
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE)
import config, settings, ledger, book, grok, desk
from test_e2e import Iso


class FakeResp:
    def __init__(self, ticks=None, status=200, text='{"ok": true}'):
        self.status_code, self.text = status, text
        self.headers = {"x-request-id": "req-test"}
        self._ticks = ticks

    def json(self):
        u = {"cost_in_usd_ticks": self._ticks} if self._ticks is not None else {}
        return {"id": "resp-test", "output_text": '{"ok": true}', "usage": u}


def quiet(fn, *a):
    with contextlib.redirect_stdout(io.StringIO()) as o:
        rc = fn(*a)
    return rc, o.getvalue()


def no_trial():
    with ledger.write() as c:
        c.execute("DELETE FROM meta WHERE key IN ('trial_start','trial_end','trial_mode')")


class T17_Commissioning(Iso):
    def setUp(self):
        super().setUp(); no_trial()

    def seed_old_trial(self):
        with ledger.write() as c:
            ledger.set_meta(c, "trial_start", 1793638192.59)
            ledger.set_meta(c, "trial_end", 1793638192.59 + 7 * 86400)
            ledger.set_meta(c, "trial_mode", "monitoring-only until an xAI budget exists: ...")
            ledger.event(c, "trial", "7-day PAPER trial started 2026-11-02 17:49:52 CET")

    def test_relabel_is_idempotent_and_keeps_history(self):
        self.seed_old_trial()
        with mock.patch.object(desk, "_health_rc", lambda now=None: 0):
            self.assertTrue(desk.relabel_commissioning())
            self.assertFalse(desk.relabel_commissioning())
            self.assertIsNone(desk.trial_info())
            self.assertEqual(float(ledger.meta("commissioning_start")), 1793638192.59)
            line = desk.trial_line()
        self.assertIn("NOT the measured trial", line)
        self.assertIn("NOT ACTIVE", line)
        self.assertEqual(ledger.q1("SELECT COUNT(*) n FROM events WHERE kind='trial'")["n"], 1)   # original kept
        j = json.load(open(desk.TRIAL))
        self.assertIsNone(j["measured_trial"])
        self.assertEqual(j["commissioning"]["start"], 1793638192.59)
        rc, out = quiet(desk.trial_start)
        self.assertEqual(rc, 1)                                # old command can't start a trial any more


class T18_Activation(Iso):
    def setUp(self):
        super().setUp(); no_trial()

    def all_good(self):
        import jobs, srchealth
        with contextlib.redirect_stdout(io.StringIO()):
            for job, rid in (("watchdog", "dev-watch-watchdog"), ("pulse", "dev-watch-pulse")):
                jobs.record(job, "skipped", "routine fired", trigger="routine", routine_id=rid)
        for p in ("rpc", "rugcheck", "dexscreener", "jupiter"):
            srchealth.record(p, True, context="test")
        with ledger.write() as c:
            v = c.execute("INSERT INTO grok_calls(time,job,status,model,cost_ticks) VALUES(?,?,?,?,?)",
                          (time.time(), "verify", "ok", config.MODEL, 10 ** 7)).lastrowid
            s = c.execute("INSERT INTO grok_calls(time,job,status,model,cost_ticks) VALUES(?,?,?,?,?)",
                          (time.time(), "scan", "ok", config.MODEL, 3 * 10 ** 9)).lastrowid
            c.execute("INSERT INTO social_reads(time,job,grok_call_id,result,valid,evidence,note) VALUES(?,?,?,?,?,?,?)",
                      (time.time(), "scan", s, "[]", 1, "[]", "0 leads"))     # zero candidates is a valid scan
        quiet(desk.routines_mark, "on")

    def ctx(self, budget=30.0, rc=0):
        st = contextlib.ExitStack()
        st.enter_context(mock.patch.object(config, "XAI_DAILY_BUDGET_USD", budget, create=True))
        st.enter_context(mock.patch.object(desk, "_health_rc", lambda now=None: rc))
        return st

    def test_refuses_with_nothing(self):
        with self.ctx(budget=None, rc=1):
            rc, out = quiet(desk.trial_activate)
        self.assertEqual(rc, 1)
        self.assertIn("REFUSED", out)
        for k in ("xai_verify", "budget", "routines", "watcher", "first_scan", "free_sources"):
            self.assertIn(f"[NO] {k}", out)
        self.assertIsNone(desk.trial_info())

    def test_each_single_missing_condition_refuses(self):
        cases = ["xai_verify", "budget", "routines", "watcher", "first_scan"]
        for k in cases:
            with self.subTest(k):
                ledger.reset_cache(); os.remove(config.DB_PATH); ledger.connect()
                self.all_good()
                if k == "xai_verify":
                    with ledger.write() as c:
                        c.execute("UPDATE grok_calls SET model='grok-other' WHERE job='verify'")
                elif k == "routines":          # declared, but no routine-triggered run observed
                    with ledger.write() as c:
                        c.execute("DELETE FROM job_runs WHERE trigger='routine'")
                elif k == "first_scan":
                    with ledger.write() as c:
                        c.execute("UPDATE grok_calls SET status='http_error' WHERE job='scan'")
                with self.ctx(budget=None if k == "budget" else 30.0, rc=2 if k == "watcher" else 0):
                    rc, out = quiet(desk.trial_activate)
                self.assertEqual(rc, 1, out)
                self.assertIn(f"[NO] {k}", out)
                self.assertIsNone(desk.trial_info())

    def test_budget_must_be_in_config_not_a_default(self):
        self.all_good()
        st = contextlib.ExitStack()
        if hasattr(config, "XAI_DAILY_BUDGET_USD"):
            st.enter_context(mock.patch.object(config, "XAI_DAILY_BUDGET_USD"))
            delattr(config, "XAI_DAILY_BUDGET_USD")          # restored by the patcher on exit
        with st, mock.patch.dict(settings.DEFAULTS, {"XAI_DAILY_BUDGET_USD": 30.0}), \
             mock.patch.object(desk, "_health_rc", lambda now=None: 0):
            rc, out = quiet(desk.trial_activate)
        self.assertEqual(rc, 1); self.assertIn("[NO] budget", out)

    def test_success_then_idempotent(self):
        self.all_good()
        t0 = time.time()
        with self.ctx():
            rc, out = quiet(desk.trial_activate)
            self.assertEqual(rc, 0, out)
            tr = desk.trial_info()
            self.assertAlmostEqual(tr["end"] - tr["start"], 7 * 86400)
            self.assertGreaterEqual(tr["start"], t0)
            rc2, out2 = quiet(desk.trial_activate)
            self.assertEqual(rc2, 0); self.assertIn("already active", out2)
            self.assertEqual(desk.trial_info()["start"], tr["start"])
            self.assertIn("measured 7-day PAPER trial: day 1 of 7", desk.trial_line())
        j = json.load(open(desk.TRIAL))
        self.assertEqual(j["measured_trial"]["start"], tr["start"])
        self.assertEqual(ledger.q1("SELECT COUNT(*) n FROM events WHERE kind='trial'")["n"], 1)


class T19_BudgetReserve(Iso):
    def post(self, ticks=None, status=200, gate=None):
        def f(*a, **k):
            if gate:
                gate.wait(5)
            return FakeResp(ticks, status)
        return mock.patch.object(grok.requests, "post", side_effect=f)

    def env(self, cap):
        st = contextlib.ExitStack()
        st.enter_context(mock.patch.object(config, "XAI_DAILY_BUDGET_USD", cap, create=True))
        st.enter_context(mock.patch.dict(os.environ, {"XAI_API_KEY": "test-key-not-real"}))
        return st

    def test_reserve_then_reconcile_to_actual(self):
        with self.env(10.0), self.post(ticks=2 * 10 ** 9):          # actual $0.20
            grok.ask("scan", "s", {})
        r = ledger.q1("SELECT * FROM grok_calls")
        self.assertEqual(r["reserve_usd"], grok.reserve_for("scan"))
        s = grok.spent_today()
        self.assertAlmostEqual(s["known_usd"], 0.20); self.assertEqual(s["reserved_usd"], 0)
        self.assertAlmostEqual(s["committed_usd"], 0.20)

    def test_unknown_cost_stays_at_reserve(self):
        with self.env(10.0), self.post(ticks=None):
            grok.ask("pulse", "s", {})
        with self.env(10.0), self.post(status=500):
            with self.assertRaises(RuntimeError):
                grok.ask("entry", "s", {})
        s = grok.spent_today()
        self.assertAlmostEqual(s["reserved_usd"], grok.reserve_for("pulse") + grok.reserve_for("entry"))
        self.assertEqual(s["known_usd"], 0)

    def test_no_call_when_spent_plus_reserved_plus_next_exceeds_cap(self):
        res = grok.reserve_for("scan")
        with ledger.write() as c:   # $0.90 actual spent + one in-flight call holding its reserve
            c.execute("INSERT INTO grok_calls(time,job,status,cost_ticks,reserve_usd) VALUES(?,?,?,?,?)",
                      (time.time(), "scan", "ok", 9 * 10 ** 9, res))
            c.execute("INSERT INTO grok_calls(time,job,status,reserve_usd) VALUES(?,?,?,?)",
                      (time.time(), "scan", "started", res))
        cap = 0.90 + res + res - 0.01
        with self.env(cap), self.post(ticks=1):
            with self.assertRaises(grok.BudgetError) as e:
                grok.ask("scan", "s", {})
        self.assertIn("reserved", str(e.exception))
        self.assertEqual(ledger.q1("SELECT COUNT(*) n FROM grok_calls")["n"], 2)   # refused call never inserted
        with self.env(cap + 0.02), self.post(ticks=1):
            grok.ask("scan", "s", {})                                             # exactly fits -> allowed

    def test_concurrent_calls_cannot_overcommit(self):
        res = grok.reserve_for("pulse")
        cap = res * 2 + 0.001           # room for exactly two reserves
        gate, results = threading.Event(), []

        def one():
            ledger.reset_cache()
            try:
                grok.ask("pulse", "s", {}); results.append("ok")
            except grok.BudgetError:
                results.append("refused")
            finally:
                ledger.reset_cache()
        with self.env(cap), self.post(ticks=None, gate=gate), \
             mock.patch.dict(settings.DEFAULTS, {"XAI_MAX_IN_FLIGHT": 10}):
            ts = [threading.Thread(target=one) for _ in range(5)]
            for t in ts: t.start()
            time.sleep(0.5)
            self.assertEqual(ledger.q1("SELECT COUNT(*) n FROM grok_calls WHERE status='started'")["n"], 2)
            gate.set()
            for t in ts: t.join()
        self.assertEqual(sorted(results), ["ok", "ok", "refused", "refused", "refused"])
        self.assertLessEqual(grok.spent_today()["committed_usd"], cap)

    def test_max_in_flight(self):
        with ledger.write() as c:
            for _ in range(settings.get("XAI_MAX_IN_FLIGHT")):
                c.execute("INSERT INTO grok_calls(time,job,status,reserve_usd) VALUES(?,?,?,?)",
                          (time.time(), "pulse", "started", 0.01))
        with self.env(100.0), self.post(ticks=1):
            with self.assertRaises(grok.BudgetError) as e:
                grok.ask("pulse", "s", {})
        self.assertIn("in flight", str(e.exception))


class T20_GapAndEntryBlock(Iso):
    def test_entries_blocked_when_watcher_down(self):
        self._wr.stop()
        with mock.patch.object(book, "watcher_running", lambda: False):
            self.assertEqual(book.monitoring_problem(), "monitoring_unhealthy:watcher_down")
            self.assertEqual(book.guard("So1E2EMintAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"),
                             "monitoring_unhealthy:watcher_down")
        self._wr.start()
        self.assertIsNone(book.monitoring_problem())

    def test_watchd_records_gap_after_crash(self):
        import watchd
        with mock.patch.object(watchd, "LOG", os.path.join(self.tmp, "w.log")):
            watchd.record_gap(4242, {"pid": 4242, "alive_at": time.time() - 37})
        e = ledger.q1("SELECT * FROM events WHERE kind='monitoring_gap'")
        self.assertEqual(e["severity"], "warn")
        d = json.loads(e["data"])
        self.assertAlmostEqual(d["gap_sec"], 37, delta=2)
        self.assertIn("entries were blocked", e["message"])


if __name__ == "__main__":
    unittest.main()
