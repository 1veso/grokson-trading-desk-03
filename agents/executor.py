"""Agent 6 — Executor: single queue per venue, monotonic ms nonce, save cloid before send, bounded IOC, lookup-before-retry.
Supports PAPER (PaperVenueLedger) and strictly double-gated LIVE execution (HyperliquidLiveVenue + SolanaJupiterLiveVenue).
"""
from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

from db import DeskDB, load_settings
from feeds import (
    SOLANA_RPC_URL,
    USDC_MINT,
    hl_clearinghouse_state,
    hl_meta_and_ctxs,
    hl_open_orders,
    hl_order_status_by_cloid,
    jupiter_quote,
    jupiter_swap_transaction,
    solana_confirm_signature,
    solana_send_transaction,
    solana_sol_balance,
    solana_usdc_balance,
    solana_wallet_balance,
)
from governor import RiskGovernor
from agents.planner import PlannerAgent

MIN_SOL_GAS_RESERVE = 0.02


def derive_hl_cloid_hex(cloid: str) -> str:
    """Deterministically map a human-readable desk cloid to a 16-byte Hyperliquid Cloid hex string (0x + 32 hex)."""
    digest = hashlib.sha256(cloid.encode("utf-8")).hexdigest()[:32]
    return f"0x{digest}"


def round_hl_px(price: float) -> float:
    """Round price to Hyperliquid's 5 significant figures rule (max 6 decimals)."""
    if price <= 0:
        return 0.0
    if price >= 100_000:
        return round(price, 0)
    digits = 5 - int(math.floor(math.log10(abs(price)))) - 1
    digits = max(0, min(6, digits))
    return round(price, digits)


def round_hl_sz(qty: float, sz_decimals: int) -> float:
    """Round order size to asset's szDecimals."""
    dec = max(0, int(sz_decimals))
    return round(float(qty), dec)


def validate_hl_private_key_env(env_var: str = "HL_API_WALLET_PRIVATE_KEY") -> Dict[str, Any]:
    """Validate EVM private key format without ever returning or logging the secret."""
    raw = os.environ.get(env_var, "")
    s = raw.strip()
    if not s:
        return {"ok": False, "present": False, "error": f"{env_var} is not set"}
    body = s[2:] if s.lower().startswith("0x") else s
    non_hex = [i for i, c in enumerate(body) if c not in "0123456789abcdefABCDEF"]
    if len(body) != 64 or non_hex:
        return {
            "ok": False,
            "present": True,
            "raw_len": len(s),
            "body_len": len(body),
            "non_hex_count": len(non_hex),
            "error": f"{env_var} must be 0x + 64 hex chars (got len={len(s)}, hex_body_len={len(body)}, non_hex={len(non_hex)})",
        }
    from eth_account import Account
    acct = Account.from_key("0x" + body)
    return {"ok": True, "present": True, "address": acct.address}


def load_solana_keypair(expected_pubkey: Optional[str] = None, env_var: str = "SOLANA_HOT_WALLET_PRIVATE_KEY"):
    """Load solders Keypair from base58 or JSON byte-array env var without ever logging the secret."""
    import base58
    from solders.keypair import Keypair

    raw = os.environ.get(env_var, "").strip().strip('"').strip("'")
    if not raw:
        raise RuntimeError(f"{env_var} is not set")
    if raw.startswith("["):
        kp = Keypair.from_bytes(bytes(json.loads(raw)))
    else:
        b = base58.b58decode(raw)
        if len(b) == 64:
            kp = Keypair.from_bytes(b)
        elif len(b) == 32:
            kp = Keypair.from_seed(b)
        else:
            raise ValueError(f"Unsupported Solana private key byte length: {len(b)}")
    pub = str(kp.pubkey())
    if expected_pubkey and pub != expected_pubkey:
        raise RuntimeError(f"Solana keypair pubkey mismatch: derived={pub} != configured={expected_pubkey}")
    return kp


