# one fixture through the WHOLE autonomous path, in an isolated temp DB with every source mocked:
# scheduled scan job (jobs.main, routine trigger) -> scan rule -> shared entry path (enter.eligible/enter.run)
# -> limits + entry gate -> free screening door -> wallet snapshot -> mocked xAI entry research -> paper entry
# (no human confirmation) -> watcher ticks -> partial (take_profit) -> final exit (trailing_stop) -> accounting -> report.
# set E2E_DEMO_OUT=path to also write the human-readable transcript (proposals/e2e_demo.txt was made this way).
import contextlib, io, json, os, sys, time, unittest
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE)
import config, settings, ledger, book, watch, report, jobs, scan, srchealth, enter
from test_e2e import Iso, M, iso


class T21_ScanToReportDemo(Iso):
    def test_scan_to_report_autonomous(self):
        T = []
        say = T.append
        old = iso(400 * 1440)
        lead = {"leads": [{"mint": M, "ticker": "E2E", "accounts": 3, "evidence": [
            {"post_id": "1850000000000000011", "created_at": iso(30), "author": "alice", "author_created_at": old, "contains_mint": True},
            {"post_id": "1850000000000000012", "created_at": iso(20), "author": "bob", "author_created_at": old, "contains_mint": True},
            {"post_id": "1850000000000000013", "created_at": iso(10), "author": "carol", "contains_mint": True}]}]}
        scan_ask = mock.Mock(return_value=(lead, None))

        def probe(p, context="probe"):           # free provider probes answer (recorded like the real probe)
            srchealth.record(p, True, context=context)
            return True, None

        say(f"isolated ledger: {os.path.basename(ledger.path())} in a temp dir (real desk.db untouched); PAPER={config.PAPER}")
        say(f"funding gate: FUNDED (temp file); measured trial active: {bool(desk_trial())}; entry_gate -> {book.entry_gate()}")
        out = io.StringIO()
        with self.w.on(), mock.patch.object(scan, "ask", scan_ask), mock.patch.object(srchealth, "probe", probe), \
                contextlib.redirect_stdout(out):
            rc = jobs.main("scan", scan.run, trigger="routine", routine_id="dev-watch-scan")
        self.assertEqual(rc, 0, out.getvalue())
        jr = ledger.q1("SELECT * FROM job_runs WHERE job='scan' ORDER BY started_at DESC LIMIT 1")
        self.assertEqual((jr["status"], jr["trigger"], jr["routine_id"]), ("ok", "routine", "dev-watch-scan"))
        self.assertEqual(scan_ask.call_count, 1); self.assertEqual(self.w.grok_calls, 1)   # scan + entry research
        say("1. scheduled scan job (trigger=routine, routine_id=dev-watch-scan): " + jr["summary"])
        say("   scan output: " + " | ".join(l for l in out.getvalue().splitlines() if l.strip()))
        ck = ledger.q1("SELECT * FROM checks ORDER BY id DESC LIMIT 1")
        self.assertEqual((ck["verdict"], ck["source"]), ("BUY", "scan"))
        p = book.open_positions()[0]; pid = p["id"]
        say(f"2. shared entry path: door passed, wallet snapshot taken, research BUY conf {ck['confidence']}; "
            f"paper entry #{pid} opened with no human confirmation: qty {int(p['qty0_raw'])} raw, cost ${p['cost_usd']:.2f}, "
            f"dev rule armed={p['dev_armed']}")
        armed = [c["rule"] for c in json.loads(p["coverage"]) if c["armed"]]
        say("   armed exit rules: " + ", ".join(armed))
        for _ in range(2):
            self.tick()
        say(f"3. two flat watcher ticks: mark {book.position(pid)['mark_at'] is not None}, exit requests "
            f"{self.n('SELECT COUNT(*) n FROM exit_requests')}")
        self.w.price = 2.0
        self.tick(); self.tick()
        part = ledger.q("SELECT * FROM trades WHERE action='partial'")
        self.assertEqual(len(part), 1)
        say(f"4. price x2.0 -> {part[0]['reason']} partial fill: qty {int(part[0]['qty_raw'])} raw, "
            f"proceeds ${part[0]['usd']:.2f}, pnl ${part[0]['pnl']:+.2f}")
        self.w.price = 2.4; self.tick()
        self.w.price = 1.6; self.tick(); self.tick()
        close = ledger.q("SELECT * FROM trades WHERE action='close'")
        self.assertEqual(len(close), 1); self.assertEqual(book.position(pid)["status"], "closed")
        say(f"5. peak x2.4 then x1.6 -> {close[0]['reason']} final exit: qty {int(close[0]['qty_raw'])} raw, "
            f"proceeds ${close[0]['usd']:.2f}, pnl ${close[0]['pnl']:+.2f}")
        tot = ledger.q1("SELECT SUM(pnl) s FROM trades WHERE action!='open'")
        n = self.n("SELECT COUNT(*) n FROM trades")
        self.assertEqual(n, 3)
        self.assertAlmostEqual(tot["s"], part[0]["usd"] + close[0]["usd"] - p["cost_usd"], places=6)
        say(f"6. accounting: {n} trades (open, partial, close); realized pnl ${tot['s']:+.2f} = proceeds "
            f"${part[0]['usd'] + close[0]['usd']:.2f} - cost ${p['cost_usd']:.2f}; assumptions "
            f"{json.loads(close[0]['assumptions'])['method']}")
        with contextlib.redirect_stdout(io.StringIO()):
            rep = report.run()
        self.assertIn("positions opened 1; exit fills 2", rep)
        say("note: xAI is mocked at grok.ask's callers, so no grok_calls rows exist and the report shows 0 xAI calls / $0 known cost.")
        say("7. report:\n" + "\n".join("   " + l for l in rep.splitlines()))
        if (dst := os.environ.get("E2E_DEMO_OUT")):
            with open(dst, "w") as f:
                f.write("DEV WATCH end-to-end demo (tests/test_demo.py, mocked sources, isolated temp DB, no network, "
                        f"no xAI) generated {time.strftime('%Y-%m-%d %H:%M %Z')}\n\n" + "\n".join(T) + "\n")


