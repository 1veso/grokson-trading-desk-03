# operations tests: job_runs, singletons, source health, Retry-After, billing leases across midnight,
# rugcheck 400 classification, manual scan_rule, stop markers, dashboard tolerance. no network, temp DB.
import datetime, os, sqlite3, sys, tempfile, time, unittest
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE); sys.path.insert(0, os.path.join(HERE, "dashboard"))
import config, settings, ledger, book, grok, enter, util, facts, rpc, jobs, srchealth, scan, desk, ensure
import readmodel

REAL_DB = os.path.join(HERE, "desk.db")
M = "So1QpsMintAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"[:44]


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self._db = getattr(config, "DB_PATH", None)
        config.DB_PATH = os.path.join(self.tmp, "ops.db")
        import fundfix; config.FUNDING_FILE = fundfix.funded(self.tmp)   # temp gate, FUNDED
        ledger.reset_cache(); ledger.connect()
        fundfix.trial_on()                     # entry gate open: measured trial active (temp DB)
        self.addCleanup(self._restore)
        for name, obj, attr, val in (("wr", book, "watcher_running", lambda: True),
                                     ("lp", jobs, "_lock_path", lambda job: os.path.join(self.tmp, f"job-{job}.lock"))):
            p = mock.patch.object(obj, attr, val); p.start(); self.addCleanup(p.stop)
        util._backoff.clear(); self.addCleanup(util._backoff.clear)
        self.assertNotEqual(os.path.abspath(ledger.path()), os.path.abspath(REAL_DB))

    def _restore(self):
        if self._db is None:
            config.__dict__.pop("DB_PATH", None)
        else:
            config.DB_PATH = self._db
        ledger.reset_cache()

    def cfg(self, **kw):
        for k, v in kw.items():
            p = mock.patch.object(config, k, v, create=True); p.start(); self.addCleanup(p.stop)

    def runs(self, job=None):
        return ledger.q("SELECT * FROM job_runs" + (" WHERE job=?" if job else "") + " ORDER BY id", (job,) if job else ())


class T1_Jobs(Base):
    def test_ok_fail_skip_recorded(self):
        self.assertEqual(jobs.main("j", lambda: "did 3"), 0)
        self.assertEqual(jobs.main("j", lambda: (_ for _ in ()).throw(jobs.Skip("nothing to do"))), 0)
        self.assertEqual(jobs.main("j", lambda: (_ for _ in ()).throw(jobs.Fail("boom"))), 1)
        r = self.runs("j")
        self.assertEqual([x["status"] for x in r], ["ok", "skipped", "fail"])
        self.assertEqual(r[0]["summary"], "did 3"); self.assertEqual(r[2]["error"], "boom")
        self.assertTrue(all(x["finished_at"] and x["pid"] == os.getpid() for x in r))

    def test_singleton_second_copy_skips(self):
        f = jobs.lock("scan")
        try:
            called = []
            self.assertEqual(jobs.main("scan", lambda: called.append(1)), 0)
            self.assertEqual(called, [])
            r = self.runs("scan")[-1]
            self.assertEqual(r["status"], "skipped"); self.assertIn("singleton", r["error"])
        finally:
            f.close()

    def test_stale_running_row_reaped_not_rerun(self):
        jobs.start("pulse")                       # a run that was killed mid-way
        jobs.main("pulse", lambda: "ok")
        r = self.runs("pulse")
        self.assertEqual(r[0]["status"], "fail"); self.assertIn("not re-run", r[0]["error"])
        self.assertEqual(r[1]["status"], "ok")

    def test_secret_redacted_in_error(self):
        jobs.main("j", lambda: (_ for _ in ()).throw(jobs.Fail("bad key xai-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")))
        self.assertNotIn("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", self.runs("j")[-1]["error"])