class PaperVenueLedger:
    """PAPER exchange simulator supporting idempotent cloid lookup, timeouts, and simulated rejections."""
    def __init__(self):
        self.orders_by_cloid: Dict[str, Dict[str, Any]] = {}

    def submit_ioc(
        self,
        cloid: str,
        symbol: str,
        side: str,
        limit_price: float,
        qty: float,
        reduce_only: bool = False,
        fill_ratio: float = 1.0,
        simulate_timeout: bool = False,
        simulate_reject: bool = False,
        fill_price_override: Optional[float] = None,
    ) -> Dict[str, Any]:
        if simulate_reject:
            raise ValueError(f"Venue rejected IOC order cloid={cloid} (price/margin)")
        if cloid in self.orders_by_cloid:
            return self.orders_by_cloid[cloid]
        filled_qty = round(qty * max(0.0, min(1.0, fill_ratio)), 6)
        fill_px = float(fill_price_override) if fill_price_override else float(limit_price)
        order = {
            "venue_order_id": f"PAPER-{uuid.uuid4().hex[:8].upper()}",
            "cloid": cloid,
            "symbol": symbol,
            "side": side,
            "limit_price": limit_price,
            "qty": qty,
            "filled_qty": filled_qty,
            "avg_fill_price": fill_px,
            "reduce_only": reduce_only,
            "status": "FILLED" if filled_qty == qty else ("PARTIAL" if filled_qty > 0 else "CANCELED"),
            "ts": time.time(),
        }
        self.orders_by_cloid[cloid] = order
        if simulate_timeout:
            raise TimeoutError(f"Simulated network timeout after venue accepted cloid={cloid}")
        return order

    def lookup_by_cloid(self, cloid: str) -> Optional[Dict[str, Any]]:
        return self.orders_by_cloid.get(cloid)


