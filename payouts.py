"""Guarded profit payout / sweep module (Solana live sweep + PAPER simulation + Hyperliquid tracker).

Security invariants:
- Destination address is NEVER accepted from HTTP/HUD payloads.
- Live Solana destination MUST come exclusively from env var PAYOUT_SOLANA_ADDRESS (valid base58 pubkey).
- Live Solana sweeps require mode == LIVE AND DESK_LIVE_ARMED == "1" AND exact confirm == "PAYOUT".
- Reserve floor (PAYOUT_SOL_RESERVE_SOL + 0.005 SOL fee buffer) is strictly enforced.
- Never prints or logs private keys, API keys, RPC URLs with keys, or bot tokens.
"""
from __future__ import annotations

import base64
import json
import math
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

from db import DeskDB, _env_value, get_recent_payouts, get_total_swept_usd, record_payout

HL_WITHDRAW_URL = "https://app.hyperliquid.xyz"
HL_TRADE_ONLY_NOTE = "HL API wallet is trade-only; withdraw profits on app.hyperliquid.xyz with your main wallet"
SOL_FEE_BUFFER = 0.005
LAMPORTS_PER_SOL = 1_000_000_000

_SOL_BAL_LOCK = threading.Lock()
_SOL_BAL_CACHE: Dict[str, Any] = {"balance": None, "updated_at": 0.0, "address": ""}
_SOL_BAL_TTL_S = 60.0


def _float_env(name: str, default: float) -> float:
    raw = _env_value(name)
    if not raw:
        return float(default)
    try:
        v = float(raw)
        return v if math.isfinite(v) and v >= 0.0 else float(default)
    except (TypeError, ValueError):
        return float(default)


def validate_solana_pubkey(address: str) -> Optional[str]:
    """Validate a base58 Solana public key using solders. Returns canonical string or None."""
    addr = (address or "").strip()
    if not addr:
        return None
    try:
        from solders.pubkey import Pubkey
        pk = Pubkey.from_string(addr)
        return str(pk)
    except Exception:
        return None


def mask_address(address: str) -> str:
    """Return a masked display form like Ab12…Xy89, or NOT SET."""
    addr = (address or "").strip()
    if not addr:
        return "NOT SET"
    if len(addr) <= 10:
        return addr[:2] + "…" + addr[-2:]
    return f"{addr[:4]}…{addr[-4:]}"


def _resolve_solana_rpc_url() -> str:
    explicit = _env_value("SOLANA_RPC_URL")
    if explicit:
        return explicit
    helius = _env_value("HELIUS_API_KEY")
    if helius:
        return f"https://mainnet.helius-rpc.com/?api-key={helius}"
    return "https://api.mainnet-beta.solana.com"


def _load_solana_keypair():
    """Load hot wallet Keypair from SOLANA_HOT_WALLET_PRIVATE_KEY (base58 or JSON byte array)."""
    from solders.keypair import Keypair

    raw = _env_value("SOLANA_HOT_WALLET_PRIVATE_KEY")
    if not raw:
        raise ValueError("SOLANA_HOT_WALLET_PRIVATE_KEY is not configured in environment")
    if raw.startswith("["):
        arr = json.loads(raw)
        if not isinstance(arr, list) or len(arr) not in (32, 64):
            raise ValueError("Invalid Solana keypair JSON length")
        return Keypair.from_bytes(bytes(int(x) for x in arr))
    return Keypair.from_base58_string(raw)