class T2_ScanPreflight(Base):
    def test_failing_screening_skips_before_any_paid_call(self):
        with mock.patch.object(book, "guard", lambda m: None), \
             mock.patch.object(facts, "token", mock.Mock(side_effect=util.SourceError("rugcheck: HTTP 502"))), \
             mock.patch.object(facts, "pools", lambda m: []), \
             mock.patch.object(rpc, "call", lambda *a, **k: 1), \
             mock.patch.object(scan, "ask", mock.Mock(side_effect=AssertionError("paid call"))) as ask:
            self.assertEqual(jobs.main("scan", scan.run), 0)
        ask.assert_not_called()
        r = self.runs("scan")[-1]
        self.assertEqual(r["status"], "skipped"); self.assertIn("mandatory screening", r["error"])
        self.assertTrue(ledger.q("SELECT 1 FROM events WHERE kind='scan_suspended'"))
        self.assertEqual(srchealth.state("rugcheck")["state"], srchealth.FAILED)

    def test_risk_halt_skips_scan(self):
        with mock.patch.object(book, "guard", lambda m: "halted_daily_loss"), \
             mock.patch.object(scan, "ask", mock.Mock(side_effect=AssertionError("paid call"))) as ask:
            jobs.main("scan", scan.run)
        ask.assert_not_called()
        self.assertIn("halted_daily_loss", self.runs("scan")[-1]["error"])


class _Resp:
    def __init__(self, code, headers=None, text="", js=None):
        self.status_code, self.headers, self.text, self._js = code, headers or {}, text, js
    def json(self):
        return self._js


class T3_RetryAfter(Base):
    def test_get_json_429_backs_off_and_honors_retry_after(self):
        g = mock.Mock(return_value=_Resp(429, {"Retry-After": "120"}))
        with mock.patch.object(util.requests, "get", g):
            with self.assertRaises(util.RateLimited) as e:
                util.get_json("https://api.rugcheck.xyz/v1/x", "RUGCHECK_TIMEOUT_SEC")
            self.assertAlmostEqual(e.exception.retry_until - time.time(), 120, delta=3)
            with self.assertRaises(util.RateLimited):
                util.get_json("https://api.rugcheck.xyz/v1/y", "RUGCHECK_TIMEOUT_SEC")
        self.assertEqual(g.call_count, 1)        # second call never left the process

    def test_retry_after_http_date_and_default(self):
        d = (datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(seconds=300)).strftime("%a, %d %b %Y %H:%M:%S GMT")
        self.assertAlmostEqual(util.retry_after_sec({"Retry-After": d}), 300, delta=3)
        self.assertEqual(util.retry_after_sec({}), float(settings.get("RATE_LIMIT_DEFAULT_SEC")))

    def test_rpc_429(self):
        p = mock.Mock(return_value=_Resp(429, {"Retry-After": "30"}))
        with mock.patch.object(rpc.requests, "post", p):
            with self.assertRaises(util.RateLimited):
                rpc.call("getSlot", [])
            with self.assertRaises(util.RateLimited):
                rpc.call("getSlot", [])
        self.assertEqual(p.call_count, 1)

    def test_retry_until_persisted_and_probe_respects_it(self):
        srchealth.record_exc("rugcheck", util.RateLimited("429", time.time() + 600), context="t")
        with mock.patch.object(facts, "token", mock.Mock(side_effect=AssertionError("called"))) as t:
            ok, err = srchealth.probe("rugcheck")
        self.assertFalse(ok); self.assertIn("rate limited", err); t.assert_not_called()


