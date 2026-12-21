#!/usr/bin/env python3
"""Read-only LIVE preflight check for /workspace/desk/.
Verifies Hyperliquid balance + API agent registration/expiry, Solana keypair match + SOL/USDC balances,
Helius RPC slot, Jupiter quote reachability, RugCheck reachability, Telegram bot readiness, SQLite integrity,
and confirms settings.yaml remains safely locked in PAPER mode. Never places any order or modifies desk.db.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

import requests

DESK_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DESK_DIR))

from db import DEFAULT_DB_PATH, load_settings
from feeds import (
    SOLANA_RPC_URL,
    USDC_MINT,
    check_clock_drift_s,
    hl_clearinghouse_state,
    hl_extra_agents,
    jupiter_quote,
    rugcheck_report,
    solana_get_slot,
    solana_sol_balance,
    solana_usdc_balance,
)
from agents.executor import (
    MIN_SOL_GAS_RESERVE,
    load_solana_keypair,
    validate_hl_private_key_env,
)

WSOL_MINT = "So11111111111111111111111111111111111111112"
BONK_MINT = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"


def run_preflight() -> Dict[str, Any]:
    settings = load_settings()
    hl_addr = str(settings.get("hl_address") or "").strip()
    sol_addr = str(settings.get("solana_hot_wallet_address") or "").strip()
    checks: List[Dict[str, Any]] = []

    def add(name: str, status: str, detail: str, data: Any = None) -> None:
        checks.append({"name": name, "status": status, "detail": detail, "data": data})

    # 1. Mode lock check
    mode = str(settings.get("mode") or "PAPER")
    live_confirmed = bool(settings.get("live_confirmed") is True)
    env_armed = os.environ.get("DESK_LIVE_ARMED") == "1"
    add(
        "mode_lock",
        "PASS" if (mode == "PAPER" and not live_confirmed and not env_armed) else "WARN",
        f"settings.yaml mode={mode}, live_confirmed={live_confirmed}, DESK_LIVE_ARMED={env_armed}",
        {"mode": mode, "live_confirmed": live_confirmed, "env_armed": env_armed},
    )

    # 2. Live Python dependencies
    missing_pkgs = []
    for pkg in ("eth_account", "hyperliquid", "solders", "base58", "requests"):
        try:
            __import__(pkg)
        except Exception:
            missing_pkgs.append(pkg)
    add(
        "python_live_deps",
        "PASS" if not missing_pkgs else "FAIL",
        "All live signing packages installed" if not missing_pkgs else f"Missing: {missing_pkgs}",
        {"missing": missing_pkgs},
    )

    # 3. Clock drift
    drift_s = check_clock_drift_s()
    add(
        "clock_drift",
        "PASS" if drift_s <= 2.0 else "FAIL",
        f"Clock drift vs Hyperliquid = {drift_s:.3f}s (limit <= 2.0s)",
        {"drift_s": drift_s},
    )

    # 4. Hyperliquid Perps clearinghouseState + Spot/Unified spotClearinghouseState (read-only)
    try:
        from feeds import hl_post
        hl_cs = hl_clearinghouse_state(hl_addr)
        eq = hl_cs["account_value_usd"]
        wd = hl_cs["withdrawable_usd"]
        n_pos = len(hl_cs["positions"])
        spot_usdc = 0.0
        spot_hold = 0.0
        spot_err = ""
        try:
            spot = hl_post({"type": "spotClearinghouseState", "user": hl_addr}, timeout=12.0)
            for b in (spot.get("balances") or []):
                if str(b.get("coin")) == "USDC":
                    spot_usdc = float(b.get("total") or 0.0)
                    spot_hold = float(b.get("hold") or 0.0)
        except Exception as sexc:
            spot_err = f" | spot error: {sexc}"
        total = eq + spot_usdc
        avail = wd + max(spot_usdc - spot_hold, 0.0)
        add(
            "hyperliquid_balance",
            "PASS" if total > 0.0 else "NEEDS_TOPUP",
            f"hl_address={hl_addr} | Unified Margin USDC total=${total:,.2f} (perps=${eq:,.2f} + spot=${spot_usdc:,.2f}) | available=${avail:,.2f} | openPositions={n_pos}{spot_err}",
            {"hl_address": hl_addr, "account_value_usd": eq, "withdrawable_usd": wd, "spot_usdc": spot_usdc,
             "spot_usdc_hold": spot_hold, "total_usdc": total, "available_usdc": avail, "open_positions": n_pos},
        )
    except Exception as exc:
        add("hyperliquid_balance", "FAIL", f"clearinghouseState error: {exc}")

    # 5. Hyperliquid API wallet key validation + extraAgents check (never prints secret!)
    hl_key_info = validate_hl_private_key_env()
    derived_hl_agent = hl_key_info.get("address")
    # If key has a stray trailing non-hex char, note derived address from first 64 hex chars for diagnostics only
    if not hl_key_info["ok"] and hl_key_info.get("present"):
        raw_s = os.environ.get("HL_API_WALLET_PRIVATE_KEY", "").strip()
        body = raw_s[2:] if raw_s.lower().startswith("0x") else raw_s
        if len(body) > 64 and all(c in "0123456789abcdefABCDEF" for c in body[:64]):
            from eth_account import Account
            derived_hl_agent = Account.from_key("0x" + body[:64]).address
            hl_key_info["derived_address_from_first64"] = derived_hl_agent

    try:
        agents = hl_extra_agents(hl_addr)
        matched = [a for a in agents if derived_hl_agent and a["address"].lower() == derived_hl_agent.lower()]
        if not hl_key_info["ok"]:
            add(
                "hyperliquid_api_agent",
                "FAIL",
                f"Key format invalid ({hl_key_info['error']}); extraAgents on Hyperliquid={len(agents)}"
                + (f"; first64 derives {derived_hl_agent}" if derived_hl_agent else ""),
                {"key_check": hl_key_info, "extra_agents": agents, "matched": False},
            )
        elif not matched:
            add(
                "hyperliquid_api_agent",
                "NEEDS_ACTIVATION",
                f"Key valid (agent={derived_hl_agent}) but NOT registered in Hyperliquid extraAgents ({len(agents)} agents on {hl_addr})",
                {"agent_address": derived_hl_agent, "extra_agents": agents, "matched": False},
            )
        else:
            m0 = matched[0]
            add(
                "hyperliquid_api_agent",
                "PASS" if m0["is_active"] else "FAIL",
                f"Agent {derived_hl_agent} registered (name={m0.get('name')}, validUntil={m0.get('valid_until_utc')}, active={m0['is_active']})",
                {"agent_address": derived_hl_agent, "matched_agent": m0},
            )
    except Exception as exc:
        add("hyperliquid_api_agent", "FAIL", f"extraAgents check error: {exc}")

    # 6. Solana keypair match (never prints secret!)
    try:
        kp = load_solana_keypair(expected_pubkey=sol_addr)
        pub = str(kp.pubkey())
        add(
            "solana_keypair",
            "PASS",
            f"Derived pubkey matches configured solana_hot_wallet_address ({pub})",
            {"pubkey": pub, "matches_configured": True},
        )
    except Exception as exc:
        add("solana_keypair", "FAIL", f"Solana keypair check failed: {exc}")

    # 7. Helius RPC slot + Solana live SOL & USDC balances
    try:
        t0 = time.time()
        slot = solana_get_slot()
        lat_ms = round((time.time() - t0) * 1000.0, 1)
        sol_bal = solana_sol_balance(sol_addr)
        usdc_bal = solana_usdc_balance(sol_addr)
        using_helius = "helius" in SOLANA_RPC_URL.lower()
        add(
            "helius_rpc",
            "PASS" if using_helius else "WARN",
            f"RPC OK (helius={using_helius}, slot={slot}, latency={lat_ms}ms)",
            {"helius": using_helius, "slot": slot, "latency_ms": lat_ms},
        )
        add(
            "solana_balance",
            "PASS" if sol_bal >= MIN_SOL_GAS_RESERVE else "NEEDS_TOPUP",
            f"wallet={sol_addr} | SOL={sol_bal:.9f} (min gas {MIN_SOL_GAS_RESERVE} SOL) | USDC=${usdc_bal:,.2f}",
            {"wallet": sol_addr, "sol": sol_bal, "usdc": usdc_bal, "gas_reserve_ok": sol_bal >= MIN_SOL_GAS_RESERVE},
        )
    except Exception as exc:
        add("helius_rpc", "FAIL", f"Solana RPC error: {exc}")

    # 8. Jupiter Quote API reachability (read-only $10 USDC -> WSOL quote)
    try:
        q = jupiter_quote(USDC_MINT, WSOL_MINT, 10_000_000, slippage_bps=50)
        if q and int(q.get("outAmount") or 0) > 0:
            add(
                "jupiter_quote_api",
                "PASS",
                f"Jupiter Quote API reachable (10 USDC -> {int(q['outAmount'])/1e9:.6f} SOL)",
                {"out_lamports": int(q["outAmount"])},
            )
        else:
            add("jupiter_quote_api", "FAIL", "Jupiter returned empty quote")
    except Exception as exc:
        add("jupiter_quote_api", "FAIL", f"Jupiter quote error: {exc}")

    # 9. RugCheck API reachability (read-only BONK check)
    try:
        rc = rugcheck_report(BONK_MINT)
        add(
            "rugcheck_api",
            "PASS" if rc.get("found") else "FAIL",
            f"RugCheck reachable (BONK found={rc.get('found')}, rugged={rc.get('rugged')}, top10={rc.get('top10_pct')}%)",
            {"found": rc.get("found"), "rugged": rc.get("rugged"), "top10_pct": rc.get("top10_pct")},
        )
    except Exception as exc:
        add("rugcheck_api", "FAIL", f"RugCheck error: {exc}")

    # 10. Telegram Bot readiness + SQLite integrity (read-only URI)
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    saved_chat_id = None
    try:
        conn = sqlite3.connect(f"file:{DEFAULT_DB_PATH}?mode=ro", uri=True)
        integ = conn.execute("PRAGMA integrity_check").fetchone()[0]
        row_cid = conn.execute("SELECT value FROM meta WHERE key='telegram_chat_id'").fetchone()
        saved_chat_id = row_cid[0] if row_cid else None
        open_pos = conn.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN'").fetchone()[0]
        cycles = conn.execute("SELECT value FROM meta WHERE key='scan_cycles_completed'").fetchone()
        conn.close()
        add(
            "sqlite_integrity",
            "PASS" if integ == "ok" else "FAIL",
            f"desk.db integrity={integ} | open_positions={open_pos} | scan_cycles={cycles[0] if cycles else 0} | chat_id={saved_chat_id}",
            {"integrity": integ, "open_positions": open_pos, "telegram_chat_id": saved_chat_id},
        )
    except Exception as exc:
        add("sqlite_integrity", "FAIL", f"SQLite check error: {exc}")

    if tok:
        try:
            r_me = requests.get(f"https://api.telegram.org/bot{tok}/getMe", timeout=8).json()
            r_wh = requests.get(f"https://api.telegram.org/bot{tok}/getWebhookInfo", timeout=8).json()
            ok_me = bool(r_me.get("ok"))
            uname = (r_me.get("result") or {}).get("username")
            wh_url = (r_wh.get("result") or {}).get("url") or ""
            add(
                "telegram_bot",
                "PASS" if (ok_me and not wh_url and saved_chat_id) else "WARN",
                f"Bot @{uname} OK | webhook_clear={not wh_url} | saved_chat_id={saved_chat_id} | polled by run.py every 30s",
                {"username": uname, "webhook_clear": not wh_url, "saved_chat_id": saved_chat_id},
            )
        except Exception as exc:
            add("telegram_bot", "FAIL", f"Telegram getMe error: {exc}")
    else:
        add("telegram_bot", "FAIL", "TELEGRAM_BOT_TOKEN not set")

    live_ready = all(c["status"] == "PASS" for c in checks if c["name"] != "mode_lock")
    return {
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "mode": mode,
        "live_ready": live_ready,
        "checks": checks,
    }


def main() -> None:
    report = run_preflight()
    print("=== GROKSON DESK // READ-ONLY LIVE PREFLIGHT ===")
    print(f"Timestamp (UTC): {report['timestamp_utc']} | Mode: {report['mode']} | LIVE READY: {report['live_ready']}")
    print("-" * 78)
    for c in report["checks"]:
        print(f"[{c['status']:<16}] {c['name']:<24} {c['detail']}")
    print("-" * 78)
    if "--json" in sys.argv:
        print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
