# desk.py activate (the one activation command), the entry gate, readiness banner and job trigger flags.
# temp DB + temp funding file; grok.verify and scan.ask are mocks. no network, no xAI.
import contextlib, io, os, subprocess, sys, time, unittest
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE)
import config, ledger, book, desk, enter, funding, grok, jobs, scan, srchealth, readiness, facts
import fundfix
from test_e2e import Iso, M, iso


def quiet(fn, *a, **k):
    with contextlib.redirect_stdout(io.StringIO()) as o:
        rc = fn(*a, **k)
    return rc, o.getvalue()


class ActBase(Iso):
    def setUp(self):
        super().setUp()
        config.FUNDING_FILE = fundfix.funded(self.tmp, state="AWAITING_FUNDING")
        with ledger.write() as c:
            c.execute("DELETE FROM meta WHERE key IN ('trial_start','trial_end','trial_mode')")
        st = contextlib.ExitStack(); self.addCleanup(st.close)
        st.enter_context(mock.patch.object(config, "XAI_DAILY_BUDGET_USD", 30.0, create=True))
        st.enter_context(mock.patch.object(desk, "_health_rc", lambda now=None: 0))
        self.verify = st.enter_context(mock.patch.object(grok, "verify", mock.Mock(side_effect=self._verify)))
        self.ask = st.enter_context(mock.patch.object(scan, "ask", mock.Mock(side_effect=self._scan)))
        st.enter_context(mock.patch.object(srchealth, "probe", mock.Mock(side_effect=AssertionError("network probe"))))
        self.entered = st.enter_context(mock.patch.object(enter, "run", mock.Mock(side_effect=AssertionError("entered"))))

    def _verify(self):
        with ledger.write() as c:
            c.execute("INSERT INTO grok_calls(time,job,status,model,cost_ticks) VALUES(?,?,?,?,?)",
                      (time.time(), "verify", "ok", config.MODEL, 10 ** 7))
        return "ok"

    def _scan(self, *a, **k):
        with ledger.write() as c:
            cid = c.execute("INSERT INTO grok_calls(time,job,status,model,cost_ticks) VALUES(?,?,?,?,?)",
                            (time.time() + 0.001, "scan", "ok", config.MODEL, 2 * 10 ** 9)).lastrowid
        old = iso(400 * 1440)
        ev = [{"post_id": f"18500000000000000{i}", "created_at": iso(10), "author": n, "author_created_at": old,
               "contains_mint": True} for i, n in enumerate(("a1", "b2", "c3"), 21)]
        return {"leads": [{"mint": M, "ticker": "E2E", "accounts": 3, "evidence": ev}]}, cid

    def unpaid_ok(self, routines=("watchdog", "pulse")):
        for k in routines:
            jobs.record(k, "skipped", "routine fired", trigger="routine", routine_id=f"dev-watch-{k}")
        for p in readiness.FREE_SOURCES:
            srchealth.record(p, True, context="test")

    def act(self, **k):
        with mock.patch.object(scan.srchealth, "screening_problem", lambda *a: None):
            return quiet(desk.activate, **k)


class T40_EntryGate(ActBase):
    def test_awaiting_then_trial_not_active_then_open(self):
        self.assertEqual(book.entry_gate(), "entries_gated:awaiting_funding")
        with mock.patch.object(facts, "token", mock.Mock(side_effect=AssertionError("door reached"))):
            v = enter.check(M)
        self.assertEqual((v["verdict"], v["stage"], v["reason"]), ("SKIP", "limits", "entries_gated:awaiting_funding"))
        self.assertEqual(enter.classify(v["reason"])[0], "transient")
        funding.set_state(funding.FUNDED, "test")
        self.assertEqual(book.entry_gate(), "entries_gated:trial_not_active")
        fundfix.trial_on()
        self.assertIsNone(book.entry_gate())


