"""Isolated unit tests for Rolling 1-Minute Velocity Tracker, [1M_FAST] trigger,
Max-Chase Cap (meme_max_5m_chase_pct), and full safety gate enforcement.

Uses a temporary SQLite DB so /workspace/desk/data/desk.db is never touched.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

DESK_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK_DIR))

from db import DeskDB, load_settings
from velocity_tracker import VelocityTracker
from agents.scout import ScoutAgent
from agents.verifier import VerifierAgent
import smart_wallets


def _make_temp_db() -> DeskDB:
    tmp = tempfile.NamedTemporaryFile(prefix="desk_vel_test_", suffix=".db", delete=False)
    tmp.close()
    return DeskDB(Path(tmp.name))


def _mock_pair(
    symbol: str = "FASTCOIN",
    mint: str = "MintFast11111111111111111111111111111111111",
    price: float = 0.0125,
    liq_usd: float = 95000.0,
    age_min: float = 180.0,
    chg_5m: float = 0.4,
    vol_5m: float = 6000.0,
    vol_1h: float = 24000.0,
    buys_5m: int = 24,
    sells_5m: int = 10,
    pair_addr: str = "PairFast11111111111111111111111111111111111",
) -> dict:
    return {
        "chainId": "solana",
        "dexId": "pumpswap",
        "pairAddress": pair_addr,
        "baseToken": {"symbol": symbol, "address": mint},
        "priceUsd": str(price),
        "liquidity": {"usd": liq_usd, "base": 1_000_000.0, "quote": 500.0},
        "pairCreatedAt": (time.time() - age_min * 60.0) * 1000.0,
        "priceChange": {"m5": chg_5m},
        "volume": {"m5": vol_5m, "h1": vol_1h},
        "txns": {"m5": {"buys": buys_5m, "sells": sells_5m}},
    }


def _mock_rpc(mint: str) -> dict:
    return {
        "found": True,
        "mint": mint,
        "mint_authority": None,
        "freeze_authority": None,
        "token_program": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
        "extensions": [],
        "decimals": 6,
    }


def test_velocity_tracker_window_age_and_pruning() -> None:
    vt = VelocityTracker(window_s=60.0, min_age_s=40.0, stale_ttl_s=600.0)
    t0 = 1_700_000_000.0
    mint_a = "MintA11111111111111111111111111111111111111"
    mint_b = "MintB11111111111111111111111111111111111111"

    # First sample -> not enough history
    assert vt.record(mint_a, 1.00, ts=t0, symbol="ALPH") is None
    # 20s later -> still below min_age_s (40s)
    assert vt.record(mint_a, 1.02, ts=t0 + 20.0) is None
    # 40s later -> meets min_age_s, +3.0% over baseline
    chg40 = vt.record(mint_a, 1.03, ts=t0 + 40.0)
    assert chg40 is not None and abs(chg40 - 3.0) < 0.01, f"Expected ~3.0%, got {chg40}"
    # 60s later -> exact 1m window vs t0 (1.00 -> 1.05 = +5.0%)
    chg60 = vt.record(mint_a, 1.05, ts=t0 + 60.0)
    assert chg60 is not None and abs(chg60 - 5.0) < 0.01, f"Expected ~5.0%, got {chg60}"
    # 80s later -> baseline closest to t0+20s (1.02 -> 1.071 = +5.0%)
    chg80 = vt.record(mint_a, 1.071, ts=t0 + 80.0)
    assert chg80 is not None and abs(chg80 - 5.0) < 0.05, f"Expected ~5.0%, got {chg80}"

    # Record a second pool and test stale pruning (> 600s)
    vt.record(mint_b, 2.00, ts=t0 + 10.0, symbol="BETA")
    assert vt.tracked_count() == 2
    pruned = vt.prune(now=t0 + 650.0)  # mint_b is 640s old (>600s), mint_a is 570s old (<=600s)
    assert pruned == 1, f"Expected 1 stale pool pruned, got {pruned}"
    assert vt.tracked_count() == 1
    assert vt.get_chg_1m(mint_b, now=t0 + 650.0) is None
    assert vt.get_chg_1m(mint_a, now=t0 + 650.0) is not None


def test_1m_fast_triggers_before_5m_and_tags_correctly() -> None:
    db = _make_temp_db()
    try:
        settings = load_settings()
        scout = ScoutAgent(db, settings)
        mint = "MintFast11111111111111111111111111111111111"

        # 5m change is only +0.4% (below 1.5% 5m threshold), but 1m velocity is +2.2% (>= 1.5%)
        pair = _mock_pair(symbol="ZOOM", mint=mint, chg_5m=0.4)
        sig_no_1m = scout.evaluate_meme_pool("ZOOM", mint, pair, quote_age_s=0.5, chg_1m=None)
        assert not sig_no_1m["passed"], "Without 1m velocity, 0.4% 5m change must fail"
        assert str(sig_no_1m["first_fail"]).startswith("no_5m_breakout")

        sig_fast = scout.evaluate_meme_pool("ZOOM", mint, pair, quote_age_s=0.5, chg_1m=2.2)
        assert sig_fast["passed"], f"Expected [1M_FAST] pass, got {sig_fast}"
        assert sig_fast["trigger_tag"] == "[1M_FAST]"
        assert sig_fast["alert_tag"] == "[1M_FAST]"
        assert sig_fast["ticket_kind"] == "BREAKOUT_1M"

        # Pure 5m breakout (chg_1m below 1.5%, chg_5m = +4.0%) -> tagged [5M]
        pair_5m = _mock_pair(symbol="STEADY", mint=mint, chg_5m=4.0)
        sig_5m = scout.evaluate_meme_pool("STEADY", mint, pair_5m, quote_age_s=0.5, chg_1m=0.3)
        assert sig_5m["passed"], f"Expected [5M] pass, got {sig_5m}"
        assert sig_5m["trigger_tag"] == "[5M]"
    finally:
        os.unlink(db.db_path)


def test_max_5m_chase_cap() -> None:
    db = _make_temp_db()
    try:
        settings = load_settings()
        scout = ScoutAgent(db, settings)
        ver = VerifierAgent(db, settings)
        mint = "MintChase1111111111111111111111111111111111"

        # +30% 5m spike -> MUST BE REJECTED by max_5m_chase_exceeded (even if chg_1m is +3%)
        pair_30 = _mock_pair(symbol="PUMP", mint=mint, chg_5m=30.0)
        res_30 = scout.evaluate_meme_pool("PUMP", mint, pair_30, quote_age_s=0.5, chg_1m=3.0)
        assert not res_30["passed"], "Expected +30% 5m spike to be rejected"
        assert str(res_30["first_fail"]).startswith("max_5m_chase_exceeded"), f"Got {res_30['first_fail']}"

        # Defense-in-depth in VerifierAgent also rejects +30% 5m spike
        dex_30 = {"fetched_at": time.time(), "pairs": [pair_30]}
        rc_ok = {"found": True, "mint": mint, "rugged": False, "danger": [], "top1_pct": 5.0, "top10_pct": 30.0, "dev_pct": 1.0, "insiders": 0, "lp_locked_pct": 95.0}
        ver_30 = ver.verify_solana_meme("PUMP", mint, dex_data=dex_30, rpc_data=_mock_rpc(mint), rugcheck_data=rc_ok, require_rugcheck=True)
        assert ver_30["decision"] == "BLOCK" and ver_30["failed_field"] == "max_5m_chase_exceeded"

        # +12% 5m move -> ALLOWED (<= 25% cap)
        pair_12 = _mock_pair(symbol="CLEAN", mint=mint, chg_5m=12.0)
        res_12 = scout.evaluate_meme_pool("CLEAN", mint, pair_12, quote_age_s=0.5, chg_1m=2.0)
        assert res_12["passed"], f"Expected +12% 5m move to pass, got {res_12}"
        dex_12 = {"fetched_at": time.time(), "pairs": [pair_12]}
        ver_12 = ver.verify_solana_meme("CLEAN", mint, dex_data=dex_12, rpc_data=_mock_rpc(mint), rugcheck_data=rc_ok, require_rugcheck=True)
        assert ver_12["decision"] == "PASS", f"Expected verifier PASS for +12% move, got {ver_12}"
    finally:
        os.unlink(db.db_path)


def test_fast_trigger_respects_all_safety_gates() -> None:
    db = _make_temp_db()
    try:
        settings = load_settings()
        scout = ScoutAgent(db, settings)
        ver = VerifierAgent(db, settings)
        mint = "MintGate11111111111111111111111111111111111"

        # 1. Buy-ratio gate (< 0.58) blocks [1M_FAST]
        pair_low_buys = _mock_pair(symbol="WEAK", mint=mint, chg_5m=0.5, buys_5m=10, sells_5m=15)
        r_buy = scout.evaluate_meme_pool("WEAK", mint, pair_low_buys, quote_age_s=0.5, chg_1m=3.5)
        assert not r_buy["passed"] and str(r_buy["first_fail"]).startswith("weak_buyer_flow")

        # 2. Liquidity gate (< $40k) blocks [1M_FAST]
        pair_low_liq = _mock_pair(symbol="THIN", mint=mint, chg_5m=0.5, liq_usd=25000.0)
        r_liq = scout.evaluate_meme_pool("THIN", mint, pair_low_liq, quote_age_s=0.5, chg_1m=3.5)
        assert not r_liq["passed"] and str(r_liq["first_fail"]).startswith("low_meme_liq")

        # 3. 1h volume gate (< $10k) blocks [1M_FAST]
        pair_low_vol = _mock_pair(symbol="DEAD", mint=mint, chg_5m=0.5, vol_1h=5000.0, vol_5m=2000.0)
        r_vol = scout.evaluate_meme_pool("DEAD", mint, pair_low_vol, quote_age_s=0.5, chg_1m=3.5)
        assert not r_vol["passed"] and str(r_vol["first_fail"]).startswith("low_meme_vol_1h")

        # 4. RugCheck #1 whale cap (> 10%) blocks [1M_FAST]
        pair_ok = _mock_pair(symbol="MEV", mint=mint, chg_5m=0.8)
        sig = scout.evaluate_meme_pool("MEV", mint, pair_ok, quote_age_s=0.5, chg_1m=3.0)
        assert sig["passed"] and sig["trigger_tag"] == "[1M_FAST]"
        dex_ok = {"fetched_at": time.time(), "pairs": [pair_ok]}
        rc_whale = {"found": True, "mint": mint, "rugged": False, "danger": [], "top1_pct": 18.0, "top10_pct": 42.0, "dev_pct": 1.0, "insiders": 0, "lp_locked_pct": 95.0}
        v_whale = ver.verify_solana_meme("MEV", mint, dex_data=dex_ok, rpc_data=_mock_rpc(mint), rugcheck_data=rc_whale, require_rugcheck=True)
        assert v_whale["decision"] == "BLOCK" and v_whale["failed_field"] == "rugcheck_top1_pct"

        # 5. Smart-wallet confluence blocks single-wallet/MEV spike (1 distinct buyer) and passes >= 2
        with db.connect() as conn:
            smart_wallets.ensure_schema(conn)
        with patch.object(smart_wallets, "fetch_recent_buyers", return_value={"ok": True, "buyers": ["SingleMevWallet111111111111111111111111111"], "note": "mock"}):
            conf_fail = smart_wallets.check_confluence(db, settings, "MEV", mint, pair_address=pair_ok["pairAddress"])
            assert not conf_fail["passed"], f"Single-wallet MEV spike must be blocked, got {conf_fail}"
            assert conf_fail["distinct_buyers"] == 1

        with patch.object(
            smart_wallets,
            "fetch_recent_buyers",
            return_value={
                "ok": True,
                "buyers": [
                    "BuyerWalletOne1111111111111111111111111111",
                    "BuyerWalletTwo2222222222222222222222222222",
                ],
                "note": "mock",
            },
        ):
            conf_pass = smart_wallets.check_confluence(db, settings, "MEV", mint, pair_address=pair_ok["pairAddress"])
            assert conf_pass["passed"], f"2 distinct buyers should pass confluence, got {conf_pass}"
            assert conf_pass["distinct_buyers"] == 2
    finally:
        os.unlink(db.db_path)


if __name__ == "__main__":
    test_velocity_tracker_window_age_and_pruning()
    test_1m_fast_triggers_before_5m_and_tags_correctly()
    test_max_5m_chase_cap()
    test_fast_trigger_respects_all_safety_gates()
    print("ALL VELOCITY TRACKER & MAX-CHASE CAP TESTS PASSED!")
