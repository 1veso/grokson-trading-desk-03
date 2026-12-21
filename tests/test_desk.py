# regression tests. run: cd /workspace/desk && python3 -m unittest discover -s tests -v
# every test uses a throwaway SQLite file and fake sources; nothing touches the network or desk.db.
import json, math, os, sys, tempfile, threading, time, unittest
from unittest import mock
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.chdir(HERE); sys.path.insert(0, HERE)
import config, settings, ledger, book, watch, rpc, facts, quote, grok, enter, util, pulse

M = "MintAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"[:44]
POOL = "PoolPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPPP"[:44]
OWNERS = [f"Owner{i}" for i in range(10)]


def acct(owner, amount, mint=M):
    return {"data": {"parsed": {"info": {"mint": mint, "owner": owner, "tokenAmount": {"amount": str(amount)}}}}}


def snap():
    cohort = {o: {"raw0": "1000", "accounts": [f"acc_{o}"], "slot": 100} for o in OWNERS}
    return {"creator": "DevWallet", "dev0_raw": "5000", "dev_accounts": ["acc_dev"], "dev0_pct": 5.0,
            "cohort": cohort, "cohort0_sum": "10000", "supply_raw": "100000", "slot_min": 100, "slot_max": 100,
            "commitment": "confirmed", "at": time.time()}


def balances(dev=5000, owners=None):
    owners = owners or {}
    v = {"acc_dev": acct("DevWallet", dev)}
    for o in OWNERS:
        v[f"acc_{o}"] = acct(o, owners.get(o, 1000))
    return v


def pair(price=1.0, liq=50000.0, addr=POOL):
    return {"pair": addr, "dex": "raydium", "quote": settings.WSOL, "price": price, "liq_usd": liq,
            "buys_1h": 10, "sells_1h": 10, "symbol": "TST"}