class T4_Rugcheck400(Base):
    def test_unable_to_generate_report_is_token_specific(self):
        e = util.HTTPStatusError("HTTP 400", 400, '{"error":"unable to generate report"}')
        with mock.patch.object(facts, "get_json", mock.Mock(side_effect=e)):
            with self.assertRaises(facts.ReportUnavailable) as cm:
                facts.token(M)
        self.assertEqual(cm.exception.body, '{"error":"unable to generate report"}')      # redacted body kept
        self.assertIn('HTTP 400, body: {"error":"unable to generate report"}', str(cm.exception))
        self.assertNotIn("size", (facts.ReportUnavailable.__doc__ or "").replace("token size was a guess", ""))

    def test_other_400_stays_provider_error(self):
        e = util.HTTPStatusError("HTTP 400", 400, '{"error":"bad request"}')
        with mock.patch.object(facts, "get_json", mock.Mock(side_effect=e)):
            with self.assertRaises(util.HTTPStatusError) as cm:
                facts.token(M)
        self.assertNotIsInstance(cm.exception, facts.ReportUnavailable)

    def test_enter_no_report_fails_closed_and_records_token_scope(self):
        srchealth.record("rugcheck", True, context="probe")
        with mock.patch.object(book, "guard", lambda m: None), \
             mock.patch.object(facts, "token", mock.Mock(side_effect=facts.ReportUnavailable("rugcheck: unable"))), \
             mock.patch.object(enter, "ask", mock.Mock(side_effect=AssertionError("paid"))):
            v = enter.check(M)
        self.assertEqual(v["verdict"], "SKIP"); self.assertTrue(v["reason"].startswith("no_report"))
        r = ledger.q1("SELECT * FROM source_checks WHERE ok=0")
        self.assertEqual((r["scope"], r["mint"]), ("token", M))
        st = srchealth.state("rugcheck")
        self.assertEqual(st["state"], srchealth.HEALTHY)          # provider is up, token refused
        self.assertEqual(st["token_refusals_24h"], 1)

    def test_enter_source_down_marks_provider_failed(self):
        with mock.patch.object(book, "guard", lambda m: None), \
             mock.patch.object(facts, "token", mock.Mock(side_effect=util.SourceError("rugcheck: timeout"))):
            v = enter.check(M)
        self.assertTrue(v["reason"].startswith("source_down: rugcheck"))
        self.assertEqual(srchealth.state("rugcheck")["state"], srchealth.FAILED)


class T5_SourceStates(Base):
    def test_not_checked_healthy_stale_failed(self):
        self.assertEqual(srchealth.state("dexscreener")["state"], srchealth.NOT_CHECKED)
        now = time.time()
        srchealth.record("dexscreener", True, now=now - 10)
        self.assertEqual(srchealth.state("dexscreener", now=now)["state"], srchealth.HEALTHY)
        self.assertEqual(srchealth.state("dexscreener", now=now + 4000)["state"], srchealth.STALE)
        srchealth.record("dexscreener", False, error="HTTP 503", http_status=503, now=now)
        s = srchealth.state("dexscreener", now=now + 1)
        self.assertEqual((s["state"], s["http_status"]), (srchealth.FAILED, 503))

    def test_xai_403_surfaces_as_failed(self):
        with ledger.write() as c:
            c.execute("INSERT INTO grok_calls(time,job,status,http_status,error,finished_at) VALUES(?,?,?,?,?,?)",
                      (time.time(), "verify", "http_error", 403, "permission-denied: credits", time.time()))
        s = srchealth.state("xai")
        self.assertEqual((s["state"], s["http_status"]), (srchealth.FAILED, 403))


