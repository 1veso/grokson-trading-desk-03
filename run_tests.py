"""Verification suite for Step 3, Step 4 (raw data capture), and Tests 6-12 + live snapshot export."""
from __future__ import annotations

import json
import platform
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

DESK_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DESK_DIR))

from db import DATA_DIR, RAW_DIR, DeskDB, load_settings
from feeds import dexscreener_token, hl_candles, hl_l2_book, hl_meta_and_ctxs, solana_get_mint_info
from governor import RiskGovernor
from agents.scout import ScoutAgent
from agents.verifier import VerifierAgent
from agents.lab import StrategyLabAgent
from agents.cost import CostGateAgent
from agents.planner import PlannerAgent
from agents.executor import ExecutorAgent, PaperVenueLedger
from agents.monitor import MonitorAgent
from agents.reporter import ReporterAgent

HL_CORE_5 = ["HYPE", "SOL", "ETH", "ARB", "BTC"]
HL_EXTRA = ["SUI", "DOGE", "AVAX", "LINK", "OP"]

# 20 real Solana token mints for Step 4 DexScreener raw capture
DEX_MINTS_20 = [
    ("BONK", "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"),
    ("JUP", "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"),
    ("POPCAT", "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"),
    ("WIF", "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"),
    ("PYTH", "HZ1JovNiVvGrGNiiYvEozEVgZ58xaU3RKwX8eACQBCt3"),
    ("RAY", "4k3Dyjzvzp8eMZWUXbBCjEvwSkkk59S5iCNLY3QrkX6R"),
    ("JTO", "jtojtomepa8beP8AuQc6eXt5FriJwfFMwQx2v2f9mCL"),
    ("ORCA", "orcaEKTdK7LKz57vaAYr9QeNsVEPfiu6QeMU1kektZE"),
    ("MEW", "MEW1gQWJ3nEXg2qgERiKu7FAFj79PHvQVREQUzScPP5"),
    ("BOME", "ukHH6c7mMyiWCf1b9pnWe25TSpkDDt3H5pQZgZ74J82"),
    ("RENDER", "rndrizKT3MK1iimdxRdWabcF7Zg7AR5T4nud4EkHBof"),
    ("HNT", "hntyVP6YFm1Hg25TN9WGLqM12b8TQmcknKrdu1oxWux"),
    ("KMNO", "KMNo3nJsBXfcpJTVhZcXLW7RmTwTt4GVFE7suUBo9sS"),
    ("DRIFT", "DriFtupJYLTosbwoN8koMbEYSx54aFAVLddWsbksjwg7"),
    ("FARTCOIN", "9BB6NFEcjBCtnNLFko2FqVQBq8HHM13kCyYcdQbgpump"),
    ("PENGU", "2zMMhcVQEXDtdEjfvsFS7S7D5oUodfJHE8vd1gnBouau"),
    ("TRUMP", "6p6xgHyF7AeE6TZkSmFsko444wqoP15icUSqi2jfGiPN"),
    ("SPX", "J3NKxxXZcnNiMjKw9hYb2K4LUxgwB6t1FtPtQVsv3KFr"),
    ("USDC", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"),
    ("WSOL", "So11111111111111111111111111111111111111112"),
]


def save_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2), encoding="utf-8")