def _rpc_post(method: str, params: List[Any], timeout: float = 8.0) -> Dict[str, Any]:
    url = _resolve_solana_rpc_url()
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    resp = requests.post(url, json=payload, timeout=(min(3.0, timeout), timeout))
    if resp.status_code != 200:
        raise RuntimeError(f"Solana RPC HTTP {resp.status_code}")
    data = resp.json()
    if "error" in data and data["error"]:
        err = data["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise RuntimeError(f"Solana RPC error: {str(msg)[:120]}")
    return data


def fetch_solana_balance_sol(address: str, *, use_cache: bool = True) -> Optional[float]:
    """Fetch SOL balance for address with optional 60s TTL cache. Never logs RPC URL."""
    valid = validate_solana_pubkey(address)
    if not valid:
        return None
    now = time.time()
    if use_cache:
        with _SOL_BAL_LOCK:
            if (
                _SOL_BAL_CACHE["address"] == valid
                and _SOL_BAL_CACHE["balance"] is not None
                and (now - float(_SOL_BAL_CACHE["updated_at"])) < _SOL_BAL_TTL_S
            ):
                return float(_SOL_BAL_CACHE["balance"])
    try:
        data = _rpc_post("getBalance", [valid, {"commitment": "confirmed"}], timeout=6.0)
        lamports = int((data.get("result") or {}).get("value", 0))
        sol = lamports / LAMPORTS_PER_SOL
        with _SOL_BAL_LOCK:
            _SOL_BAL_CACHE["address"] = valid
            _SOL_BAL_CACHE["balance"] = sol
            _SOL_BAL_CACHE["updated_at"] = time.time()
        return sol
    except Exception:
        return None


def send_telegram_alert(db_or_conn: Any, text: str) -> bool:
    """Best-effort Telegram alert using TELEGRAM_BOT_TOKEN + saved/env TELEGRAM_CHAT_ID. Never logs token."""
    token = _env_value("TELEGRAM_BOT_TOKEN")
    if not token:
        return False
    chat_id = ""
    try:
        if isinstance(db_or_conn, DeskDB):
            chat_id = db_or_conn.get_meta("telegram_chat_id") or ""
        elif isinstance(db_or_conn, sqlite3.Connection):
            row = db_or_conn.execute("SELECT value FROM meta WHERE key = 'telegram_chat_id'").fetchone()
            chat_id = str(row["value"]) if row else ""
    except Exception:
        chat_id = ""
    if not chat_id:
        chat_id = _env_value("TELEGRAM_CHAT_ID")
    if not chat_id:
        return False
    try:
        resp = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text},
            timeout=(3.0, 6.0),
        )
        return resp.status_code == 200 and bool(resp.json().get("ok"))
    except Exception:
        return False


def _read_meta_map(conn: sqlite3.Connection) -> Dict[str, str]:
    try:
        rows = conn.execute("SELECT key, value FROM meta").fetchall()
        return {str(r["key"]): str(r["value"]) for r in rows}
    except Exception:
        return {}