class HyperliquidLiveVenue:
    """LIVE Hyperliquid execution client using API agent wallet (HL_API_WALLET_PRIVATE_KEY) for hl_address.
    Only instantiated and used when mode == 'LIVE' with explicit live arming.
    """
    def __init__(self, hl_address: str, settings: Optional[Dict[str, Any]] = None):
        self.hl_address = hl_address
        self.settings = settings or load_settings()
        if self.settings.get("mode") != "LIVE":
            raise RuntimeError("HyperliquidLiveVenue refused to initialize outside mode=LIVE")
        v = validate_hl_private_key_env()
        if not v["ok"]:
            raise RuntimeError(f"Invalid HL_API_WALLET_PRIVATE_KEY: {v['error']}")

        from eth_account import Account
        from hyperliquid.exchange import Exchange
        from hyperliquid.utils import constants

        raw_key = os.environ.get("HL_API_WALLET_PRIVATE_KEY", "").strip()
        hex_key = raw_key if raw_key.lower().startswith("0x") else ("0x" + raw_key)
        self._agent_account = Account.from_key(hex_key)
        self.agent_address = self._agent_account.address
        self._exchange = Exchange(
            wallet=self._agent_account,
            base_url=constants.MAINNET_API_URL,
            account_address=self.hl_address,
        )
        self._sz_decimals: Dict[str, int] = {}

    def _get_sz_decimals(self, symbol: str) -> int:
        if symbol not in self._sz_decimals:
            meta = hl_meta_and_ctxs()["by_coin"]
            for coin, info in meta.items():
                self._sz_decimals[coin] = int(info.get("sz_decimals", 2))
        return self._sz_decimals.get(symbol, 2)

    def _parse_order_response(
        self,
        resp: Dict[str, Any],
        cloid: str,
        hl_cloid_hex: str,
        symbol: str,
        side: str,
        limit_price: float,
        qty: float,
        reduce_only: bool,
    ) -> Dict[str, Any]:
        if not isinstance(resp, dict) or resp.get("status") != "ok":
            raise ValueError(f"Hyperliquid rejected order cloid={cloid}: {resp}")
        statuses = ((resp.get("response") or {}).get("data") or {}).get("statuses") or []
        if not statuses:
            raise ValueError(f"Hyperliquid returned empty statuses for cloid={cloid}: {resp}")
        st0 = statuses[0]
        if "error" in st0:
            raise ValueError(f"Hyperliquid order error cloid={cloid}: {st0['error']}")
        if "filled" in st0:
            f = st0["filled"]
            filled_qty = float(f.get("totalSz") or 0.0)
            avg_px = float(f.get("avgPx") or limit_price)
            oid = str(f.get("oid") or "")
            status = "FILLED" if filled_qty >= qty * 0.999 else ("PARTIAL" if filled_qty > 0 else "CANCELED")
            return {
                "venue_order_id": oid,
                "cloid": cloid,
                "hl_cloid": hl_cloid_hex,
                "symbol": symbol,
                "side": side,
                "limit_price": limit_price,
                "qty": qty,
                "filled_qty": filled_qty,
                "avg_fill_price": avg_px,
                "reduce_only": reduce_only,
                "status": status,
                "ts": time.time(),
            }
        if "resting" in st0:
            r = st0["resting"]
            return {
                "venue_order_id": str(r.get("oid") or ""),
                "cloid": cloid,
                "hl_cloid": hl_cloid_hex,
                "symbol": symbol,
                "side": side,
                "limit_price": limit_price,
                "qty": qty,
                "filled_qty": 0.0,
                "avg_fill_price": limit_price,
                "reduce_only": reduce_only,
                "status": "RESTING",
                "ts": time.time(),
            }
        return {
            "venue_order_id": "",
            "cloid": cloid,
            "hl_cloid": hl_cloid_hex,
            "symbol": symbol,
            "side": side,
            "limit_price": limit_price,
            "qty": qty,
            "filled_qty": 0.0,
            "avg_fill_price": limit_price,
            "reduce_only": reduce_only,
            "status": "CANCELED",
            "ts": time.time(),
        }

    def submit_ioc(
        self,
        cloid: str,
        symbol: str,
        side: str,
        limit_price: float,
        qty: float,
        reduce_only: bool = False,
        **_: Any,
    ) -> Dict[str, Any]:
        from hyperliquid.utils.types import Cloid

        hl_cloid_hex = derive_hl_cloid_hex(cloid)
        px = round_hl_px(limit_price)
        sz = round_hl_sz(qty, self._get_sz_decimals(symbol))
        if sz <= 0 or px <= 0:
            raise ValueError(f"Invalid rounded HL IOC params: sz={sz}, px={px}")
        resp = self._exchange.order(
            name=symbol,
            is_buy=(side.upper() == "BUY"),
            sz=sz,
            limit_px=px,
            order_type={"limit": {"tif": "Ioc"}},
            reduce_only=reduce_only,
            cloid=Cloid.from_str(hl_cloid_hex),
        )
        return self._parse_order_response(resp, cloid, hl_cloid_hex, symbol, side, px, sz, reduce_only)

    def submit_alo(
        self,
        cloid: str,
        symbol: str,
        side: str,
        limit_price: float,
        qty: float,
        reduce_only: bool = False,
    ) -> Dict[str, Any]:
        from hyperliquid.utils.types import Cloid

        hl_cloid_hex = derive_hl_cloid_hex(cloid)
        px = round_hl_px(limit_price)
        sz = round_hl_sz(qty, self._get_sz_decimals(symbol))
        if sz <= 0 or px <= 0:
            raise ValueError(f"Invalid rounded HL ALO params: sz={sz}, px={px}")
        resp = self._exchange.order(
            name=symbol,
            is_buy=(side.upper() == "BUY"),
            sz=sz,
            limit_px=px,
            order_type={"limit": {"tif": "Alo"}},
            reduce_only=reduce_only,
            cloid=Cloid.from_str(hl_cloid_hex),
        )
        return self._parse_order_response(resp, cloid, hl_cloid_hex, symbol, side, px, sz, reduce_only)

    def submit_stop_reduce_only(
        self,
        cloid: str,
        symbol: str,
        side: str,
        trigger_price: float,
        qty: float,
    ) -> Dict[str, Any]:
        """Place an exchange-native reduce-only stop-loss trigger order on Hyperliquid."""
        from hyperliquid.utils.types import Cloid

        hl_cloid_hex = derive_hl_cloid_hex(cloid)
        trig_px = round_hl_px(trigger_price)
        limit_px = round_hl_px(trig_px * (0.99 if side.upper() == "SELL" else 1.01))
        sz = round_hl_sz(qty, self._get_sz_decimals(symbol))
        resp = self._exchange.order(
            name=symbol,
            is_buy=(side.upper() == "BUY"),
            sz=sz,
            limit_px=limit_px,
            order_type={"trigger": {"triggerPx": trig_px, "isMarket": True, "tpsl": "sl"}},
            reduce_only=True,
            cloid=Cloid.from_str(hl_cloid_hex),
        )
        return self._parse_order_response(resp, cloid, hl_cloid_hex, symbol, side, trig_px, sz, True)

    def cancel_order(self, symbol: str, oid: Optional[int] = None, cloid: Optional[str] = None) -> Dict[str, Any]:
        from hyperliquid.utils.types import Cloid
        if cloid:
            return self._exchange.cancel_by_cloid(symbol, Cloid.from_str(derive_hl_cloid_hex(cloid)))
        if oid is not None:
            return self._exchange.cancel(symbol, int(oid))
        raise ValueError("cancel_order requires either oid or cloid")

    def lookup_by_cloid(self, cloid: str) -> Optional[Dict[str, Any]]:
        hl_cloid_hex = derive_hl_cloid_hex(cloid)
        raw = hl_order_status_by_cloid(self.hl_address, hl_cloid_hex)
        if not raw or raw.get("status") != "order":
            return None
        od = (raw.get("order") or {}).get("order") or {}
        st = str((raw.get("order") or {}).get("status") or "").upper()
        orig_sz = float(od.get("origSz") or 0.0)
        rem_sz = float(od.get("sz") or 0.0)
        filled_qty = max(0.0, orig_sz - rem_sz)
        return {
            "venue_order_id": str(od.get("oid") or ""),
            "cloid": cloid,
            "hl_cloid": hl_cloid_hex,
            "symbol": str(od.get("coin") or ""),
            "side": "BUY" if od.get("side") == "B" else "SELL",
            "limit_price": float(od.get("limitPx") or 0.0),
            "qty": orig_sz,
            "filled_qty": filled_qty,
            "avg_fill_price": float(od.get("limitPx") or 0.0),
            "reduce_only": bool(od.get("reduceOnly")),
            "status": "FILLED" if st == "FILLED" else ("PARTIAL" if filled_qty > 0 else st),
            "ts": time.time(),
        }

    def get_open_orders(self) -> List[Dict[str, Any]]:
        return hl_open_orders(self.hl_address)

    def get_account_state(self) -> Dict[str, Any]:
        return hl_clearinghouse_state(self.hl_address)

    def get_positions(self) -> List[Dict[str, Any]]:
        return hl_clearinghouse_state(self.hl_address)["positions"]


