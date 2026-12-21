# paid-research gate (funding.py). temp DB, temp funding file, temp job locks. requests.post is replaced
# by an AssertionError everywhere a closed gate is tested, so a leak would fail loudly, not reach xAI.
import contextlib, io, json, os, sys, time, unittest
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE)
import config, ledger, grok, jobs, funding, scan, pulse, enter, desk, book
from test_e2e import Iso
from test_activation import FakeResp
import fundfix

NO_NET = AssertionError("network used while AWAITING_FUNDING")


def quiet(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()) as o:
        rc = fn(*a, **k)
    return rc, o.getvalue()


class GateBase(Iso):
    def setUp(self):
        super().setUp()
        config.FUNDING_FILE = fundfix.funded(self.tmp, "AWAITING_FUNDING")
        p = mock.patch.object(jobs, "_lock_path", lambda job: os.path.join(self.tmp, f"job-{job}.lock"))
        p.start(); self.addCleanup(p.stop)
        st = contextlib.ExitStack(); self.addCleanup(st.close)
        st.enter_context(mock.patch.object(config, "XAI_DAILY_BUDGET_USD", 1000.0, create=True))
        st.enter_context(mock.patch.dict(os.environ, {"XAI_API_KEY": "test-key-not-real"}))
        self.post = st.enter_context(mock.patch.object(grok.requests, "post", side_effect=NO_NET))
        self.budget = st.enter_context(mock.patch.object(grok, "_budget_ok", wraps=grok._budget_ok))

    def calls(self):
        return ledger.q1("SELECT COUNT(*) n FROM grok_calls")["n"]

    def last_run(self, job):
        return ledger.q1("SELECT * FROM job_runs WHERE job=? ORDER BY id DESC LIMIT 1", (job,))


class T30_GateBlocksEveryCallKind(GateBase):
    def assert_blocked(self, fn):
        before, spent = self.calls(), grok.spent_today()
        with mock.patch.object(grok.config, "env", side_effect=AssertionError("key read")), \
             mock.patch.dict(os.environ, {}, clear=False):
            with self.assertRaises(grok.AwaitingFunding) as cm:
                fn()
        self.assertTrue(str(cm.exception).startswith("awaiting_funding"))
        self.assertIsInstance(cm.exception, grok.BudgetError)       # every caller already treats it as 'no call'
        self.post.assert_not_called()
        self.budget.assert_not_called()                              # no admission, no reservation
        self.assertEqual(self.calls(), before)                       # no grok_calls row
        self.assertEqual(grok.spent_today(), spent)

    def test_scan_entry_pulse_verify_and_retries(self):
        for job in ("scan", "entry", "pulse"):
            for _ in range(3):                                       # a retry is just another refused call
                self.assert_blocked(lambda: grok.ask(job, "s", {}))
        self.assert_blocked(lambda: grok.ask("verify", "s", {}, _verify=True))
        self.assert_blocked(grok.verify)

    def test_missing_unreadable_or_unknown_file_fails_closed(self):
        os.remove(config.FUNDING_FILE)
        self.assertIn("missing", funding.blocker())
        self.assert_blocked(lambda: grok.ask("scan", "s", {}))
        for content in ("{not json", '"FUNDED"', '{"state": "funded"}', '{"state": "YES"}', ""):
            with open(config.FUNDING_FILE, "w") as f:
                f.write(content)
            self.assertFalse(funding.funded(), content)
            self.assert_blocked(lambda: grok.ask("entry", "s", {}))

    def test_hold_issued_after_first_check_still_wins_under_write_lock(self):
        config.FUNDING_FILE = fundfix.funded(self.tmp, "FUNDED")
        real = funding.blocker
        seq = iter([None])                       # first (pre-lock) check passes, second (under lock) closed
        with mock.patch.object(funding, "blocker", lambda: next(seq, "awaiting_funding: hold")):
            with self.assertRaises(grok.AwaitingFunding):
                grok.ask("scan", "s", {})
        self.post.assert_not_called()
        self.assertEqual(self.calls(), 0)
        self.assertIs(funding.blocker, real)