class T41_Activate(ActBase):
    def test_awaiting_funding_blocks_exit2_no_calls(self):
        rc, out = self.act()
        self.assertEqual(rc, 2); self.assertIn("ACTIVATION BLOCKED", out)
        self.verify.assert_not_called(); self.ask.assert_not_called()
        self.assertFalse(funding.funded())

    def test_unpaid_prereqs_block_before_any_paid_call_exit3(self):
        for p in readiness.FREE_SOURCES:
            srchealth.record(p, True, context="test")          # routines never observed
        with mock.patch.object(srchealth, "probe", lambda *a, **k: (True, None)):
            rc, out = self.act(credits_ready_by="owner")
        self.assertEqual(rc, 3); self.assertIn("routines", out)
        self.verify.assert_not_called(); self.ask.assert_not_called()
        self.assertTrue(funding.funded())                       # state preserved, not rolled back
        self.assertIsNone(desk.trial_info())

    def test_verify_failure_exit4_no_retry_no_scan(self):
        self.unpaid_ok()
        self.verify.side_effect = RuntimeError("HTTP 403")
        rc, out = self.act(credits_ready_by="owner")
        self.assertEqual(rc, 4); self.assertEqual(self.verify.call_count, 1); self.ask.assert_not_called()
        self.assertIsNone(desk.trial_info())

    def test_scan_failure_exit5_trial_not_started(self):
        self.unpaid_ok()
        self.ask.side_effect = RuntimeError("timeout")
        rc, out = self.act(credits_ready_by="owner")
        self.assertEqual(rc, 5); self.assertIsNone(desk.trial_info())
        r = ledger.q1("SELECT * FROM job_runs WHERE job='scan' ORDER BY started_at DESC LIMIT 1")
        self.assertEqual((r["status"], r["routine_id"]), ("fail", "activate"))

    def test_success_research_only_then_idempotent_and_reuse(self):
        self.unpaid_ok()
        rc, out = self.act(credits_ready_by="owner")
        self.assertEqual(rc, 0, out)
        self.assertEqual((self.verify.call_count, self.ask.call_count), (1, 1))
        self.entered.assert_not_called(); self.assertEqual(book.open_positions(), [])   # activation scan enters nothing
        self.assertIn("none entered", out); self.assertIn("$0.2000", out)
        self.assertIsNotNone(desk.trial_info()); self.assertIsNone(book.entry_gate())
        rc2, out2 = self.act(credits_ready_by="owner")                                  # idempotent
        self.assertEqual(rc2, 0); self.assertIn("already active", out2)
        self.assertEqual((self.verify.call_count, self.ask.call_count), (1, 1))

    def test_rerun_after_failure_reuses_completed_paid_steps(self):
        self.unpaid_ok()
        self.ask.side_effect = RuntimeError("timeout")
        self.assertEqual(self.act(credits_ready_by="owner")[0], 5)
        self.ask.side_effect = self._scan
        rc, out = self.act()
        self.assertEqual(rc, 0, out); self.assertIn("reusing ok verify", out)
        self.assertEqual(self.verify.call_count, 1)                                     # verify not repeated

    def test_live_mode_refused(self):
        with mock.patch.object(config, "PAPER", False):
            self.assertEqual(self.act(credits_ready_by="owner")[0], 9)
        self.assertFalse(funding.funded())


class T42_ReadinessBanner(ActBase):
    def s(self):
        with mock.patch.object(readiness, "supervisors", lambda: {"watchsup": True, "dashsup": True}):
            return readiness.summary(ledger.connect(), time.time(), health_rc=0)

    def test_prepared_only_with_all_unpaid_evidence(self):
        s = self.s()
        self.assertEqual(s["banner"], "NOT PREPARED"); self.assertTrue(s["missing"])
        self.assertFalse(s["entries_permitted"]); self.assertIn("entries_gated:awaiting_funding", s["entry_blockers"])
        self.unpaid_ok(routines=("watchdog",))
        s = self.s()
        self.assertEqual(s["banner"], "NOT PREPARED"); self.assertIn("pulse", " ".join(s["missing"]))
        jobs.record("pulse", "ok", trigger="manual")              # a manual run is not routine evidence
        self.assertEqual(self.s()["banner"], "NOT PREPARED")
        self.unpaid_ok(routines=("pulse",))
        s = self.s()
        self.assertEqual(s["banner"], "PREPARED — AWAITING XAI"); self.assertEqual(s["missing"], [])
        self.assertFalse(s["paid_research_enabled"]); self.assertFalse(s["entries_permitted"])
        self.assertTrue(s["limitations"])

    def test_failed_free_source_is_missing(self):
        self.unpaid_ok()
        srchealth.record("rugcheck", False, error="HTTP 503", http_status=503)
        s = self.s()
        self.assertEqual(s["banner"], "NOT PREPARED"); self.assertIn("free_sources", " ".join(s["missing"]))


class T43_TriggerFlags(unittest.TestCase):
    def test_ensure_and_report_accept_trigger_flags(self):
        for script in ("ensure.py", "report.py"):
            h = subprocess.run([sys.executable, script, "--help"], cwd=HERE, capture_output=True, text=True, timeout=30)
            self.assertEqual(h.returncode, 0, h.stderr); self.assertIn("--trigger", h.stdout); self.assertIn("--routine-id", h.stdout)
            b = subprocess.run([sys.executable, script, "--trigger", "cron"], cwd=HERE, capture_output=True, text=True, timeout=30)
            self.assertEqual(b.returncode, 2)                   # rejected by argparse before any job runs
        with open(os.path.join(HERE, "ensure.sh")) as f:
            self.assertIn('ensure.py "$@"', f.read())


if __name__ == "__main__":
    unittest.main()