class T22_DowntimeNoBackfill(Iso):
    def test_resume_after_downtime_uses_fresh_quote_records_gap_and_backfills_nothing(self):
        """the desk was down 3h while the price crashed. on resume: the gap is recorded on the position, the exit
        decision uses a fresh observation, the fill uses a fresh quote at resume time, and no fill is dated inside
        the unmonitored period or priced at a level nobody observed."""
        with self.w.on():
            self.assertEqual(enter.run(M, source="test")["verdict"], "BUY")
        pid = book.open_positions()[0]["id"]
        self.tick()
        down = 3 * 3600
        with ledger.write() as c:                     # pretend the last good observations were 3h ago
            c.execute("UPDATE positions SET last_wallet_ok=last_wallet_ok-?, last_market_ok=last_market_ok-?, "
                      "mark_at=mark_at-? WHERE id=?", (down, down, down, pid))
        self.w.price = 0.3                            # crashed while nobody watched (passed through the stop unseen)
        resume = time.time()
        self.tick(); self.tick()
        p = book.position(pid)
        self.assertEqual(p["status"], "closed")
        self.assertGreaterEqual(p["max_market_gap"], down - 5); self.assertGreaterEqual(p["market_gaps"], 1)
        self.assertGreaterEqual(p["max_wallet_gap"], down - 5)
        fills = ledger.q("SELECT * FROM trades WHERE action!='open'")
        self.assertEqual(len(fills), 1)
        self.assertGreaterEqual(fills[0]["time"], resume)                       # nothing dated inside the gap
        q = json.loads(fills[0]["quote"])
        self.assertGreaterEqual(q["fetched_at"], resume)                        # fresh quote, taken after resume
        self.assertAlmostEqual(fills[0]["price"], 0.3 * 0.995 * 0.99, delta=0.01)   # observed price, not the stop level
        reqs = ledger.q("SELECT * FROM exit_requests WHERE position_id=?", (pid,))
        self.assertTrue(all(r["created_at"] >= resume for r in reqs))


def desk_trial():
    return ledger.meta("trial_start")


if __name__ == "__main__":
    unittest.main()