class T6_Billing(Base):
    def _row(self, t, status="started", lease=None, cost=None, reserve=0.5):
        with ledger.write() as c:
            c.execute("INSERT INTO grok_calls(time,job,status,cost_ticks,reserve_usd,lease_until) VALUES(?,?,?,?,?,?)",
                      (t, "scan", status, cost, reserve, lease))

    def test_in_flight_is_global_across_midnight(self):
        self.cfg(XAI_DAILY_BUDGET_USD=100.0, XAI_MAX_IN_FLIGHT=3)
        now = time.time()
        a, _ = util.day_bounds(util.risk_day(now))
        self._row(a - 60, lease=now + 200)       # started yesterday, still executing
        self._row(a - 30, lease=now + 200)
        self._row(max(a + 1, now - 5), lease=now + 200)
        s = grok.spent_today(now=now)
        self.assertEqual(s["in_flight"], 3)
        self.assertEqual(s["executing_today"], 1)                       # reserve counts on its own day
        with ledger.write() as c:
            with self.assertRaises(grok.BudgetError) as e:
                grok._budget_ok("scan", c)
        self.assertIn("in flight", str(e.exception))

    def test_expired_lease_becomes_unresolved_counted_at_reserve(self):
        now = time.time()
        self._row(now - 400, lease=now - 100, reserve=0.25)
        with ledger.write() as c:
            self.assertEqual(grok.expire_leases(c, now), 1)
        r = ledger.q1("SELECT status, error FROM grok_calls")
        self.assertEqual(r["status"], "unresolved"); self.assertIn("not resubmitted", r["error"])
        s = grok.spent_today(now=now)
        self.assertEqual((s["in_flight"], s["unresolved_calls"]), (0, 1))
        self.assertAlmostEqual(s["unresolved_usd"], 0.25); self.assertAlmostEqual(s["committed_usd"], 0.25)

    def test_restart_does_not_reset_or_replay(self):
        now = time.time()
        self._row(now - 10, lease=now + 290)              # in flight when the process died
        ledger.reset_cache(); ledger.connect()            # "restart"
        s = grok.spent_today(now=now)
        self.assertEqual(s["in_flight"], 1); self.assertAlmostEqual(s["reserved_usd"], 0.5)
        self.assertEqual(ledger.q1("SELECT COUNT(*) n FROM grok_calls")["n"], 1)

    def test_known_billed_separate(self):
        now = time.time()
        self._row(now - 5, status="ok", cost=int(0.12 * 1e10))
        s = grok.spent_today(now=now)
        self.assertAlmostEqual(s["known_usd"], 0.12); self.assertEqual(s["reserved_usd"], 0)


class T7_ManualRule(Base):
    def _ev(self, n, aged):
        old = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=400)).isoformat()
        return [{"author": f"a{i}", "contains_mint": True, "author_created_at": old if i < aged else None}
                for i in range(n)]

    def test_rule_values(self):
        self.assertEqual((settings.get("SCAN_MIN_DISTINCT_ACCOUNTS"), settings.get("SCAN_MIN_AGED_ACCOUNTS"),
                          settings.get("SCAN_AGED_ACCOUNT_DAYS")), (3, 2, 183))
        self.assertIn("need 3", grok.scan_rule(self._ev(2, 2)))
        self.assertIn("need 2", grok.scan_rule(self._ev(3, 1)))
        self.assertIsNone(grok.scan_rule(self._ev(3, 2)))

    def _run_with(self, ev, source):
        ans = {"verdict": "BUY", "confidence": 0.95, "why": "x", "x_read": "active", "evidence": ev}
        with mock.patch.object(enter, "_fetch", lambda p, fn, m, ctx: ({"creator": "C", "risk_score": 1, "warn": [],
                                                                       "symbol": "S", "exists": True, "slot": 1}, None)), \
             mock.patch.object(book, "guard", lambda m: None), \
             mock.patch.object(facts, "mint_check", lambda m, mi: "skip"), \
             mock.patch.object(facts, "door", lambda *a: (None, {"pool": {"pair": "P", "dex": "d", "price": 1, "liq_usd": 1,
                                                                         "buys_1h": 1, "sells_1h": 1, "symbol": "S"},
                                                                "top10_pct": 1, "dev_pct": 0, "insiders": 0,
                                                                "lp_locked_pct": 100, "age_min": 5})), \
             mock.patch.object(enter, "ask", lambda *a, **k: ({}, None)), \
             mock.patch.object(enter, "validate_entry", lambda raw, m: ans):
            try:
                return enter.check(M, source=source)
            except Exception as e:        # past the rule the real quote path runs; we only care it got there
                return {"verdict": "PAST_RULE", "reason": repr(e)}

    def test_manual_submission_must_clear_rule(self):
        v = self._run_with(self._ev(2, 2), "manual")
        self.assertEqual(v["verdict"], "SKIP"); self.assertIn("scan_rule", v["reason"])
        v = self._run_with(self._ev(3, 1), "manual")
        self.assertIn("scan_rule", v["reason"])

    def test_manual_passing_rule_proceeds(self):
        v = self._run_with(self._ev(3, 2), "manual")
        self.assertNotIn("scan_rule", str(v.get("reason")))