def good_quote(qty, usd=24.0, at=None):
    return {"usd": usd, "quote": {"fetched_at": at or time.time(), "in_raw": qty, "out_raw": int(usd * 1e6)},
            "assumptions": {"method": "paper_jupiter_quote", "delay_haircut_bps": 100}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        config.DB_PATH = os.path.join(self.tmp, "t.db")     # runtime override only; config.py file untouched
        import fundfix; config.FUNDING_FILE = fundfix.funded(self.tmp)   # temp gate, FUNDED
        ledger.reset_cache()
        ledger.connect()
        fundfix.trial_on()                     # entry gate open: measured trial active (temp DB)
        self._wr = mock.patch.object(book, "watcher_running", lambda: True); self._wr.start()
        self.addCleanup(self._wr.stop)
        self.now = time.time()
        self.healthy()

    def tearDown(self):
        ledger.reset_cache()
        del config.DB_PATH

    def healthy(self):
        with ledger.write() as c:
            for s in ("watcher", "rpc", "market"):
                c.execute("INSERT OR REPLACE INTO health(source,last_ok,failures) VALUES(?,?,0)", (s, time.time()))

    def open_pos(self, mint=M, qty=25_000_000, cost=25.0, **over):
        p = {"mint": mint, "symbol": "TST", "decimals": 6, "snap": snap(), "pool": pair(), "price": 1.0,
             "price_at": time.time(), "x_read": "ok", "check_id": int(time.time() * 1e6) % 10**9, "evidence": [],
             "decided_at": time.time()}
        p.update(over)
        with ledger.write() as c:
            return book._insert_position(c, p, qty, cost, f"paper-entry:{p['check_id']}", "test")

    def tick(self, wallet=None, pairs=None, market_err=None, wallet_err=None, sell=None, w=None):
        w = w or watch.Watcher()
        def multi(accts, min_slot=None):
            if wallet_err: raise util.SourceError(wallet_err)
            vals = wallet if wallet is not None else balances()
            return {"slot": 200, "max_slot": 200, "values": {a: vals.get(a) for a in accts}}
        def pb(mints):
            if market_err: raise util.SourceError(market_err)
            return {m: (pairs if pairs is not None else [pair()]) for m in mints}
        with mock.patch.object(rpc, "multiple", multi), mock.patch.object(facts, "pools_batch", pb), \
             mock.patch.object(rpc, "owner_accounts", lambda o, m, min_slot=None: {"slot": 201, "raw": 0, "accounts": []}), \
             mock.patch.object(rpc, "slot", lambda: 200), \
             mock.patch.object(quote, "sell", sell or (lambda m, q: good_quote(q))):
            w.cycle()
        w.pool.shutdown(wait=True)


class T01_SignalsAreNotFills(Base):
    def test_live_signal_only_requests(self):
        with mock.patch.object(config, "PAPER", False):
            pid = self.open_pos()
            self.tick(pairs=[pair(price=0.5)])            # -50% -> stop
        p = book.position(pid)
        self.assertEqual(p["qty_raw"], "25000000")       # holdings untouched
        self.assertEqual(p["status"], "closing")
        self.assertEqual(ledger.q1("SELECT COUNT(*) n FROM trades WHERE action!='open'")["n"], 0)
        r = book.pending_requests()[0]
        self.assertEqual((r["reason"], r["kind"]), ("stop", "full"))

    def test_paper_fill_closes_with_fresh_quote(self):
        pid = self.open_pos()
        self.tick(pairs=[pair(price=0.5)])
        p = book.position(pid)
        self.assertEqual(p["status"], "closed")
        t = ledger.q1("SELECT * FROM trades WHERE action='close'")
        self.assertTrue(t["fill_ref"].startswith("paper:"))
        self.assertAlmostEqual(t["pnl"], 24.0 - 25.0)

    def test_quote_failure_leaves_request_unresolved(self):
        pid = self.open_pos()
        def bad(m, q): raise util.SourceError("no route")
        self.tick(pairs=[pair(price=0.5)], sell=bad)
        r = book.pending_requests()[0]
        self.assertEqual(r["unresolved"], 1)
        self.assertEqual(book.position(pid)["qty_raw"], "25000000")


class T02_IdempotentFills(Base):
    def test_duplicate_ref_and_overfill_rejected(self):
        with mock.patch.object(config, "PAPER", False):
            pid = self.open_pos()
            with ledger.write() as c:
                rid = book.create_exit(c, book.position(pid, c), "stop", "full", 1.0)
            book.apply_fill(rid, 10_000_000, 9.0, "manual:tx1", "manual")
            with self.assertRaises(book.DuplicateFill):
                book.apply_fill(rid, 10_000_000, 9.0, "manual:tx1", "manual")
            with self.assertRaises(book.FillRejected):
                book.apply_fill(rid, 20_000_000, 9.0, "manual:tx2", "manual")   # more than remaining
            book.apply_fill(rid, 15_000_000, 12.0, "manual:tx3", "manual")
        p = book.position(pid)
        self.assertEqual((p["status"], p["qty_raw"]), ("closed", "0"))
        self.assertAlmostEqual(book.realized_today(), (9 + 12) - 25.0)

    def test_restart_does_not_refill(self):
        pid = self.open_pos()
        self.tick(pairs=[pair(price=0.5)])
        n = ledger.q1("SELECT COUNT(*) n FROM trades")["n"]
        ledger.reset_cache()                              # "restart"
        self.tick(pairs=[pair(price=0.5)])
        self.assertEqual(ledger.q1("SELECT COUNT(*) n FROM trades")["n"], n)


class T03_FullBeatsPartial(Base):
    def test_one_action_full_wins(self):
        pid = self.open_pos()
        with ledger.write() as c:
            c.execute("UPDATE positions SET pulse='fading', pulse_valid_until=? WHERE id=?", (time.time() + 600, pid))
        self.tick(wallet=balances(dev=0), w=None, sell=lambda m, q: (_ for _ in ()).throw(util.SourceError("x")))
        reqs = ledger.q("SELECT * FROM exit_requests")
        self.assertEqual(len(reqs), 1)
        self.assertEqual((reqs[0]["reason"], reqs[0]["kind"]), ("dev_balance_drop", "full"))

    def test_take_profit_flag_only_after_fill(self):
        with mock.patch.object(config, "PAPER", False):
            pid = self.open_pos()
            self.tick(pairs=[pair(price=2.0)])
            self.assertEqual(book.position(pid)["took"], 0)
            r = book.pending_requests()[0]
            self.assertEqual((r["reason"], r["qty_req_raw"]), ("take_profit", "12500000"))
            self.tick(pairs=[pair(price=2.0)])            # same signal again: no duplicate request
            self.assertEqual(len(ledger.q("SELECT * FROM exit_requests")), 1)
            book.apply_fill(r["id"], 12_500_000, 25.0, "manual:tp", "manual")
            self.assertEqual(book.position(pid)["took"], 1)

    def test_full_supersedes_pending_partial(self):
        with mock.patch.object(config, "PAPER", False):
            pid = self.open_pos()
            self.tick(pairs=[pair(price=2.0)])            # take_profit partial
            self.tick(pairs=[pair(price=2.0, liq=1000)])  # liq drop -> full
        st = {r["reason"]: r["status"] for r in ledger.q("SELECT * FROM exit_requests")}
        self.assertEqual(st, {"take_profit": "superseded", "liq_value_drop": "pending"})


class T04_PulseNeverResurrects(Base):
    def test_closed_position_stays_closed(self):
        pid = self.open_pos()
        def slow_ask(*a, **k):
            with ledger.write() as c:                     # position closes while Grok is "thinking"
                c.execute("UPDATE positions SET status='closed', closed_at=? WHERE id=?", (time.time(), pid))
            return ({"state": "rising", "posts_last_hour": 5, "posts_hour_before": 3, "warnings": [], "note": "",
                     "evidence": [{"post_id": "123456", "author": "a",
                                   "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}]}, 1)
        with mock.patch.object(pulse, "ask", slow_ask):
            pulse.run()
        p = book.position(pid)
        self.assertEqual((p["status"], p["pulse"]), ("closed", "unknown"))

    def test_expired_pulse_is_unknown(self):
        pid = self.open_pos()
        with ledger.write() as c:
            c.execute("UPDATE positions SET pulse='dead', pulse_valid_until=? WHERE id=?", (time.time() - 1, pid))
        self.assertEqual(watch.pulse_signals(book.position(pid), time.time()), [])


class T05_GrokSchema(Base):
    def ev(self, n=2, mint=True):
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        return [{"post_id": str(10**6 + i), "created_at": ts, "author": f"user{i}", "contains_mint": mint} for i in range(n)]

    def base(self, **k):
        a = {"verdict": "BUY", "confidence": 0.9, "why": "w", "x_read": "x", "posts_last_hour": 4,
             "contract_matches": True, "evidence": self.ev()}
        a.update(k)
        return a

    def test_bad_types_rejected(self):
        for bad in [{"confidence": True}, {"confidence": float("nan")}, {"confidence": 1.5}, {"verdict": "buy"},
                    {"posts_last_hour": "4"}, {"contract_matches": "yes"}]:
            with self.assertRaises(grok.ModelOutputError, msg=str(bad)):
                grok.validate_entry(self.base(**bad), M)

    def test_buy_without_evidence_becomes_skip(self):
        self.assertEqual(grok.validate_entry(self.base(evidence=[]), M)["verdict"], "SKIP")
        self.assertEqual(grok.validate_entry(self.base(evidence=self.ev(mint=False)), M)["verdict"], "SKIP")
        self.assertEqual(grok.validate_entry(self.base(contract_matches=False), M)["verdict"], "SKIP")
        self.assertEqual(grok.validate_entry(self.base(), M)["verdict"], "BUY")

    def test_strict_json(self):
        with self.assertRaises(grok.ModelOutputError):
            grok.parse_json('Sure! {"verdict": "BUY"}')
        self.assertEqual(grok.parse_json('{"a": 1}'), {"a": 1})

    def test_thin_pulse_is_unknown(self):
        v = grok.validate_pulse({"state": "dead", "posts_last_hour": 0, "posts_hour_before": 9, "evidence": []})
        self.assertEqual(v["state"], "unknown")


class T06_HolderAggregation(Base):
    def test_same_owner_new_account_is_not_departure(self):
        pid = self.open_pos()
        vals = balances(owners={o: 0 for o in OWNERS[:5]})          # 5 owners' old accounts empty...
        w = watch.Watcher()
        def refresh(o, m, min_slot=None):                           # ...but they moved to new own accounts
            return {"slot": 201, "raw": 1000, "accounts": [f"acc_{o}", f"new_{o}"]}
        with mock.patch.object(rpc, "multiple", lambda a, min_slot=None: {"slot": 200, "values": {x: vals.get(x) for x in a}}), \
             mock.patch.object(rpc, "owner_accounts", refresh), \
             mock.patch.object(facts, "pools_batch", lambda ms: {m: [pair()] for m in ms}):
            w.cycle()
        w.pool.shutdown(wait=True)
        self.assertEqual(ledger.q("SELECT * FROM exit_requests"), [])
        coh = json.loads(book.position(pid)["cohort"])
        self.assertIn("new_Owner0", coh["Owner0"]["accounts"])

    def test_real_departure_fires(self):
        self.open_pos()
        with mock.patch.object(config, "PAPER", False):
            self.tick(wallet=balances(owners={o: 0 for o in OWNERS[:3]}))
        self.assertEqual(book.pending_requests()[0]["reason"], "holder_balance_drop")

    def test_closed_or_reassigned_account_counts_zero(self):
        self.assertEqual(rpc._acct_amount(None, M, "o"), 0)
        self.assertEqual(rpc._acct_amount(acct("someone_else", 99), M, "o"), 0)
        self.assertEqual(rpc._acct_amount(acct("o", 99, mint="Other"), M, "o"), 0)
        self.assertEqual(rpc._acct_amount(acct("o", 99), M, "o"), 99)

    def test_unresolved_owner_skips_holder_rule(self):
        self.open_pos()
        with mock.patch.object(config, "MAX_OWNER_REFRESH_PER_CYCLE", 0, create=True):
            with mock.patch.object(config, "PAPER", False):
                self.tick(wallet=balances(owners={o: 0 for o in OWNERS[:9]}))
        self.assertEqual(ledger.q("SELECT * FROM exit_requests"), [])   # unknown, not fired


class T07_PoolPin(Base):
    def test_missing_pin_needs_two_ticks_and_never_switches(self):
        pid = self.open_pos()
        other = [pair(price=1.0, addr="OtherPool111111111111111111111111111111111")]
        with mock.patch.object(config, "PAPER", False):
            self.tick(pairs=other)
            self.assertEqual(ledger.q("SELECT * FROM exit_requests"), [])
            p = book.position(pid)
            self.assertEqual((p["pool_status"], p["pool_address"]), ("migration_suspected", POOL))
            self.tick(pairs=other)
        self.assertEqual(book.pending_requests()[0]["reason"], "pinned_pool_missing")
        self.assertEqual(book.position(pid)["pool_address"], POOL)


class T08_IndependentSources(Base):
    def test_wallet_signal_fires_while_market_down(self):
        self.open_pos()
        with mock.patch.object(config, "PAPER", False):
            self.tick(wallet=balances(dev=0), market_err="dexscreener 503")
        self.assertEqual(book.pending_requests()[0]["reason"], "dev_balance_drop")
        self.assertGreater(ledger.q1("SELECT failures FROM health WHERE source='market'")["failures"], 0)

    def test_price_stop_fires_while_rpc_down(self):
        self.open_pos()
        with mock.patch.object(config, "PAPER", False):
            self.tick(pairs=[pair(price=0.5)], wallet_err="rpc 429")
        self.assertEqual(book.pending_requests()[0]["reason"], "stop")

    def test_outage_alert_deduplicated_and_entries_blocked(self):
        self.open_pos()
        for _ in range(3):
            self.tick(market_err="down")
        n = ledger.q1("SELECT COUNT(*) n FROM events WHERE kind='degraded'")["n"]
        self.assertEqual(n, 1)
        with ledger.write() as c:
            c.execute("UPDATE health SET last_ok=? WHERE source='market'", (time.time() - 10_000,))
        self.assertEqual(book.guard("X" * 44), "monitoring_unhealthy:market")


class T09_QuoteFreshness(Base):
    def test_quote_before_decision_rejected(self):
        d = time.time()
        self.assertIsNotNone(quote.fresh({"fetched_at": d - 1}, d))
        self.assertIsNotNone(quote.fresh({"fetched_at": time.time() - 60}, d - 100))
        self.assertIsNone(quote.fresh({"fetched_at": time.time()}, d))

    def test_paper_open_rejects_stale_quote(self):
        p = {"mint": M, "symbol": "TST", "decimals": 6, "snap": snap(), "pool": pair(), "price": 1.0,
             "price_at": time.time(), "check_id": 7, "decided_at": time.time()}
        pid, why = book.paper_open(p, good_quote(25_000_000, at=time.time() - 120))
        self.assertIsNone(pid)
        self.assertTrue(why.startswith("stale_entry_quote"))


class T10_Budget(Base):
    def test_no_budget_refuses_without_network(self):
        with mock.patch.object(config, "XAI_DAILY_BUDGET_USD", None, create=True), \
             mock.patch.object(grok.requests, "post", side_effect=AssertionError("network used")):
            with self.assertRaises(grok.BudgetError):
                grok.ask("entry", "s", {})

    def test_unknown_cost_counts_against_budget(self):
        with ledger.write() as c:
            for _ in range(4):
                c.execute("INSERT INTO grok_calls(time,job,status) VALUES(?,?,'http_error')", (time.time(), "entry"))
        with mock.patch.object(config, "XAI_DAILY_BUDGET_USD", 2.0, create=True), \
             mock.patch.object(grok.requests, "post", side_effect=AssertionError("network used")):
            self.assertEqual(grok.spent_today()["committed_usd"], 2.0)
            with self.assertRaises(grok.BudgetError):
                grok.ask("entry", "s", {})


class T11_RetriesAndDedupe(Base):
    def test_reason_classes(self):
        n = time.time()
        self.assertEqual(enter.classify("source_down: x", now=n)[0], "transient")
        self.assertEqual(enter.classify("max_open", now=n)[0], "capacity")
        self.assertEqual(enter.classify("already_rugged", now=n)[0], "terminal")
        self.assertEqual(enter.classify("thin_pool", now=n)[0], "threshold")
        c, t = enter.classify("too_fresh", {"age_min": 10}, now=n)
        self.assertEqual(c, "too_fresh")
        self.assertAlmostEqual(t - n, 20 * 60)

    def test_eligibility_follows_retry_after(self):
        enter._log(M, {"verdict": "SKIP", "reason": "source_down: rugcheck"}, "t")
        self.assertFalse(enter.eligible(M)[0])
        self.assertTrue(enter.eligible(M, now=time.time() + 16 * 60)[0])

    def test_scan_dedupe(self):
        with mock.patch.multiple(config, create=True, SCAN_MIN_DISTINCT_ACCOUNTS=None, SCAN_MIN_AGED_ACCOUNTS=None):
            leads = grok.validate_scan({"leads": [{"mint": M}, {"mint": M}, {"mint": "bad!"}]})   # dedupe only
        self.assertEqual([l["mint"] for l in leads], [M])

    def test_mint_checks_fail_closed(self):
        mi = {"exists": True, "program": settings.TOKEN_2022_PROGRAM, "type": "mint", "initialized": True,
              "decimals": 6, "supply_raw": 10, "has_mint_authority_field": True, "has_freeze_authority_field": True,
              "extensions": ["metadataPointer", "transferHook"]}
        self.assertEqual(facts.mint_check(M, mi), "unsupported_extension:transferHook")
        self.assertIsNone(facts.mint_check(M, {**mi, "extensions": ["metadataPointer", "tokenMetadata"]}))
        self.assertEqual(facts.mint_check(M, {**mi, "program": "Other"}), "not_a_token_mint")


class T12_DaysAndRedaction(Base):
    def test_berlin_day_boundary(self):
        import datetime
        from zoneinfo import ZoneInfo
        ts = datetime.datetime(2026, 11, 2, 23, 30, tzinfo=datetime.timezone.utc).timestamp()  # 00:30 Berlin
        self.assertEqual(util.risk_day(ts), "2026-11-03")
        a, b = util.day_bounds("2026-11-03")
        self.assertEqual(datetime.datetime.fromtimestamp(a, ZoneInfo("Europe/Berlin")).hour, 0)

    def test_redaction(self):
        with mock.patch.dict(os.environ, {"XAI_API_KEY": "xai-SECRETSECRETSECRET123"}), \
             mock.patch.object(config, "RPC_URL", "https://rpc.example.com/?api-key=abc123"):
            s = util.redact("key xai-SECRETSECRETSECRET123 url https://rpc.example.com/?api-key=abc123 Bearer tok.en")
        for leak in ("SECRETSECRET", "abc123", "tok.en"):
            self.assertNotIn(leak, s)

    def test_concurrent_writers_serialize(self):
        pid = self.open_pos()
        with mock.patch.object(config, "PAPER", False):
            with ledger.write() as c:
                rid = book.create_exit(c, book.position(pid, c), "stop", "full", 1.0)
            errs = []
            def f(i):
                try:
                    book.apply_fill(rid, 25_000_000, 20.0, f"manual:race{i}", "manual")
                except (book.FillRejected, book.DuplicateFill) as e:
                    errs.append(e)
            ts = [threading.Thread(target=f, args=(i,)) for i in range(4)]
            [t.start() for t in ts]; [t.join() for t in ts]
        self.assertEqual(ledger.q1("SELECT COUNT(*) n FROM trades WHERE action='close'")["n"], 1)
        self.assertEqual(len(errs), 3)


if __name__ == "__main__":
    unittest.main()