def get_payout_status(
    conn: sqlite3.Connection,
    settings: Dict[str, Any],
    *,
    fetch_live_balance: bool = False,
) -> Dict[str, Any]:
    """Return structured payout & sweep status for HUD /api/state (non-blocking by default)."""
    mode = str(settings.get("mode", "PAPER")).upper()
    meta = _read_meta_map(conn)

    raw_dest = _env_value("PAYOUT_SOLANA_ADDRESS")
    valid_dest = validate_solana_pubkey(raw_dest)
    dest_configured = valid_dest is not None
    dest_masked = mask_address(valid_dest) if valid_dest else "NOT SET"

    sol_reserve = _float_env("PAYOUT_SOL_RESERVE_SOL", 1.0)
    min_sol = _float_env("PAYOUT_MIN_SOL", 0.05)
    paper_base = _float_env("PAYOUT_PAPER_BASE_USD", float(settings.get("paper_equity", 10000.0)))
    hl_base = _float_env("PAYOUT_HL_BASE_USD", 111.51)

    paper_equity = float(meta.get("paper_equity", str(paper_base)) or paper_base)
    paper_swept = round(get_total_swept_usd(conn, mode="PAPER"), 2)
    paper_available = round(max(0.0, paper_equity - paper_base - paper_swept), 2)

    hot_addr = validate_solana_pubkey(
        str(settings.get("solana_hot_wallet_address") or _env_value("SOLANA_HOT_WALLET_ADDRESS"))
    )
    live_sol_balance: Optional[float] = None
    live_sweepable_sol: Optional[float] = None

    if hot_addr:
        if fetch_live_balance:
            live_sol_balance = fetch_solana_balance_sol(hot_addr, use_cache=True)
        else:
            with _SOL_BAL_LOCK:
                if (
                    _SOL_BAL_CACHE["address"] == hot_addr
                    and _SOL_BAL_CACHE["balance"] is not None
                    and (time.time() - float(_SOL_BAL_CACHE["updated_at"])) < _SOL_BAL_TTL_S
                ):
                    live_sol_balance = float(_SOL_BAL_CACHE["balance"])

    if live_sol_balance is not None:
        live_sol_balance = round(live_sol_balance, 6)
        live_sweepable_sol = round(max(0.0, live_sol_balance - sol_reserve - SOL_FEE_BUFFER), 6)

    recent = get_recent_payouts(conn, limit=10)
    safe_recent: List[Dict[str, Any]] = []
    for row in recent:
        dest_val = str(row.get("destination") or "")
        if dest_val != "PAPER_PERSONAL_WALLET" and "…" not in dest_val and len(dest_val) > 12:
            dest_val = mask_address(dest_val)
        safe_recent.append({**row, "destination": dest_val})

    return {
        "mode": mode,
        "solana_destination_configured": dest_configured,
        "solana_destination_masked": dest_masked,
        "sol_reserve_sol": round(sol_reserve, 4),
        "min_sol": round(min_sol, 4),
        "fee_buffer_sol": SOL_FEE_BUFFER,
        "paper_equity": round(paper_equity, 2),
        "paper_base_usd": round(paper_base, 2),
        "paper_swept_usd": paper_swept,
        "paper_available_usd": paper_available,
        "live_sol_balance": live_sol_balance,
        "live_sweepable_sol": live_sweepable_sol,
        "hl_base_usd": round(hl_base, 2),
        "hl_trade_only_note": HL_TRADE_ONLY_NOTE,
        "hl_withdraw_url": HL_WITHDRAW_URL,
        "recent_payouts": safe_recent,
    }


def _send_native_sol_transfer(dest_pubkey_str: str, amount_sol: float) -> Tuple[str, str]:
    """Build, sign, and submit a native SOL SystemProgram.transfer. Returns (tx_sig, sender_pubkey)."""
    from solders.hash import Hash
    from solders.message import MessageV0
    from solders.pubkey import Pubkey
    from solders.system_program import TransferParams, transfer
    from solders.transaction import VersionedTransaction

    kp = _load_solana_keypair()
    sender = kp.pubkey()
    recipient = Pubkey.from_string(dest_pubkey_str)
    lamports = int(round(amount_sol * LAMPORTS_PER_SOL))
    if lamports <= 0:
        raise ValueError("Transfer amount must be positive")

    bh_resp = _rpc_post("getLatestBlockhash", [{"commitment": "confirmed"}], timeout=6.0)
    bh_str = ((bh_resp.get("result") or {}).get("value") or {}).get("blockhash")
    if not bh_str:
        raise RuntimeError("Could not fetch latest Solana blockhash")
    recent_bh = Hash.from_string(str(bh_str))

    ix = transfer(TransferParams(from_pubkey=sender, to_pubkey=recipient, lamports=lamports))
    msg = MessageV0.try_compile(sender, [ix], [], recent_bh)
    tx = VersionedTransaction(msg, [kp])
    tx_b64 = base64.b64encode(bytes(tx)).decode("ascii")

    send_resp = _rpc_post(
        "sendTransaction",
        [tx_b64, {"encoding": "base64", "skipPreflight": False, "preflightCommitment": "confirmed"}],
        timeout=12.0,
    )
    sig = str(send_resp.get("result") or "").strip()
    if not sig:
        raise RuntimeError("Solana RPC sendTransaction returned empty signature")
    return sig, str(sender)