class T8_Markers(Base):
    def test_ensure_respects_watch_stopped(self):
        with mock.patch.object(ensure, "RUN", self.tmp), mock.patch.object(ensure, "_sh") as sh:
            open(os.path.join(self.tmp, "watch.stopped"), "w").close()
            self.assertIn("intentionally stopped", ensure.watcher())
        sh.assert_not_called()

    def test_ensure_respects_dashboard_stopped(self):
        with mock.patch.object(ensure, "DASH", self.tmp), mock.patch.object(ensure, "_sh") as sh:
            open(os.path.join(self.tmp, "stopped"), "w").close()
            self.assertIn("intentionally stopped", ensure.dashboard())
        sh.assert_not_called()

    def test_ensure_does_not_restart_alive_watcher_with_failing_sources(self):
        hb = {"alive_at": time.time(), "ok_at": time.time() - 999}
        with mock.patch.object(ensure, "RUN", self.tmp), mock.patch.object(desk, "_health_rc", lambda: 2), \
             mock.patch.object(desk, "_read_json", lambda p: hb), mock.patch.object(desk, "_alive", lambda: 12345), \
             mock.patch.object(ensure.os, "kill") as k, mock.patch.object(ensure, "_sh") as sh:
            self.assertIn("not restarting", ensure.watcher())
        k.assert_not_called(); sh.assert_not_called()


class T9_Dashboard(Base):
    def test_readmodel_sources_schedules_freshness(self):
        jobs.record("watchdog", "ok", summary="fine", trigger="manual")    # manual: does not prove the routine
        now = time.time()
        c = readmodel.ro_connect() if hasattr(readmodel, "ro_connect") else ledger.connect()
        src = readmodel.sources(c, now)
        self.assertEqual({s["name"] for s in src}, set(srchealth.PROVIDERS))
        self.assertTrue(all(s["status_label"] in (srchealth.NOT_CHECKED,) for s in src))
        sc = readmodel.schedules(now, c)
        wd = next(r for r in sc["routines"] if r["key"] == "watchdog")
        self.assertEqual(wd["verification"], "unverified")
        self.assertEqual(wd["last_by_trigger"]["manual"]["status"], "ok")
        jobs.record("watchdog", "ok", summary="fine", trigger="routine", routine_id="dev-watch-watchdog")
        wd = next(r for r in readmodel.schedules(time.time(), c)["routines"] if r["key"] == "watchdog")
        self.assertEqual(wd["verification"], "observed")
        rp = next(r for r in sc["routines"] if r["key"] == "report")
        self.assertEqual(rp["verification"], "unverified")
        self.assertTrue(readmodel._has_table(c, "job_runs"))

    def test_schedules_without_job_runs_table(self):
        db = os.path.join(self.tmp, "old.db")
        c = sqlite3.connect(db); c.row_factory = sqlite3.Row
        c.execute("CREATE TABLE grok_calls(id INTEGER PRIMARY KEY, time REAL, job TEXT, status TEXT, http_status INT, "
                  "error TEXT, finished_at REAL)")
        sc = readmodel.schedules(time.time(), c)
        self.assertTrue(all(r["verification"] in ("unverified", "not scheduled") for r in sc["routines"]))
        self.assertEqual(srchealth.state("rugcheck", c)["state"], srchealth.NOT_CHECKED)


if __name__ == "__main__":
    unittest.main()