class SolanaJupiterLiveVenue:
    """LIVE Solana / Jupiter execution client using SOLANA_HOT_WALLET_PRIVATE_KEY + Helius RPC.
    Enforces >= 0.02 SOL gas reserve and skipPreflight=False. Only used in mode == 'LIVE'.
    """
    def __init__(self, expected_pubkey: str, settings: Optional[Dict[str, Any]] = None, rpc_url: str = SOLANA_RPC_URL):
        self.settings = settings or load_settings()
        if self.settings.get("mode") != "LIVE":
            raise RuntimeError("SolanaJupiterLiveVenue refused to initialize outside mode=LIVE")
        self.rpc_url = rpc_url
        self._keypair = load_solana_keypair(expected_pubkey=expected_pubkey)
        self.pubkey = str(self._keypair.pubkey())

    def get_balances(self, mints: Optional[List[str]] = None) -> Dict[str, Any]:
        sol = solana_sol_balance(self.pubkey, rpc_url=self.rpc_url)
        usdc = solana_usdc_balance(self.pubkey, rpc_url=self.rpc_url)
        tokens: Dict[str, float] = {}
        for m in (mints or []):
            tokens[m] = solana_wallet_balance(self.pubkey, m, rpc_url=self.rpc_url)
        return {
            "pubkey": self.pubkey,
            "sol": round(sol, 9),
            "usdc": round(usdc, 6),
            "gas_reserve_ok": sol >= MIN_SOL_GAS_RESERVE,
            "tokens": tokens,
        }

    def submit_swap(
        self,
        cloid: str,
        symbol: str,
        mint: str,
        side: str,
        size_usd: Optional[float] = None,
        token_amount_raw: Optional[int] = None,
        slippage_bps: int = 100,
        quote_response: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from solders.transaction import VersionedTransaction

        sol_bal = solana_sol_balance(self.pubkey, rpc_url=self.rpc_url)
        if sol_bal < MIN_SOL_GAS_RESERVE:
            raise ValueError(f"Solana gas reserve below minimum: {sol_bal:.6f} SOL < {MIN_SOL_GAS_RESERVE} SOL")

        if quote_response is None:
            if side.upper() == "BUY":
                if not size_usd or size_usd <= 0:
                    raise ValueError("BUY swap requires positive size_usd")
                usdc_raw = int(round(size_usd * 1_000_000))
                quote_response = jupiter_quote(USDC_MINT, mint, usdc_raw, slippage_bps=slippage_bps)
            else:
                if not token_amount_raw or token_amount_raw <= 0:
                    raise ValueError("SELL swap requires positive token_amount_raw")
                quote_response = jupiter_quote(mint, USDC_MINT, int(token_amount_raw), slippage_bps=slippage_bps)
        if not quote_response:
            raise ValueError(f"Jupiter quote unavailable for {symbol} ({side})")

        swap_resp = jupiter_swap_transaction(quote_response, self.pubkey)
        raw_tx = base64.b64decode(swap_resp["swapTransaction"])
        unsigned_tx = VersionedTransaction.from_bytes(raw_tx)
        signed_tx = VersionedTransaction(unsigned_tx.message, [self._keypair])
        signed_b64 = base64.b64encode(bytes(signed_tx)).decode("ascii")

        sig = solana_send_transaction(signed_b64, rpc_url=self.rpc_url, skip_preflight=False)
        conf = solana_confirm_signature(sig, rpc_url=self.rpc_url)
        if not conf.get("confirmed"):
            raise TimeoutError(f"Solana swap tx {sig} not confirmed: {conf.get('error')}")

        in_amt = int(quote_response.get("inAmount") or 0)
        out_amt = int(quote_response.get("outAmount") or 0)
        return {
            "venue_order_id": sig,
            "signature": sig,
            "cloid": cloid,
            "symbol": symbol,
            "mint": mint,
            "side": side.upper(),
            "in_amount_raw": in_amt,
            "out_amount_raw": out_amt,
            "filled_qty": float(size_usd or 0.0) if side.upper() == "BUY" else float(out_amt) / 1_000_000.0,
            "avg_fill_price": 0.0,
            "status": "FILLED",
            "confirmation_status": conf.get("confirmation_status"),
            "slot": conf.get("slot"),
            "ts": time.time(),
        }


class ExecutorAgent:
    def __init__(
        self,
        db: DeskDB,
        governor: RiskGovernor,
        planner: PlannerAgent,
        venue: Optional[PaperVenueLedger] = None,
        settings: Optional[Dict[str, Any]] = None,
        live_hl_venue: Optional[HyperliquidLiveVenue] = None,
        live_sol_venue: Optional[SolanaJupiterLiveVenue] = None,
    ):
        self.db = db
        self.governor = governor
        self.planner = planner
        self.venue = venue or PaperVenueLedger()
        self.settings = settings or load_settings()
        self.live_hl_venue = live_hl_venue
        self.live_sol_venue = live_sol_venue
        self._venue_locks: Dict[str, threading.Lock] = {"hyperliquid": threading.Lock(), "solana": threading.Lock()}

    def _lock_for(self, venue_name: str) -> threading.Lock:
        if venue_name not in self._venue_locks:
            self._venue_locks[venue_name] = threading.Lock()
        return self._venue_locks[venue_name]

    def _require_live_armed(self) -> None:
        if self.settings.get("mode") != "LIVE":
            raise RuntimeError("Executor refuses LIVE path while mode != LIVE.")
        if self.settings.get("live_confirmed") is not True or os.environ.get("DESK_LIVE_ARMED") != "1":
            raise RuntimeError("Executor refuses LIVE execution without both settings.live_confirmed=true and DESK_LIVE_ARMED=1.")

    def _ensure_live_venues(self, venue_name: str) -> None:
        self._require_live_armed()
        if venue_name == "hyperliquid" and self.live_hl_venue is None:
            hl_addr = str(self.settings.get("hl_address") or "").strip()
            if not hl_addr:
                raise RuntimeError("Missing hl_address (HL_WALLET_ADDRESS) for LIVE Hyperliquid execution")
            self.live_hl_venue = HyperliquidLiveVenue(hl_addr, self.settings)
        elif venue_name == "solana" and self.live_sol_venue is None:
            sol_addr = str(self.settings.get("solana_hot_wallet_address") or "").strip()
            if not sol_addr:
                raise RuntimeError("Missing solana_hot_wallet_address (SOLANA_HOT_WALLET_ADDRESS) for LIVE Solana execution")
            self.live_sol_venue = SolanaJupiterLiveVenue(sol_addr, self.settings)

    def next_nonce_ms(self) -> int:
        """Page 7: Strictly monotonic millisecond nonce persisted in SQLite meta."""
        now_ms = int(time.time() * 1000)
        last_ms = int(self.db.get_meta("last_nonce_ms", "0") or 0)
        nonce = max(now_ms, last_ms + 1)
        self.db.set_meta("last_nonce_ms", str(nonce))
        return nonce

    def execute_ticket(
        self,
        ticket: Dict[str, Any],
        fill_ratio: float = 1.0,
        simulate_timeout: bool = False,
        simulate_reject: bool = False,
        fill_price_override: Optional[float] = None,
        mint: Optional[str] = None,
    ) -> Dict[str, Any]:
        mode = self.settings.get("mode", "PAPER")
        if mode not in ("PAPER", "LIVE"):
            raise RuntimeError(f"Executor refuses unknown mode={mode!r}.")
        if mode == "LIVE":
            self._require_live_armed()
        if self.governor.is_killed():
            return {"status": "BLOCKED", "reason": "kill_switch_engaged"}

        lane = ticket["lane"]
        pos_side = "SHORT" if (lane == "perp" and str(ticket.get("side") or "LONG").upper() == "SHORT") else "LONG"
        entry_side = "SELL" if pos_side == "SHORT" else "BUY"
        exit_side = "BUY" if pos_side == "SHORT" else "SELL"
        venue_name = "solana" if lane == "meme" else "hyperliquid"
        with self._lock_for(venue_name):
            nonce = self.next_nonce_ms()
            cloid = f"CL-{ticket['id']}-ENTRY"
            now = time.time()

            with self.db.connect() as conn:
                existing = conn.execute("SELECT * FROM orders WHERE cloid = ?", (cloid,)).fetchone()
                if existing and existing["status"] in ("FILLED", "PARTIAL"):
                    return {"status": "ALREADY_EXECUTED", "cloid": cloid, "venue_order_id": existing["venue_order_id"]}
                if not existing:
                    conn.execute(
                        """
                        INSERT INTO orders(cloid, ticket_id, ts, venue, symbol, side, order_type, reduce_only, limit_price, qty, status, updated_at)
                        VALUES(?, ?, ?, ?, ?, ?, 'IOC', 0, ?, ?, 'SUBMITTING', ?)
                        """,
                        (cloid, ticket["id"], now, venue_name, ticket["symbol"], entry_side, ticket["worst_entry"], ticket["qty"], now),
                    )

            venue_ack: Optional[Dict[str, Any]] = None
            recovered_via_lookup = False
            try:
                if mode == "PAPER":
                    venue_ack = self.venue.submit_ioc(
                        cloid=cloid, symbol=ticket["symbol"], side=entry_side,
                        limit_price=float(ticket["worst_entry"]), qty=float(ticket["qty"]),
                        reduce_only=False, fill_ratio=fill_ratio,
                        simulate_timeout=simulate_timeout, simulate_reject=simulate_reject,
                        fill_price_override=fill_price_override,
                    )
                else:
                    self._ensure_live_venues(venue_name)
                    if venue_name == "hyperliquid":
                        assert self.live_hl_venue is not None
                        venue_ack = self.live_hl_venue.submit_ioc(
                            cloid=cloid, symbol=ticket["symbol"], side=entry_side,
                            limit_price=float(ticket["worst_entry"]), qty=float(ticket["qty"]),
                            reduce_only=False,
                        )
                    else:
                        assert self.live_sol_venue is not None
                        if not mint:
                            raise ValueError("LIVE Solana meme execution requires token mint address")
                        venue_ack = self.live_sol_venue.submit_swap(
                            cloid=cloid, symbol=ticket["symbol"], mint=mint, side="BUY",
                            size_usd=float(ticket["notional_usd"]),
                        )
                        venue_ack["avg_fill_price"] = float(fill_price_override or ticket["trigger_price"])
                        venue_ack["filled_qty"] = float(ticket["qty"])
            except ValueError as exc:
                rejects = self.governor.record_order_rejection(lane, str(exc))
                with self.db.connect() as conn:
                    conn.execute("UPDATE orders SET status='REJECTED', error=?, updated_at=? WHERE cloid=?", (str(exc), time.time(), cloid))
                    conn.execute("UPDATE tickets SET status='REJECTED', decision_reason=? WHERE id=?", (str(exc), ticket["id"]))
                return {"status": "REJECTED", "cloid": cloid, "consecutive_rejects": rejects, "reason": str(exc)}
            except TimeoutError as exc:
                self.db.log_event("executor", "TIMEOUT_LOOKUP", str(exc), level="WARN", symbol=ticket["symbol"])
                found = None
                if mode == "PAPER":
                    found = self.venue.lookup_by_cloid(cloid)
                elif venue_name == "hyperliquid" and self.live_hl_venue is not None:
                    found = self.live_hl_venue.lookup_by_cloid(cloid)
                if found is not None:
                    venue_ack = found
                    recovered_via_lookup = True
                else:
                    with self.db.connect() as conn:
                        conn.execute("UPDATE orders SET status='TIMEOUT_NOT_FOUND', error=?, updated_at=? WHERE cloid=?", (str(exc), time.time(), cloid))
                    return {"status": "TIMEOUT_NOT_FOUND", "cloid": cloid, "recovered_via_lookup": False}

            self.governor.reset_order_rejections(lane)
            filled_qty = float(venue_ack["filled_qty"])
            avg_px = float(venue_ack["avg_fill_price"])
            perp_fee_rate = float(self.settings.get("hl_taker_fee_bp", 4.5)) / 10000.0
            fee_rate = 0.0025 if lane == "meme" else perp_fee_rate
            fee_usd = round(filled_qty * avg_px * fee_rate, 4)
            slip_bp = round((((float(ticket["trigger_price"]) - avg_px) if pos_side == "SHORT" else (avg_px - float(ticket["trigger_price"]))) / float(ticket["trigger_price"])) * 10000.0, 3) if float(ticket["trigger_price"]) > 0 else 0.0

            with self.db.connect() as conn:
                conn.execute(
                    "UPDATE orders SET filled_qty=?, avg_fill_price=?, status=?, venue_order_id=?, updated_at=? WHERE cloid=?",
                    (filled_qty, avg_px, venue_ack["status"], venue_ack["venue_order_id"], time.time(), cloid),
                )
                if filled_qty > 0:
                    conn.execute(
                        "INSERT INTO fills(ts, cloid, ticket_id, symbol, side, qty, price, fee_usd, slippage_bp) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (time.time(), cloid, ticket["id"], ticket["symbol"], entry_side, filled_qty, avg_px, fee_usd, slip_bp),
                    )

            if filled_qty <= 0:
                with self.db.connect() as conn:
                    conn.execute("UPDATE tickets SET status='EXPIRED' WHERE id=?", (ticket["id"],))
                return {"status": "NO_FILL", "cloid": cloid, "recovered_via_lookup": recovered_via_lookup}

            recalc = self.planner.recalculate_from_fill(ticket, avg_px, filled_qty)
            stop_cloid = f"CL-{ticket['id']}-STOP"
            stop_venue_oid: Optional[str] = None
            if mode == "LIVE" and venue_name == "hyperliquid" and self.live_hl_venue is not None:
                stop_ack = self.live_hl_venue.submit_stop_reduce_only(
                    cloid=stop_cloid,
                    symbol=ticket["symbol"],
                    side=exit_side,
                    trigger_price=float(recalc["stop_price"]),
                    qty=filled_qty,
                )
                stop_venue_oid = stop_ack.get("venue_order_id")

            with self.db.connect() as conn:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO orders(cloid, ticket_id, ts, venue, symbol, side, order_type, reduce_only, limit_price, qty, status, venue_order_id, updated_at)
                    VALUES(?, ?, ?, ?, ?, ?, 'STOP_REDUCE_ONLY', 1, ?, ?, 'ARMED', ?, ?)
                    """,
                    (stop_cloid, ticket["id"], time.time(), venue_name, ticket["symbol"], exit_side, recalc["stop_price"], filled_qty, stop_venue_oid, time.time()),
                )
                pos_id = f"POS-{ticket['id']}"
                conn.execute(
                    """
                    INSERT OR REPLACE INTO positions(
                        id, ticket_id, opened_at, lane, venue, symbol, group_name, side,
                        entry_price, stop_price, target_price, r_unit, qty, notional_usd,
                        risk_usd, risk_pct, bars_held, max_bars, stop_cloid, rule_hash, status, fees_usd, slippage_usd
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, 'OPEN', ?, ?)
                    """,
                    (
                        pos_id, ticket["id"], time.time(), recalc["lane"], venue_name, recalc["symbol"], recalc["group_name"], pos_side,
                        recalc["entry_price"], recalc["stop_price"], recalc["target_price"], recalc["r_unit"],
                        filled_qty, recalc["notional_usd"], recalc["risk_usd"], recalc["risk_pct"],
                        int(recalc.get("max_bars", 12)), stop_cloid, recalc.get("rule_hash", "v1"),
                        fee_usd, 0.0,  # entry slippage is already in entry_price (kept in fills.slippage_bp); charging it here counted it twice
                    ),
                )
                conn.execute("UPDATE tickets SET status='FILLED' WHERE id=?", (ticket["id"],))

            self.db.heartbeat("executor", "OK", f"Filled {ticket['symbol']} qty={filled_qty} nonce={nonce}")
            return {
                "status": "OPENED", "position_id": pos_id, "cloid": cloid, "stop_cloid": stop_cloid,
                "nonce": nonce, "filled_qty": filled_qty, "avg_fill_price": avg_px,
                "recovered_via_lookup": recovered_via_lookup,
            }
