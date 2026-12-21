"""RugCheck LP-lock blind spot: dominant main pool vs summary, on-chain LP burn cross-check, fail-closed."""
from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE / "tests"))

import feeds
from db import DeskDB, load_settings
from agents.verifier import VerifierAgent
from test_cross_desk_edges import _mock_dex, _mock_rpc, _clean_rc

BASE = load_settings(HERE / "settings.yaml")
MINT = "MintLpBlind1111111111111111111111111111111"
LPM = "LpMintBlind111111111111111111111111111111"
INC = "1nc1nerator11111111111111111111111111111111"


class _R:
    def __init__(self, data, code=200):
        self._d, self.status_code = data, code
    def json(self):
        return self._d
    def raise_for_status(self):
        pass


def _report(markets, summary):
    rep = {"token": {"supply": 1000}, "markets": markets, "topHolders": [], "risks": []}
    def get(url, timeout=None):
        return _R({"lpLockedPct": summary}) if "summary" in url else _R(rep)
    with mock.patch.object(feeds.SESSION, "get", side_effect=get):
        return feeds.rugcheck_report(MINT)


def _mkt(usd, pct, mtype="pump_amm"):
    return {"marketType": mtype, "lp": {"baseUSD": usd / 2, "quoteUSD": usd / 2, "lpLockedPct": pct, "lpMint": LPM}}


class TestFeeds(unittest.TestCase):
    def test_dominant_main_market_beats_zero_summary(self):
        r = _report([_mkt(90000, 99.5), _mkt(10000, 0.0)], 0.0)
        self.assertEqual(r["lp_locked_pct"], 99.5)
        self.assertEqual(r["lp_locked_source"], "main_market")
        self.assertEqual(r["lp_mint"], LPM)
        self.assertEqual(r["market_type"], "pump_amm")
        self.assertEqual(r["main_market_share_pct"], 90.0)

    def test_non_dominant_side_market_stays_conservative(self):
        # markets[0] (largest) only 20% share in a fragmented 5-pool token -> summary wins
        r = _report([_mkt(20000, 99.5)] + [_mkt(20000 - i, 0.0) for i in range(1, 5)], 0.0)
        self.assertLess(r["main_market_share_pct"], 50.0)
        self.assertEqual(r["lp_locked_pct"], 0.0)

    def test_burned_lp_current_supply_zero(self):
        m = _mkt(50000, 0.0); m["lp"].update({"lpCurrentSupply": 0, "lpMaxSupply": 1000})
        self.assertEqual(_report([m], 0.0)["lp_locked_pct"], 100.0)

    def _rpc(self, supply, largest=None, owners=None, fail=False):
        def f(method, params, **kw):
            if fail:
                raise RuntimeError("rpc down")
            if method == "getTokenSupply":
                return {"value": {"amount": str(supply)}}
            if method == "getTokenLargestAccounts":
                return {"value": largest}
            if method == "getMultipleAccounts":
                return {"value": [{"data": {"parsed": {"info": {"owner": o}}}} for o in owners]}
        return mock.patch.object(feeds, "_solana_rpc", side_effect=f)

    def test_rpc_zero_supply(self):
        with self._rpc(0):
            self.assertEqual(feeds.check_lp_mint_burned_pct(LPM), 100.0)

    def test_rpc_incinerator_85(self):
        with self._rpc(1000, [{"address": "A1", "amount": "850"}, {"address": "A2", "amount": "150"}], [INC, "Wallet111"]):
            self.assertEqual(feeds.check_lp_mint_burned_pct(LPM), 85.0)

    def test_rpc_eoa_zero(self):
        with self._rpc(1000, [{"address": "A1", "amount": "1000"}], ["Wallet111"]):
            self.assertEqual(feeds.check_lp_mint_burned_pct(LPM), 0.0)

    def test_rpc_error_none(self):
        with self._rpc(0, fail=True):
            self.assertIsNone(feeds.check_lp_mint_burned_pct(LPM))


