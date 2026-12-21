"""Isolated tests for Single-Whale (#1 <= 10%) cap and Solana Smart-Wallet Confluence.

Uses a temporary SQLite DB so /workspace/desk/data/desk.db is never touched.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

DESK_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DESK_DIR))

from db import DeskDB, load_settings
from agents.verifier import VerifierAgent
import smart_wallets


def _make_temp_db() -> DeskDB:
    tmp = tempfile.NamedTemporaryFile(prefix="desk_sw_test_", suffix=".db", delete=False)
    tmp.close()
    return DeskDB(Path(tmp.name))


def _mock_dex(symbol: str, mint: str, pair: str = "Pair1111111111111111111111111111111111111111") -> dict:
    return {
        "fetched_at": time.time(),
        "pairs": [
            {
                "chainId": "solana",
                "dexId": "pumpswap",
                "pairAddress": pair,
                "baseToken": {"symbol": symbol, "address": mint},
                "liquidity": {"usd": 120000.0, "base": 1000000.0, "quote": 600.0},
                "pairCreatedAt": (time.time() - 7200) * 1000.0,
            }
        ],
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


def test_single_whale_cap() -> None:
    db = _make_temp_db()
    settings = load_settings()
    ver = VerifierAgent(db, settings)
    mint = "MintWhaleTest11111111111111111111111111111111"
    dex = _mock_dex("WHALE", mint)
    rpc = _mock_rpc(mint)

    # Case 1: #1 holder = 35% (with top-10 = 48.5% <= 50%) -> MUST BE REJECTED by rugcheck_top1_pct
    rc_whale = {
        "found": True,
        "mint": mint,
        "rugged": False,
        "danger": [],
        "top1_pct": 35.0,
        "top10_pct": 48.5,
        "dev_pct": 1.0,
        "insiders": 0,
        "lp_locked_pct": 95.0,
    }
    res_block = ver.verify_solana_meme("WHALE", mint, dex_data=dex, rpc_data=rpc, rugcheck_data=rc_whale, require_rugcheck=True)
    assert res_block["decision"] == "BLOCK", f"Expected BLOCK for 35% #1 holder, got {res_block}"
    assert res_block["failed_field"] == "rugcheck_top1_pct", f"Expected rugcheck_top1_pct, got {res_block['failed_field']}"

    # Case 2: #1 holder = 8.0% (top-10 = 40.0%) -> MUST PASS
    rc_clean = dict(rc_whale, top1_pct=8.0, top10_pct=40.0)
    res_pass = ver.verify_solana_meme("WHALE", mint, dex_data=dex, rpc_data=rpc, rugcheck_data=rc_clean, require_rugcheck=True)
    assert res_pass["decision"] == "PASS", f"Expected PASS for 8% #1 holder, got {res_pass}"

    # Case 3: #1 holder = 10.0% exact boundary -> MUST PASS
    rc_edge = dict(rc_whale, top1_pct=10.0, top10_pct=40.0)
    res_edge = ver.verify_solana_meme("WHALE", mint, dex_data=dex, rpc_data=rpc, rugcheck_data=rc_edge, require_rugcheck=True)
    assert res_edge["decision"] == "PASS", f"Expected PASS at 10.0% boundary, got {res_edge}"

    os.unlink(db.db_path)
    print("[PASS] test_single_whale_cap (35% blocked by rugcheck_top1_pct, 8% & 10% pass)")


def test_confluence_gate_and_boost() -> None:
    db = _make_temp_db()
    settings = load_settings()
    mint = "MintConfTest111111111111111111111111111111111"
    w1 = "BuyerWallet111111111111111111111111111111111"
    w2 = "BuyerWallet222222222222222222222222222222222"
    w_smart = "SmartWallet333333333333333333333333333333333"

    # Seed one smart wallet
    with db.connect() as conn:
        added = smart_wallets.seed_wallets(conn, [{"wallet": w_smart, "label": "alpha1"}])
        assert added == 1

    # Case 1: 1 buyer (<2) -> FAILS
    c1 = smart_wallets.check_confluence(db, settings, "TEST", mint, buyers_override=[w1])
    assert not c1["passed"], f"Expected FAIL with 1 buyer, got {c1}"
    assert c1["distinct_buyers"] == 1
    assert c1["smart_hits"] == 0
    assert c1["boost_mult"] == 1.0

    # Case 2: 2 distinct non-smart buyers -> PASSES with 1.0x boost
    c2 = smart_wallets.check_confluence(db, settings, "TEST", mint, buyers_override=[w1, w2, w1])
    assert c2["passed"], f"Expected PASS with 2 distinct buyers, got {c2}"
    assert c2["distinct_buyers"] == 2
    assert c2["smart_hits"] == 0
    assert c2["boost_mult"] == 1.0
    assert c2["tag"] == ""

    # Case 3: 2 distinct buyers including 1 smart wallet -> PASSES with 1.5x boost & [SMART x1]
    c3 = smart_wallets.check_confluence(db, settings, "TEST", mint, buyers_override=[w1, w_smart])
    assert c3["passed"], f"Expected PASS with smart buyer, got {c3}"
    assert c3["distinct_buyers"] == 2
    assert c3["smart_hits"] == 1
    assert c3["boost_mult"] == 1.5
    assert c3["tag"] == "[SMART x1]"

    # Case 4: Helius transient error -> fails closed gracefully with note='helius_transient_error'
    c4 = smart_wallets.check_confluence(db, settings, "TEST", mint, error_override="helius_transient_error:Timeout")
    assert not c4["passed"]
    assert c4["note"] == "helius_transient_error"

    with db.connect() as conn:
        st = smart_wallets.get_stats(conn)
        assert st["checks_total"] == 4
        assert st["checks_passed"] == 2
        assert st["smart_hit_checks"] == 1
        assert st["qualified_count"] == 1

    os.unlink(db.db_path)
    print("[PASS] test_confluence_gate_and_boost (1 fail, 2 pass, smart boost 1.5x + [SMART x1], transient error handled)")


def test_wallet_auto_qualification() -> None:
    db = _make_temp_db()
    settings = load_settings()
    w_good = "GoodWallet4444444444444444444444444444444444"
    w_lucky = "LuckyWallet555555555555555555555555555555555"

    # Simulate 20 trades across 5 tokens:
    # - w_good: 12 wins (+$10 each across 4 tokens = $30/token, max_share = 25% <= 50%), 8 losses (-$5 each) -> 60% WR, +$80 net -> QUALIFIES!
    # - w_lucky: 12 wins (1 lucky token +$200, 11 others +$2 each -> max_share > 90% > 50%), 8 losses (-$5) -> MUST NOT QUALIFY!
    for i in range(20):
        tok = f"MintTok{i % 4}"
        if i < 12:
            smart_wallets.record_trade_outcome(db, settings, [w_good], f"T{i%4}", tok, 10.0)
            lucky_pnl = 200.0 if i == 0 else 2.0
            smart_wallets.record_trade_outcome(db, settings, [w_lucky], f"T{i%4}", f"MintLuck{i}", lucky_pnl)
        else:
            smart_wallets.record_trade_outcome(db, settings, [w_good], f"T{i%4}", tok, -5.0)
            smart_wallets.record_trade_outcome(db, settings, [w_lucky], f"T{i%4}", f"MintLuck{i}", -5.0)

    with db.connect() as conn:
        g = conn.execute("SELECT * FROM smart_wallets WHERE wallet=?", (w_good,)).fetchone()
        lk = conn.execute("SELECT * FROM smart_wallets WHERE wallet=?", (w_lucky,)).fetchone()
        assert g["closed_trades"] == 20 and g["wins"] == 12
        assert abs(float(g["win_rate"]) - 0.60) < 1e-4
        assert float(g["max_single_token_share"]) <= 0.50
        assert int(g["qualified"]) == 1, f"Expected w_good to qualify, got {dict(g)}"

        assert lk["closed_trades"] == 20 and lk["wins"] == 12
        assert float(lk["max_single_token_share"]) > 0.50
        assert int(lk["qualified"]) == 0, f"Expected w_lucky NOT to qualify (single-token dominance), got {dict(lk)}"

    os.unlink(db.db_path)
    print("[PASS] test_wallet_auto_qualification (20+ trades, 60% WR, <=50% single-token share qualifies; lucky whale blocked)")


def test_tx_buyer_parser() -> None:
    now = time.time()
    mint = "MintParseTest1111111111111111111111111111111"
    pair = "PairParseTest1111111111111111111111111111111"
    b1 = "BuyerAAA111111111111111111111111111111111111"
    b2 = "BuyerBBB222222222222222222222222222222222222"
    b_old = "BuyerOLD333333333333333333333333333333333333"
    txs = [
        {"timestamp": now - 60, "feePayer": b1, "tokenTransfers": [{"mint": mint, "tokenAmount": 500, "toUserAccount": b1, "fromUserAccount": pair}]},
        {"timestamp": now - 120, "feePayer": b2, "tokenTransfers": [{"mint": mint, "tokenAmount": 1200, "toUserAccount": b2, "fromUserAccount": pair}]},
        {"timestamp": now - 2000, "feePayer": b_old, "tokenTransfers": [{"mint": mint, "tokenAmount": 900, "toUserAccount": b_old, "fromUserAccount": pair}]},
        # Sell tx (mint goes to pair, not buyer) -> should NOT count as buyer
        {"timestamp": now - 30, "feePayer": b_old, "tokenTransfers": [{"mint": mint, "tokenAmount": 900, "toUserAccount": pair, "fromUserAccount": b_old}]},
    ]
    buyers = smart_wallets._extract_buyers_from_txs(txs, mint, pair, cutoff_ts=now - 900)
    assert buyers == sorted([b1, b2]), f"Expected {[b1, b2]}, got {buyers}"
    print("[PASS] test_tx_buyer_parser (15m window, sells & pool/router excluded)")


if __name__ == "__main__":
    test_single_whale_cap()
    test_confluence_gate_and_boost()
    test_wallet_auto_qualification()
    test_tx_buyer_parser()
    print("ALL SMART-WALLET CONFLUENCE & SINGLE-WHALE TESTS PASSED (4/4)")