def execute_payout(
    conn_or_db: Any,
    settings: Dict[str, Any],
    venue: str,
    amount: Any,
    confirm_text: str,
    *,
    send_telegram: bool = True,
) -> Dict[str, Any]:
    """Execute a guarded payout/sweep. Destination is NEVER accepted as a parameter."""
    if str(confirm_text) != "PAYOUT":
        return {"ok": False, "error": "Confirmation required: type PAYOUT exactly"}

    venue_up = str(venue or "").strip().upper()
    mode = str(settings.get("mode", "PAPER")).upper()

    if venue_up == "HYPERLIQUID":
        return {
            "ok": False,
            "venue": "HYPERLIQUID",
            "trade_only": True,
            "error": HL_TRADE_ONLY_NOTE,
            "hl_withdraw_url": HL_WITHDRAW_URL,
        }

    try:
        amt = float(amount)
    except (TypeError, ValueError):
        return {"ok": False, "error": "Invalid payout amount"}
    if not math.isfinite(amt) or amt <= 0.0:
        return {"ok": False, "error": "Payout amount must be greater than 0"}

    def _run_with_conn(conn: sqlite3.Connection) -> Dict[str, Any]:
        status = get_payout_status(conn, settings, fetch_live_balance=False)

        if venue_up == "PAPER":
            if mode != "PAPER":
                return {"ok": False, "error": "PAPER payout simulation is only allowed in PAPER mode"}
            avail = float(status["paper_available_usd"])
            if amt > avail + 1e-6:
                return {
                    "ok": False,
                    "error": f"Requested ${amt:,.2f} exceeds available paper profit ${avail:,.2f}",
                    "available_usd": avail,
                }
            dest_label = status["solana_destination_masked"] if status["solana_destination_configured"] else "PAPER_PERSONAL_WALLET"
            pid = record_payout(
                conn,
                mode="PAPER",
                venue="PAPER",
                amount_usd=round(amt, 2),
                amount_native=round(amt, 2),
                asset="USD",
                destination=dest_label,
                status="SIMULATED",
                tx_sig=None,
                note="Simulated paper profit sweep (trade P&L ledger preserved)",
            )
            new_swept = round(float(status["paper_swept_usd"]) + amt, 2)
            conn.execute(
                "INSERT INTO meta(key, value, updated_at) VALUES('paper_swept_usd', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (f"{new_swept:.2f}", time.time()),
            )
            conn.execute(
                "INSERT INTO events(ts, agent, level, event_type, symbol, message, payload_json) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    time.time(),
                    "payout",
                    "INFO",
                    "PAYOUT_SIMULATED",
                    "USD",
                    f"Simulated PAPER payout of ${amt:,.2f} to {dest_label} (total swept ${new_swept:,.2f})",
                    json.dumps({"payout_id": pid, "venue": "PAPER", "amount_usd": round(amt, 2)}),
                ),
            )
            rem = round(max(0.0, avail - amt), 2)
            if send_telegram:
                send_telegram_alert(
                    conn,
                    f"PAYOUT [PAPER SIMULATED]: ${amt:,.2f} -> {dest_label} | Total swept: ${new_swept:,.2f} | Remaining profit: ${rem:,.2f}",
                )
            return {
                "ok": True,
                "payout_id": pid,
                "mode": "PAPER",
                "venue": "PAPER",
                "status": "SIMULATED",
                "amount_usd": round(amt, 2),
                "asset": "USD",
                "destination": dest_label,
                "total_swept_usd": new_swept,
                "remaining_available_usd": rem,
            }

        if venue_up == "SOLANA":
            if mode != "LIVE":
                return {"ok": False, "error": "Live Solana sweep requires mode: LIVE"}
            if _env_value("DESK_LIVE_ARMED") != "1":
                return {"ok": False, "error": "Live Solana sweep requires DESK_LIVE_ARMED=1 in environment"}
            raw_dest = _env_value("PAYOUT_SOLANA_ADDRESS")
            valid_dest = validate_solana_pubkey(raw_dest)
            if not valid_dest:
                return {"ok": False, "error": "PAYOUT_SOLANA_ADDRESS is missing or invalid in .env"}
            if not _env_value("SOLANA_HOT_WALLET_PRIVATE_KEY"):
                return {"ok": False, "error": "SOLANA_HOT_WALLET_PRIVATE_KEY is not configured in environment"}

            min_sol = float(status["min_sol"])
            reserve_sol = float(status["sol_reserve_sol"])
            if amt < min_sol:
                return {"ok": False, "error": f"Minimum Solana payout is {min_sol:.4f} SOL"}

            hot_addr = validate_solana_pubkey(
                str(settings.get("solana_hot_wallet_address") or _env_value("SOLANA_HOT_WALLET_ADDRESS"))
            )
            if not hot_addr:
                try:
                    hot_addr = str(_load_solana_keypair().pubkey())
                except Exception as exc:
                    return {"ok": False, "error": f"Could not resolve hot wallet address: {exc}"}

            live_bal = fetch_solana_balance_sol(hot_addr, use_cache=False)
            if live_bal is None:
                return {"ok": False, "error": "Unable to fetch live Solana balance from RPC"}

            max_sweepable = max(0.0, live_bal - reserve_sol - SOL_FEE_BUFFER)
            if live_bal - amt < reserve_sol + SOL_FEE_BUFFER - 1e-9:
                return {
                    "ok": False,
                    "error": (
                        f"Requested {amt:.4f} SOL violates reserve floor "
                        f"(balance {live_bal:.4f} SOL, reserve {reserve_sol:.4f} + {SOL_FEE_BUFFER:.3f} fee; "
                        f"max sweepable {max_sweepable:.4f} SOL)"
                    ),
                    "live_sol_balance": round(live_bal, 6),
                    "max_sweepable_sol": round(max_sweepable, 6),
                }

            try:
                tx_sig, _sender = _send_native_sol_transfer(valid_dest, amt)
            except Exception as exc:
                return {"ok": False, "error": f"Solana transfer failed: {str(exc)[:180]}"}

            dest_masked = mask_address(valid_dest)
            pid = record_payout(
                conn,
                mode="LIVE",
                venue="SOLANA",
                amount_usd=0.0,
                amount_native=round(amt, 6),
                asset="SOL",
                destination=dest_masked,
                status="SUBMITTED",
                tx_sig=tx_sig,
                note=f"Live SOL sweep (reserve floor {reserve_sol:.2f} SOL preserved)",
            )
            conn.execute(
                "INSERT INTO events(ts, agent, level, event_type, symbol, message, payload_json) VALUES(?, ?, ?, ?, ?, ?, ?)",
                (
                    time.time(),
                    "payout",
                    "INFO",
                    "PAYOUT_SUBMITTED",
                    "SOL",
                    f"Submitted LIVE SOL sweep of {amt:.4f} SOL to {dest_masked} (sig {tx_sig[:12]}…)",
                    json.dumps({"payout_id": pid, "venue": "SOLANA", "amount_sol": round(amt, 6), "tx_sig": tx_sig}),
                ),
            )
            if send_telegram:
                send_telegram_alert(
                    conn,
                    f"PAYOUT [LIVE SOL SUBMITTED]: {amt:.4f} SOL -> {dest_masked} | tx: {tx_sig}",
                )
            return {
                "ok": True,
                "payout_id": pid,
                "mode": "LIVE",
                "venue": "SOLANA",
                "status": "SUBMITTED",
                "amount_native": round(amt, 6),
                "asset": "SOL",
                "destination": dest_masked,
                "tx_sig": tx_sig,
            }

        return {"ok": False, "error": f"Unsupported payout venue: {venue_up}"}

    if isinstance(conn_or_db, DeskDB):
        with conn_or_db.connect() as conn:
            return _run_with_conn(conn)
    return _run_with_conn(conn_or_db)