class TestVerifier(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = DeskDB(Path(self.tmp.name) / "t.db")

    def tearDown(self):
        self.tmp.cleanup()

    def _v(self, rc_over, hook=None):
        rc = _clean_rc(MINT, **rc_over)
        return VerifierAgent(self.db, copy.deepcopy(BASE)).verify_solana_meme(
            "OPTT", MINT, dex_data=_mock_dex("OPTT", MINT), rpc_data=_mock_rpc(MINT),
            rugcheck_data=rc, require_rugcheck=True, lp_rpc_burned_pct=hook)

    def _lp(self, res):
        return next(c for c in res["evidence"]["checks"] if c["check"] == "rugcheck_lp_locked")

    def test_dominant_market_pass(self):
        r = self._v({"lp_locked_pct": 0.0, "market_lp_locked_pct": 99.5, "main_market_share_pct": 90.0})
        self.assertTrue(self._lp(r)["ok"]); self.assertEqual(r["decision"], "PASS", r["failed_field"]); self.assertEqual(self._lp(r)["value"], 99.5)

    def test_side_market_block(self):
        r = self._v({"lp_locked_pct": 0.0, "market_lp_locked_pct": 99.5, "main_market_share_pct": 20.0})
        self.assertFalse(self._lp(r)["ok"]); self.assertEqual(r["decision"], "BLOCK"); self.assertEqual(r.get("failed_field"), "rugcheck_lp_locked")

    def test_rpc_zero_supply_pass(self):
        r = self._v({"lp_locked_pct": 0.0, "market_lp_locked_pct": 0.0, "lp_mint": LPM}, hook=lambda m: 100.0)
        self.assertTrue(self._lp(r)["ok"]); self.assertEqual(r["decision"], "PASS", r["failed_field"]); self.assertEqual(self._lp(r)["lp_source"], "solana_rpc_lp_burn")

    def test_rpc_zero_supply_via_feeds_pass(self):
        def f(method, params, **kw):
            return {"value": {"amount": "0"}}
        with mock.patch.object(feeds, "_solana_rpc", side_effect=f):
            r = self._v({"lp_locked_pct": 0.0, "market_lp_locked_pct": 0.0, "lp_mint": LPM})
        self.assertTrue(self._lp(r)["ok"]); self.assertEqual(r["decision"], "PASS", r["failed_field"]); self.assertEqual(self._lp(r)["lp_source"], "solana_rpc_lp_burn")

    def test_rpc_incinerator_pass(self):
        r = self._v({"lp_locked_pct": 0.0, "lp_mint": LPM}, hook=lambda m: 85.0)
        self.assertTrue(self._lp(r)["ok"]); self.assertEqual(r["decision"], "PASS", r["failed_field"])

    def test_real_rug_block(self):
        r = self._v({"lp_locked_pct": 0.0, "lp_mint": LPM}, hook=lambda m: 0.0)
        self.assertFalse(self._lp(r)["ok"]); self.assertEqual(r["decision"], "BLOCK"); self.assertEqual(r.get("failed_field"), "rugcheck_lp_locked")

    def test_rpc_none_fail_closed(self):
        r = self._v({"lp_locked_pct": 0.0, "lp_mint": LPM}, hook=lambda m: None)
        self.assertFalse(self._lp(r)["ok"]); self.assertEqual(r["decision"], "BLOCK"); self.assertEqual(r.get("failed_field"), "rugcheck_lp_locked")

    def test_rpc_exception_fail_closed(self):
        def boom(m):
            raise RuntimeError("x")
        r = self._v({"lp_locked_pct": 0.0, "lp_mint": LPM}, hook=boom)
        self.assertFalse(self._lp(r)["ok"]); self.assertEqual(r["decision"], "BLOCK")


if __name__ == "__main__":
    unittest.main()