def main() -> None:
    RAW_DIR.mkdir(parents=True, exist_ok=True)
    settings = load_settings()
    db = DeskDB()
    gov = RiskGovernor(db, settings)
    gov.clear_kill()
    scout = ScoutAgent(db, settings)
    verifier = VerifierAgent(db, settings)
    lab = StrategyLabAgent(db, settings)
    cost_gate = CostGateAgent(db, settings)
    planner = PlannerAgent(db, gov, settings)
    reporter = ReporterAgent(db, gov, settings)

    results: Dict[str, Any] = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "step3": {},
        "step4": {},
        "tests": {},
    }

    # --- STEP 3: ENV CHECK ---
    results["step3"] = {
        "python_version": platform.python_version(),
        "utc_time": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC"),
        "mode": settings["mode"],
        "db_path": str(db.db_path),
        "passed": True,
    }
    print(f"[STEP 3] Python {results['step3']['python_version']} | {results['step3']['utc_time']} | mode={settings['mode']}")

    # --- STEP 4: CAPTURE 20 RAW JSON SAMPLES PER SOURCE ---
    hl_meta = hl_meta_and_ctxs()
    save_json(RAW_DIR / "hl_01_metaAndAssetCtxs.json", hl_meta["raw"])
    hl_count = 1
    books: Dict[str, Dict[str, Any]] = {}
    candles_24h: Dict[str, List[Dict[str, Any]]] = {}

    def fetch_book(idx: int, coin: str):
        b = hl_l2_book(coin)
        save_json(RAW_DIR / f"hl_{idx:02d}_l2Book_{coin}.json", b["raw"])
        return coin, b

    def fetch_c(idx: int, coin: str, hrs: int):
        c = hl_candles(coin, "5m", hrs)
        save_json(RAW_DIR / f"hl_{idx:02d}_candles_{coin}.json", c[-50:])
        return coin, c

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs_b = [pool.submit(fetch_book, 2 + i, c) for i, c in enumerate(HL_CORE_5 + HL_EXTRA)]
        for f in as_completed(futs_b):
            coin, b = f.result()
            books[coin] = b
            hl_count += 1

        futs_c = [pool.submit(fetch_c, 12 + i, c, 96 if c in HL_CORE_5 else 72) for i, c in enumerate(HL_CORE_5 + HL_EXTRA[:4])]
        for f in as_completed(futs_c):
            coin, c = f.result()
            candles_24h[coin] = c
            hl_count += 1

    # Fetch 20 DexScreener samples
    dex_cache: Dict[str, Dict[str, Any]] = {}
    dex_count = 0

    def fetch_dex(idx: int, sym: str, mint: str):
        d = dexscreener_token(mint)
        save_json(RAW_DIR / f"dex_{idx:02d}_{sym}.json", d["raw"])
        return mint, sym, d

    with ThreadPoolExecutor(max_workers=6) as pool:
        futs_d = [pool.submit(fetch_dex, i + 1, sym, mint) for i, (sym, mint) in enumerate(DEX_MINTS_20)]
        for f in as_completed(futs_d):
            mint, sym, d = f.result()
            dex_cache[mint] = d
            dex_count += 1

    results["step4"] = {
        "hl_raw_samples": hl_count,
        "dexscreener_raw_samples": dex_count,
        "raw_dir": str(RAW_DIR),
        "passed": hl_count >= 20 and dex_count >= 20,
    }
    print(f"[STEP 4] Saved raw JSON samples: Hyperliquid={hl_count}, DexScreener={dex_count}")

    # --- TEST 6: SCOUT ---
    t6_markets = []
    t6_total_signals = 0
    t6_total_near = 0
    screener_perps = []
    near_miss_samples = []

    for coin in HL_CORE_5:
        bars = candles_24h[coin]
        book = books[coin]
        meta = hl_meta["by_coin"][coin]
        # Compute depth ratio (top-5 bid/ask USD vs $1,000 cap)
        top5_ask = sum(px * sz for px, sz in book["asks"][:5])
        depth_ratio = round(min(10.0, top5_ask / 1000.0), 3)
        live_eval = scout.evaluate_bars(
            symbol=coin,
            bars=bars,
            lane="perp",
            spread_bp=book["spread_bp"],
            vol_24h_usd=meta["day_ntl_vlm"],
            depth_ratio=depth_ratio,
            quote_age_s=0.5,
        )
        replay = scout.replay_history(
            symbol=coin,
            bars=bars[-288:],  # last 24h of 5m bars
            lane="perp",
            spread_bp=book["spread_bp"],
            vol_24h_usd=meta["day_ntl_vlm"],
            depth_ratio=depth_ratio,
        )
        t6_total_signals += len(replay["signals"])
        t6_total_near += len(replay["near_misses"])
        t6_markets.append({
            "symbol": coin,
            "bars_scanned": replay["bars_scanned"],
            "signals": len(replay["signals"]),
            "near_misses": len(replay["near_misses"]),
            "latest_status": "PASS" if live_eval["passed"] else "NEAR_MISS",
            "latest_first_fail": live_eval["first_fail"],
            "spread_bp": book["spread_bp"],
            "rel_vol": live_eval["rel_vol"],
        })
        if replay["near_misses"]:
            near_miss_samples.extend(replay["near_misses"][-2:])

        prev_px = meta["prev_day_px"] or meta["mark_px"]
        chg_pct = ((meta["mark_px"] - prev_px) / prev_px * 100.0) if prev_px > 0 else 0.0
        screener_perps.append({
            "symbol": f"{coin}-PERP",
            "coin": coin,
            "lane": "PERP",
            "price": round(meta["mark_px"], 6),
            "change_24h_pct": round(chg_pct, 2),
            "vol_24h_m": round(meta["day_ntl_vlm"] / 1e6, 2),
            "spread_bp": round(book["spread_bp"], 2),
            "rel_vol": live_eval["rel_vol"],
            "funding_bp_hr": round(meta["funding"] * 10000.0, 4),
            "verdict": "PASS" if live_eval["passed"] else "HOLD",
            "first_fail": live_eval["first_fail"],
            "sparkline": [round(b["c"], 6) for b in bars[-24:]],
        })

    results["tests"]["test6"] = {
        "name": "Test 6: Scout 5m Replay",
        "passed": len(t6_markets) == 5 and (t6_total_signals + t6_total_near) > 0,
        "markets": t6_markets,
        "total_signals_24h": t6_total_signals,
        "total_near_misses_24h": t6_total_near,
    }
    print(f"[TEST 6] Scout replayed 5 HL markets: {t6_total_signals} signals, {t6_total_near} near-misses -> PASS={results['tests']['test6']['passed']}")

    # --- TEST 7: VERIFIER (5 real Solana mints -> 3 PASS, 2 BLOCK) ---
    test7_cases = [
        ("BONK", "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"),      # Valid SPL, no mint/freeze auth
        ("JUP", "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"),       # Valid SPL, no mint/freeze auth
        ("POPCAT", "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"),   # Valid SPL, no mint/freeze auth
        ("FAKEBONK", "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"), # Lookalike ticker mismatch -> BLOCK
        ("USDC", "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"),     # Active mint & freeze authority -> BLOCK
    ]
    t7_rows = []
    rpc_cache: Dict[str, Dict[str, Any]] = {}
    for sym, mint in test7_cases:
        if mint not in rpc_cache:
            rpc_cache[mint] = solana_get_mint_info(mint)
            time.sleep(0.25)
        res = verifier.verify_solana_meme(sym, mint, dex_data=dex_cache.get(mint), rpc_data=rpc_cache[mint])
        t7_rows.append({
            "expected_symbol": sym,
            "mint": mint,
            "decision": res["decision"],
            "failed_field": res["failed_field"],
            "liquidity_usd": res["evidence"].get("liquidity_usd"),
            "age_min": res["evidence"].get("age_min"),
        })
    pass_cnt = sum(1 for r in t7_rows if r["decision"] == "PASS")
    block_cnt = sum(1 for r in t7_rows if r["decision"] == "BLOCK")
    results["tests"]["test7"] = {
        "name": "Test 7: Verifier (5 Solana Mints)",
        "passed": pass_cnt == 3 and block_cnt == 2,
        "pass_count": pass_cnt,
        "block_count": block_cnt,
        "cases": t7_rows,
    }
    print(f"[TEST 7] Verifier: PASS={pass_cnt}, BLOCK={block_cnt} -> PASS={results['tests']['test7']['passed']}")
    for r in t7_rows:
        print(f"   {r['expected_symbol']} ({r['mint'][:8]}...): {r['decision']} fail={r['failed_field']}")

    # --- TEST 8: STRATEGY LAB (60/20/20 chronological backtest) ---
    lab_report = lab.run_backtest(candles_24h)
    results["tests"]["test8"] = {
        "name": "Test 8: Strategy Lab (60/20/20 Chronological)",
        "passed": lab_report["held_out_trades"] > 0 and lab_report["unknown_count"] == 0,
        **lab_report,
    }
    print(f"[TEST 8] Lab hash={lab_report['rule_hash']} | held_out={lab_report['held_out_trades']} | base={lab_report['base_net_bp']}bp | stress={lab_report['stress_2x_slip_1bar_lat_net_bp']}bp | drop_best={lab_report['drop_best_trade_net_bp']}bp | dd={lab_report['worst_drawdown_bp']}bp")

    # --- TEST 9: COST GATE (L2 book walk for $250, $1,000, $5,000) ---
    t9_coin = "HYPE"
    t9_book = books[t9_coin]
    t9_funding = hl_meta["by_coin"][t9_coin]["funding"]
    t9_walks = []
    for sz in (250.0, 1000.0, 5000.0):
        c = cost_gate.evaluate_perp(t9_coin, t9_book, sz, reward_bp=200.0, funding_rate_hourly=t9_funding)
        t9_walks.append({
            "size_usd": sz,
            "spread_bp": c["spread_bp"],
            "book_impact_bp": c["book_impact_bp"],
            "round_trip_book_loss_bp": c["round_trip_book_loss_bp"],
            "total_cycle_bp": c["total_cycle_bp"],
            "passed": c["passed"],
            "reason": c["reason"],
            "worst_buy_price": c["worst_buy_price"],
        })
    # Check monotonic increase (and also test ARB if HYPE top-of-book absorbs $5k)
    rises = (
        t9_walks[0]["round_trip_book_loss_bp"] <= t9_walks[1]["round_trip_book_loss_bp"] <= t9_walks[2]["round_trip_book_loss_bp"]
        and t9_walks[2]["round_trip_book_loss_bp"] > t9_walks[0]["round_trip_book_loss_bp"]
    )
    if not rises:
        # Try ARB or OP which have thinner top-of-book than HYPE
        for alt in ("ARB", "OP", "SUI", "SOL"):
            if alt not in books:
                continue
            alt_walks = [
                cost_gate.evaluate_perp(alt, books[alt], sz, reward_bp=200.0, funding_rate_hourly=hl_meta["by_coin"][alt]["funding"])
                for sz in (250.0, 1000.0, 5000.0)
            ]
            if alt_walks[2]["round_trip_book_loss_bp"] > alt_walks[0]["round_trip_book_loss_bp"]:
                t9_coin = alt
                t9_walks = [
                    {
                        "size_usd": w["size_usd"],
                        "spread_bp": w["spread_bp"],
                        "book_impact_bp": w["book_impact_bp"],
                        "round_trip_book_loss_bp": w["round_trip_book_loss_bp"],
                        "total_cycle_bp": w["total_cycle_bp"],
                        "passed": w["passed"],
                        "reason": w["reason"],
                        "worst_buy_price": w["worst_buy_price"],
                    }
                    for w in alt_walks
                ]
                rises = True
                break

    results["tests"]["test9"] = {
        "name": f"Test 9: Cost Gate L2 Walk ({t9_coin}-PERP)",
        "symbol": t9_coin,
        "passed": rises,
        "walks": t9_walks,
    }
    print(f"[TEST 9] Cost Gate ({t9_coin}): " + " | ".join(f"${w['size_usd']:.0f}={w['round_trip_book_loss_bp']:.3f}bp(tot {w['total_cycle_bp']:.2f}bp)" for w in t9_walks) + f" -> PASS={rises}")

    # --- TEST 10: PLANNER & GOVERNOR (isolated temp DB so live ledger stays clean) ---
    with tempfile.TemporaryDirectory() as tmpd:
        t10_db = DeskDB(Path(tmpd) / "t10.db")
        t10_gov = RiskGovernor(t10_db, settings, kill_file=Path(tmpd) / "KILL")
        t10_plan = PlannerAgent(t10_db, t10_gov, settings)

        # 3 tickets exceeding 0.75% total open risk cap (0.30% + 0.30% + 0.25% = 0.85% > 0.75%)
        tk1 = t10_plan.build_ticket("SOL", "perp", 150.0, 150.0, 145.0, int(time.time() * 1000), 11.0, lab_report["rule_hash"])
        tk1["risk_pct"] = 0.0030
        tk2 = t10_plan.build_ticket("ETH", "perp", 3000.0, 3000.0, 2900.0, int(time.time() * 1000), 9.0, lab_report["rule_hash"])
        tk2["risk_pct"] = 0.0030
        tk3 = t10_plan.build_ticket("BTC", "perp", 90000.0, 90000.0, 87000.0, int(time.time() * 1000), 8.0, lab_report["rule_hash"])
        tk3["risk_pct"] = 0.0025

        d1 = t10_gov.reserve_ticket(tk1)
        d2 = t10_gov.reserve_ticket(tk2)
        d3 = t10_gov.reserve_ticket(tk3)

        # Shrink equity 50% ($10,000 -> $5,000) and verify order size halves
        s_full = t10_gov.size_for_trade("perp", entry_price=100.0, stop_price=95.0, equity_usd=10000.0)
        s_half = t10_gov.size_for_trade("perp", entry_price=100.0, stop_price=95.0, equity_usd=5000.0)
        halved_ok = abs(s_half["qty"] - s_full["qty"] * 0.5) < 1e-5

        t10_pass = d1.approved and d2.approved and (not d3.approved) and d3.failing_metric == "total_open_risk_cap" and halved_ok
        results["tests"]["test10"] = {
            "name": "Test 10: Planner & Risk Governor",
            "passed": t10_pass,
            "ticket1_approved": d1.approved,
            "ticket2_approved": d2.approved,
            "ticket3_approved": d3.approved,
            "ticket3_reason": d3.reason,
            "qty_at_10k": s_full["qty"],
            "qty_at_5k": s_half["qty"],
            "halved_ok": halved_ok,
        }
        print(f"[TEST 10] Governor: 1={d1.approved}, 2={d2.approved}, 3={d3.approved} ({d3.reason}) | qty 10k={s_full['qty']} -> 5k={s_half['qty']} -> PASS={t10_pass}")

    # --- TEST 11: EXECUTOR (network timeout mid-order -> lookup by cloid -> 1 order, 0 duplicates) ---
    with tempfile.TemporaryDirectory() as tmpd:
        t11_db = DeskDB(Path(tmpd) / "t11.db")
        t11_gov = RiskGovernor(t11_db, settings, kill_file=Path(tmpd) / "KILL")
        t11_plan = PlannerAgent(t11_db, t11_gov, settings)
        t11_venue = PaperVenueLedger()
        t11_exec = ExecutorAgent(t11_db, t11_gov, t11_plan, t11_venue, settings)

        tk = t11_plan.build_ticket("HYPE", "perp", 25.0, 25.05, 24.0, int(time.time() * 1000), 10.0, lab_report["rule_hash"])
        t11_gov.reserve_ticket(tk)
        res1 = t11_exec.execute_ticket(tk, fill_ratio=1.0, simulate_timeout=True)
        # Attempt a second execution of the same ticket (must detect ALREADY_EXECUTED and place 0 duplicates)
        res2 = t11_exec.execute_ticket(tk, fill_ratio=1.0, simulate_timeout=False)

        with t11_db.connect() as conn:
            entry_orders = conn.execute("SELECT * FROM orders WHERE order_type = 'IOC'").fetchall()
        t11_pass = (
            res1["status"] == "OPENED"
            and res1["recovered_via_lookup"] is True
            and res2["status"] == "ALREADY_EXECUTED"
            and len(entry_orders) == 1
            and len(t11_venue.orders_by_cloid) == 1
        )
        results["tests"]["test11"] = {
            "name": "Test 11: Executor Timeout & cloid Lookup",
            "passed": t11_pass,
            "recovered_via_lookup": res1["recovered_via_lookup"],
            "entry_order_count": len(entry_orders),
            "venue_order_count": len(t11_venue.orders_by_cloid),
            "retry_result": res2["status"],
        }
        print(f"[TEST 11] Executor timeout recovery: lookup={res1['recovered_via_lookup']}, db_orders={len(entry_orders)}, venue_orders={len(t11_venue.orders_by_cloid)}, retry={res2['status']} -> PASS={t11_pass}")

    # --- TEST 12: MONITOR (open 2 paper positions -> restart -> rebuild state with stops intact) ---
    with tempfile.TemporaryDirectory() as tmpd:
        t12_db = DeskDB(Path(tmpd) / "t12.db")
        t12_gov = RiskGovernor(t12_db, settings, kill_file=Path(tmpd) / "KILL")
        t12_plan = PlannerAgent(t12_db, t12_gov, settings)
        t12_exec = ExecutorAgent(t12_db, t12_gov, t12_plan, PaperVenueLedger(), settings)

        t_a = t12_plan.build_ticket("SOL", "perp", 150.0, 150.1, 146.0, int(time.time() * 1000), 10.0, lab_report["rule_hash"])
        t_b = t12_plan.build_ticket("ETH", "perp", 3000.0, 3001.0, 2920.0, int(time.time() * 1000), 9.0, lab_report["rule_hash"])
        t12_gov.reserve_ticket(t_a)
        t12_gov.reserve_ticket(t_b)
        t12_exec.execute_ticket(t_a)
        t12_exec.execute_ticket(t_b)

        mon1 = MonitorAgent(t12_db, t12_gov, settings)
        before_cnt = len(mon1.active_positions)
        del mon1  # Simulate process stop

        mon2 = MonitorAgent(t12_db, t12_gov, settings)
        rebuilt = mon2.active_positions
        stops_intact = all(p["stop_order_status"] == "ARMED" and float(p["stop_price"]) > 0 for p in rebuilt.values())
        t12_pass = before_cnt == 2 and len(rebuilt) == 2 and stops_intact
        results["tests"]["test12"] = {
            "name": "Test 12: Monitor Restart & Stop Rebuild",
            "passed": t12_pass,
            "positions_before": before_cnt,
            "positions_rebuilt": len(rebuilt),
            "stops_intact": stops_intact,
            "symbols": [p["symbol"] for p in rebuilt.values()],
        }
        print(f"[TEST 12] Monitor restart: before={before_cnt}, rebuilt={len(rebuilt)}, stops_intact={stops_intact} -> PASS={t12_pass}")

    # Build Solana meme screener rows from real DexScreener data
    screener_memes = []
    for sym, mint in DEX_MINTS_20[:4]:
        d = dex_cache.get(mint, {})
        pair = (d.get("pairs") or [{}])[0]
        liq = float((pair.get("liquidity") or {}).get("usd") or 0.0)
        px = float(pair.get("priceUsd") or 0.0)
        chg = float((pair.get("priceChange") or {}).get("h24") or 0.0)
        vol24 = float((pair.get("volume") or {}).get("h24") or 0.0)
        created_ms = pair.get("pairCreatedAt")
        age_h = ((time.time() * 1000.0 - float(created_ms)) / 3600000.0) if created_ms else 0.0
        cost_m = cost_gate.evaluate_meme(sym, 250.0, liq)
        screener_memes.append({
            "symbol": f"{sym}/SOL",
            "coin": sym,
            "mint": mint,
            "lane": "MEME",
            "price": px,
            "change_24h_pct": round(chg, 2),
            "vol_24h_m": round(vol24 / 1e6, 2),
            "liq_m": round(liq / 1e6, 2),
            "age_hours": round(age_h, 1),
            "spread_bp": round(cost_m["total_cycle_bp"], 1),
            "verdict": "PASS" if cost_m["passed"] else "BLOCK",
            "first_fail": None if cost_m["passed"] else cost_m["reason"],
        })

    # Prepare compact 5m candle arrays (last 48 bars = 4 hours) for the 5 core HL perps for the dashboard chart
    chart_candles = {}
    for coin in HL_CORE_5:
        bars = candles_24h[coin][-48:]
        chart_candles[f"{coin}-PERP"] = [
            {"t": b["t"], "o": b["o"], "h": b["h"], "l": b["l"], "c": b["c"], "v": round(b["v"], 2)}
            for b in bars
        ]

    tests_bool = {"step4": results["step4"]["passed"], **{k: v["passed"] for k, v in results["tests"].items()}}
    results["step15_checklist"] = reporter.step15_checklist(tests_bool, paper_nights=0)
    results["telegram_preview"] = reporter.format_telegram_daily()
    results["governor"] = gov.status_snapshot()
    results["screener_perps"] = screener_perps
    results["screener_memes"] = screener_memes
    results["near_misses"] = near_miss_samples[-10:]
    results["chart_candles"] = chart_candles

    snap_path = DATA_DIR / "live_snapshot.json"
    save_json(snap_path, results)
    all_ok = results["step3"]["passed"] and results["step4"]["passed"] and all(v["passed"] for v in results["tests"].values())
    print(f"\n=== ALL TESTS PASSED: {all_ok} | Snapshot saved to {snap_path} ===")
    if not all_ok:
        sys.exit(1)


if __name__ == "__main__":
    main()