class T31_JobEntriesRecordSkip(GateBase):
    def test_scan_skips_before_preflight(self):
        with mock.patch.object(scan, "preflight", side_effect=AssertionError("preflight ran")):
            rc, out = quiet(jobs.main, "scan", scan.run, trigger="routine", routine_id="rt-scan-test")
        self.assertEqual(rc, 0)
        r = self.last_run("scan")
        self.assertEqual((r["status"], r["trigger"], r["routine_id"]), ("skipped", "routine", "rt-scan-test"))
        self.assertTrue(r["error"].startswith("awaiting_funding"))
        self.assertEqual(self.calls(), 0); self.post.assert_not_called()

    def test_pulse_skips_and_does_not_touch_positions(self):
        with mock.patch.object(book, "open_positions", side_effect=AssertionError("pulse read positions")):
            rc, _ = quiet(jobs.main, "pulse", pulse.run, trigger="test")
        self.assertEqual(rc, 0)
        r = self.last_run("pulse")
        self.assertEqual((r["status"], r["trigger"]), ("skipped", "test"))
        self.assertTrue(r["error"].startswith("awaiting_funding"))
        self.assertEqual(self.calls(), 0)

    def test_manual_enter_skips_without_screening(self):
        with mock.patch.object(enter, "run", side_effect=AssertionError("screened")):
            rc, out = quiet(enter.cli_main, ["DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"])
        self.assertEqual(rc, 0)
        r = self.last_run("enter")
        self.assertEqual((r["status"], r["trigger"]), ("skipped", "manual"))
        self.assertTrue(r["error"].startswith("awaiting_funding"))
        self.assertEqual(self.calls(), 0)

    def test_verify_runs_free_checks_and_skips_xai(self):
        import rpc, facts, quote
        with mock.patch.object(rpc, "slot", lambda: 1), \
             mock.patch.object(facts, "token", lambda m: {"risk_score": 1}), \
             mock.patch.object(facts, "pools", lambda m: [1]), \
             mock.patch.object(quote, "buy", lambda m, usd: {"qty_raw": 5, "quote": {"price_impact_pct": 0}}):
            rc, out = quiet(desk.verify, "routine", "rt-verify")
        self.assertEqual(rc, 0)
        self.assertIn("SKIPPED: awaiting funding", out)
        r = self.last_run("verify")
        self.assertEqual(r["status"], "skipped")
        self.assertIn("awaiting_funding", r["error"]); self.assertIn("free sources OK", r["error"])
        self.assertEqual(self.calls(), 0); self.post.assert_not_called()

    def test_trigger_flags(self):
        a = jobs.cli(["--trigger", "routine", "--routine-id", "abc"])
        self.assertEqual((a.trigger, a.routine_id), ("routine", "abc"))
        self.assertEqual(jobs.cli([]).trigger, "manual")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            jobs.cli(["--trigger", "cron"])

    def test_overlapping_scan_is_singleton(self):
        held = jobs.lock("scan")
        try:
            rc, _ = quiet(jobs.main, "scan", lambda: self.fail("second scan ran"), trigger="routine")
        finally:
            held.close()
        self.assertEqual(rc, 0)
        self.assertIn("singleton lock held", self.last_run("scan")["error"])


class T32_FundedAndLedgerPreserved(GateBase):
    def test_funded_reaches_admission_and_sends_once(self):
        funding.set_state(funding.FUNDED, "test")
        self.post.side_effect = lambda *a, **k: FakeResp(ticks=10 ** 7)
        ans, cid = grok.ask("scan", "s", {})
        self.assertEqual(ans, {"ok": True})
        self.budget.assert_called_once()
        self.assertEqual(self.post.call_count, 1)
        self.assertEqual(ledger.q1("SELECT status FROM grok_calls WHERE id=?", (cid,))["status"], "ok")

    def test_funded_still_obeys_budget(self):
        funding.set_state(funding.FUNDED, "test")
        with mock.patch.object(config, "XAI_DAILY_BUDGET_USD", None, create=True):
            with self.assertRaises(grok.BudgetError) as cm:
                grok.ask("entry", "s", {})
        self.assertNotIsInstance(cm.exception, grok.AwaitingFunding)
        self.post.assert_not_called()

    def test_hold_and_ready_leave_unresolved_rows_alone(self):
        with ledger.write() as c:
            c.execute("INSERT INTO grok_calls(time,job,status,reserve_usd) VALUES(?,?,'http_error',0.13)",
                      (time.time(), "entry"))
        snap = lambda: [dict(r) for r in ledger.q("SELECT * FROM grok_calls")]
        before, spent = snap(), grok.spent_today()
        funding.set_state(funding.FUNDED, "test"); funding.set_state(funding.AWAITING, "test")
        self.assertEqual(snap(), before); self.assertEqual(grok.spent_today(), spent)
        d = json.load(open(config.FUNDING_FILE))
        self.assertEqual((d["state"], d["previous"]["state"]), ("AWAITING_FUNDING", "FUNDED"))

    def test_watcher_path_has_no_xai_dependency(self):
        for f in ("watch.py", "watchd.py", "watchsup.py", "book.py"):
            src = open(os.path.join(HERE, f)).read()
            self.assertNotIn("import grok", src, f); self.assertNotIn("from grok", src, f)
            self.assertNotIn("import pulse", src, f)


if __name__ == "__main__":
    unittest.main()
