"""Real public market data clients: Hyperliquid Info API, DexScreener, Jupiter Quote API, Solana RPC, and clock drift check."""
from __future__ import annotations
import os

import email.utils
import time
from typing import Any, Dict, List, Optional, Tuple

import requests

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
DEXSCREENER_TOKEN_URL = "https://api.dexscreener.com/latest/dex/tokens/{mint}"
JUPITER_QUOTE_URL = "https://lite-api.jup.ag/swap/v1/quote"
def _resolve_solana_rpc() -> str:
    url = os.environ.get("SOLANA_RPC_URL", "").strip()
    if url:
        return url
    key = os.environ.get("HELIUS_API_KEY", "").strip()
    if key:
        if key.startswith("http://") or key.startswith("https://"):
            return key
        return f"https://mainnet.helius-rpc.com/?api-key={key}"
    return "https://api.mainnet-beta.solana.com"

SOLANA_RPC_URL = _resolve_solana_rpc()
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": "grokson-trading-desk/1.1", "Content-Type": "application/json"})


def _to_timeout(t: float) -> Tuple[float, float]:
    ft = max(0.5, float(t))
    return (min(3.5, ft), ft)


_RPC_STATS = {"calls": 0, "errors": 0, "consecutive_errors": 0}
# Health is judged on RECENT calls only (last _RPC_WINDOW_N calls within _RPC_WINDOW_S), so old
# errors can never keep the indicator tripped.
_RPC_WINDOW_N = 20
_RPC_WINDOW_S = 600.0
_RPC_RECENT: List[Tuple[float, bool]] = []  # (ts, ok)
_RPC_PROBE = {"last_ts": 0.0}


def _rpc_note(ok: bool) -> None:
    _RPC_STATS["calls"] += 1
    if ok:
        _RPC_STATS["consecutive_errors"] = 0
    else:
        _RPC_STATS["errors"] += 1
        _RPC_STATS["consecutive_errors"] += 1
    _RPC_RECENT.append((time.time(), bool(ok)))
    del _RPC_RECENT[:-_RPC_WINDOW_N]


def reset_rpc_stats() -> None:
    _RPC_STATS["calls"] = 0
    _RPC_STATS["errors"] = 0
    _RPC_STATS["consecutive_errors"] = 0
    _RPC_RECENT.clear()


def get_rpc_health() -> Dict[str, Any]:
    cutoff = time.time() - _RPC_WINDOW_S
    recent = [ok for ts, ok in _RPC_RECENT[-_RPC_WINDOW_N:] if ts >= cutoff]
    calls = len(recent)
    errs = sum(1 for ok in recent if not ok)
    consec = 0
    for ok in reversed(recent):
        if ok:
            break
        consec += 1
    rate = (errs / calls) if calls > 0 else 0.0
    return {
        "calls": calls,
        "errors": errs,
        "consecutive_errors": consec,
        "error_rate": round(rate, 4),
        "lifetime_calls": _RPC_STATS["calls"],
        "lifetime_errors": _RPC_STATS["errors"],
        "high_error_rate": consec >= 3 or (calls >= 6 and rate >= 0.5),
    }


def probe_rpc_recovery(min_interval_s: float = 15.0, timeout: float = 4.0) -> Optional[bool]:
    """While RPC health is bad, send a lightweight getSlot. A normal answer clears the recent
    window so the indicator recovers without anyone pressing reset. Returns True/False for a probe
    result, None when no probe was needed or it was throttled. Never raises."""
    if not get_rpc_health()["high_error_rate"]:
        return None
    now = time.time()
    if now - float(_RPC_PROBE["last_ts"]) < float(min_interval_s):
        return None
    _RPC_PROBE["last_ts"] = now
    try:
        solana_get_slot(timeout=timeout)
    except Exception:
        return False
    if get_rpc_health()["high_error_rate"]:
        # The probe itself answered normally: forget the older failures in the recent window.
        _RPC_RECENT.clear()
        _RPC_STATS["consecutive_errors"] = 0
    return True


def check_clock_drift_s(timeout: float = 6.0) -> float:
    """Measure local clock drift in seconds against Hyperliquid HTTP Date header."""
    try:
        t0 = time.time()
        resp = SESSION.post(HL_INFO_URL, json={"type": "meta"}, timeout=_to_timeout(timeout))
        t1 = time.time()
        date_hdr = resp.headers.get("Date")
        if not date_hdr:
            return 0.0
        server_ts = email.utils.parsedate_to_datetime(date_hdr).timestamp()
        local_mid = (t0 + t1) / 2.0
        return round(abs(local_mid - server_ts), 3)
    except Exception:
        return 0.0


def hl_post(payload: Dict[str, Any], timeout: float = 12.0) -> Any:
    resp = SESSION.post(HL_INFO_URL, json=payload, timeout=_to_timeout(timeout))
    resp.raise_for_status()
    return resp.json()


def hl_meta_and_ctxs() -> Dict[str, Any]:
    raw = hl_post({"type": "metaAndAssetCtxs"})
    meta, ctxs = raw[0], raw[1]
    universe = meta.get("universe", [])
    by_coin: Dict[str, Dict[str, Any]] = {}
    for idx, asset in enumerate(universe):
        coin = asset["name"]
        ctx = ctxs[idx] if idx < len(ctxs) else {}
        mark_px = float(ctx.get("markPx") or 0.0)
        oracle_px = float(ctx.get("oraclePx") or mark_px or 0.0)
        premium_bp = ((mark_px - oracle_px) / oracle_px * 10000.0) if oracle_px > 0 else 0.0
        by_coin[coin] = {
            "asset_index": idx,
            "name": coin,
            "sz_decimals": asset.get("szDecimals", 0),
            "max_leverage": asset.get("maxLeverage", 1),
            "mark_px": mark_px,
            "mid_px": float(ctx.get("midPx") or mark_px or 0.0),
            "oracle_px": oracle_px,
            "premium_bp": round(premium_bp, 3),
            "funding": float(ctx.get("funding") or 0.0),
            "open_interest": float(ctx.get("openInterest") or 0.0),
            "day_ntl_vlm": float(ctx.get("dayNtlVlm") or 0.0),
            "prev_day_px": float(ctx.get("prevDayPx") or 0.0),
            "fetched_at": time.time(),
        }
    return {"raw": raw, "by_coin": by_coin, "fetched_at": time.time()}


def hl_all_mids(timeout: float = 3.0) -> Dict[str, float]:
    """Live mid price of every perp in one light request."""
    raw = hl_post({"type": "allMids"}, timeout=timeout)
    return {str(k): float(v) for k, v in raw.items() if not str(k).startswith("@")}


def hl_l2_book(coin: str, timeout: float = 12.0) -> Dict[str, Any]:
    raw = hl_post({"type": "l2Book", "coin": coin}, timeout=timeout)
    levels = raw.get("levels", [[], []])
    bids = [(float(x["px"]), float(x["sz"])) for x in levels[0]]
    asks = [(float(x["px"]), float(x["sz"])) for x in levels[1]]
    best_bid = bids[0][0] if bids else 0.0
    best_ask = asks[0][0] if asks else 0.0
    mid = (best_bid + best_ask) / 2.0 if (best_bid > 0 and best_ask > 0) else 0.0
    spread_bp = ((best_ask - best_bid) / mid * 10000.0) if mid > 0 else 9999.0
    return {
        "coin": coin,
        "bids": bids,
        "asks": asks,
        "best_bid": best_bid,
        "best_ask": best_ask,
        "mid": mid,
        "spread_bp": round(spread_bp, 4),
        "fetched_at": time.time(),
        "raw": raw,
    }


def hl_candles(coin: str, interval: str = "5m", lookback_hours: int = 24) -> List[Dict[str, Any]]:
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - int(lookback_hours * 3600 * 1000)
    raw = hl_post({
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": interval, "startTime": start_ms, "endTime": now_ms},
    })
    bars: List[Dict[str, Any]] = []
    for c in raw:
        bars.append({
            "t": int(c["t"]),
            "T": int(c["T"]),
            "o": float(c["o"]),
            "h": float(c["h"]),
            "l": float(c["l"]),
            "c": float(c["c"]),
            "v": float(c["v"]),
            "n": int(c.get("n", 0)),
        })
    bars.sort(key=lambda x: x["t"])
    return bars


def dexscreener_token(mint: str, timeout: float = 12.0) -> Dict[str, Any]:
    last_exc: Optional[Exception] = None
    for _ in range(2):
        try:
            resp = SESSION.get(DEXSCREENER_TOKEN_URL.format(mint=mint), timeout=_to_timeout(timeout))
            resp.raise_for_status()
            data = resp.json()
            pairs = [
                p for p in (data.get("pairs") or [])
                if p.get("chainId") == "solana"
                and str(p.get("dexId") or "").lower() not in BONDING_CURVE_DEXES
                and ((p.get("baseToken") or {}).get("address") or "").strip() == mint
            ]
            pairs.sort(key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0.0), reverse=True)
            return {"mint": mint, "pairs": pairs, "raw": data, "fetched_at": time.time()}
        except Exception as exc:
            last_exc = exc
            time.sleep(0.3)
    raise RuntimeError(f"DexScreener failed twice for {mint}: {last_exc}")


def jupiter_quote(
    input_mint: str,
    output_mint: str,
    amount_raw: int,
    slippage_bps: int = 100,
    timeout: float = 10.0,
    retries: int = 2,
) -> Optional[Dict[str, Any]]:
    """Fetch a live Jupiter swap quote; retries up to `retries` times, returns None if failed."""
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": str(int(amount_raw)),
        "slippageBps": str(int(slippage_bps)),
    }
    attempts = max(1, int(retries))
    for i in range(attempts):
        try:
            resp = SESSION.get(JUPITER_QUOTE_URL, params=params, timeout=_to_timeout(timeout))
            resp.raise_for_status()
            q = resp.json()
            if q and int(q.get("outAmount") or 0) > 0:
                return q
        except Exception:
            if i + 1 < attempts:
                time.sleep(0.25)
    return None


def jupiter_sell_price(
    mint: str,
    qty_ui: float,
    decimals: int = 6,
    slippage_bps: int = 150,
    timeout: float = 3.5,
) -> Optional[Dict[str, Any]]:
    """Fetch a fresh executable Jupiter sell quote (mint -> USDC) for realistic paper exit pricing.

    Uses a single tight-timeout request so exits never hang. Returns None if unavailable.
    """
    if not mint or qty_ui <= 0:
        return None
    dec = max(0, min(12, int(decimals)))
    amount_raw = int(round(float(qty_ui) * (10 ** dec)))
    if amount_raw <= 0:
        return None
    q = jupiter_quote(mint, USDC_MINT, amount_raw, slippage_bps=slippage_bps, timeout=timeout, retries=1)
    if not q:
        return None
    try:
        usdc_out = int(q.get("outAmount") or 0) / 1_000_000.0
        if usdc_out <= 0:
            return None
        exec_price = usdc_out / float(qty_ui)
        impact_pct = abs(float(q.get("priceImpactPct") or 0.0)) * 100.0
        return {
            "price": round(exec_price, 10),
            "usdc_out": round(usdc_out, 6),
            "price_impact_pct": round(impact_pct, 4),
            "quote_source": "jupiter_live",
            "fetched_at": time.time(),
        }
    except Exception:
        return None


def jupiter_implied_buy_price(size_usd: float, tokens_out: int, decimals: Optional[int]) -> Optional[float]:
    """Compute implied executable UI buy price (USD/token) from Jupiter raw tokens_out and on-chain mint decimals."""
    if size_usd <= 0 or tokens_out <= 0:
        return None
    if not isinstance(decimals, int) or isinstance(decimals, bool) or not (0 <= decimals <= 12):
        return None
    qty_ui = float(tokens_out) / (10 ** decimals)
    if qty_ui <= 0.0:
        return None
    return float(size_usd) / qty_ui


def jupiter_round_trip(mint: str, size_usd: float, decimals: Optional[int] = None) -> Dict[str, Any]:
    """Run live buy (USDC -> mint) and reverse sell (mint -> USDC) Jupiter quotes."""
    usdc_in = int(round(size_usd * 1_000_000))
    buy_q = jupiter_quote(USDC_MINT, mint, usdc_in)
    if not buy_q:
        return {"ok": False, "reason": "UNKNOWN:NO_BUY_QUOTE"}
    tokens_out = int(buy_q["outAmount"])
    sell_q = jupiter_quote(mint, USDC_MINT, tokens_out)
    if not sell_q:
        return {"ok": False, "reason": "BLOCK:NO_SELL_QUOTE"}
    usdc_back = int(sell_q["outAmount"]) / 1_000_000.0
    round_trip_loss_bp = max(0.0, ((size_usd - usdc_back) / size_usd) * 10000.0) if size_usd > 0 else 9999.0
    sell_impact_pct = abs(float(sell_q.get("priceImpactPct") or 0.0)) * 100.0
    implied_buy_px = jupiter_implied_buy_price(size_usd, tokens_out, decimals) if decimals is not None else None
    return {
        "ok": True,
        "size_usd": size_usd,
        "tokens_out": tokens_out,
        "implied_buy_price": implied_buy_px,
        "usdc_back": round(usdc_back, 4),
        "round_trip_loss_bp": round(round_trip_loss_bp, 3),
        "sell_impact_pct": round(sell_impact_pct, 4),
        "fetched_at": time.time(),
    }


def solana_get_mint_info(mint: str, rpc_url: str = SOLANA_RPC_URL, timeout: float = 12.0) -> Dict[str, Any]:
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getAccountInfo",
        "params": [mint, {"encoding": "jsonParsed"}],
    }
    try:
        resp = SESSION.post(rpc_url, json=payload, timeout=_to_timeout(timeout))
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise RuntimeError(str(data["error"]))
    except Exception:
        _rpc_note(False)
        raise
    _rpc_note(True)

    val = (data.get("result") or {}).get("value")
    if not val:
        return {"found": False, "mint": mint, "raw": data}
    owner = val.get("owner")
    parsed = ((val.get("data") or {}).get("parsed") or {})
    info = parsed.get("info") or {}
    extensions = info.get("extensions") or []
    ext_names = [e.get("extension") for e in extensions if isinstance(e, dict) and e.get("extension")]
    return {
        "found": True,
        "mint": mint,
        "token_program": owner,
        "mint_authority": info.get("mintAuthority"),
        "freeze_authority": info.get("freezeAuthority"),
        "decimals": info.get("decimals"),
        "supply": info.get("supply"),
        "is_initialized": info.get("isInitialized"),
        "extensions": ext_names,
        "raw": data,
    }

RUGCHECK_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"
RUGCHECK_SUMMARY_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary"


def _extract_rugcheck_extensions(raw_exts: Any) -> List[str]:
    """Extract active Token-2022 extension names from RugCheck token_extensions (dict or list)."""
    if isinstance(raw_exts, dict):
        return sorted(str(k) for k, v in raw_exts.items() if v is not None and v is not False)
    if isinstance(raw_exts, list):
        out: List[str] = []
        for item in raw_exts:
            if isinstance(item, str) and item.strip():
                out.append(item.strip())
            elif isinstance(item, dict) and item.get("extension"):
                out.append(str(item["extension"]))
        return sorted(set(out))
    return []


def compute_insider_supply_pct(insider_networks: Any, supply: float) -> Optional[float]:
    """Compute total % of token supply currently held across RugCheck insiderNetworks.

    Returns 0.0 if insider_networks is empty, or None if supply/entries are malformed (fail-closed).
    Skips mathematically impossible >100% giant mature-token transfer graphs (type=='transfer', size>=500, amt>supply).
    """
    if not insider_networks:
        return 0.0
    if not isinstance(insider_networks, (list, tuple)):
        return None
    if not supply or supply <= 0:
        return None
    total_raw = 0.0
    for net in insider_networks:
        if not isinstance(net, dict):
            return None
        raw_amt = net.get("currentHolding") if net.get("currentHolding") is not None else net.get("tokenAmount")
        if raw_amt is None:
            return None
        try:
            amt = float(raw_amt)
        except (TypeError, ValueError):
            return None
        if amt != amt or amt < 0.0:
            return None
        # RugCheck's transfer graph on mature tokens (e.g. WIF, POPCAT) merges thousands of retail/CEX hops
        # and double-counts amounts >100% of total supply. Skip only impossible >100% giant transfer graphs.
        if str(net.get("type") or "").lower() == "transfer" and int(net.get("size") or 0) >= 500 and amt > supply:
            continue
        total_raw += amt
    return round((total_raw / float(supply)) * 100.0, 3)


def rugcheck_report(mint: str, timeout: float = 12.0) -> Dict[str, Any]:
    """Fetch free RugCheck report + /report/summary cross-check; strips AMM/LOCKER/BURN vaults."""
    resp = SESSION.get(RUGCHECK_URL.format(mint=mint), timeout=_to_timeout(timeout))
    if resp.status_code in (400, 404):
        return {"found": False, "status_code": resp.status_code, "mint": mint}
    resp.raise_for_status()
    d = resp.json()
    t = d.get("token") or {}
    known = d.get("knownAccounts") or {}

    # Cross-check /report/summary for authoritative lpLockedPct (per RugCheck v1 semantics)
    summary_lp_locked: Optional[float] = None
    try:
        s_resp = SESSION.get(RUGCHECK_SUMMARY_URL.format(mint=mint), timeout=_to_timeout(min(timeout, 6.0)))
        if s_resp.status_code == 200:
            sd = s_resp.json() or {}
            if sd.get("lpLockedPct") is not None:
                summary_lp_locked = float(sd["lpLockedPct"])
    except Exception:
        summary_lp_locked = None

    BURN_ADDRS = {"11111111111111111111111111111111", "1nc1nerator11111111111111111111111111111111"}

    def is_pool_or_locker(h: Dict[str, Any]) -> bool:
        if h.get("owner") in BURN_ADDRS or h.get("address") in BURN_ADDRS:
            return True
        tag = known.get(h.get("owner")) or known.get(h.get("address")) or {}
        return str(tag.get("type", "")).upper() in ("AMM", "LOCKER", "BURN")

    holders = [h for h in (d.get("topHolders") or []) if not is_pool_or_locker(h)]
    markets = sorted(
        d.get("markets") or [],
        reverse=True,
        key=lambda m: float((m.get("lp") or {}).get("baseUSD") or 0) + float((m.get("lp") or {}).get("quoteUSD") or 0),
    )
    lp = (markets[0].get("lp") or {}) if markets else {}
    def _f(x: Any) -> Optional[float]:
        try:
            v = float(x)
            return v if v == v else None
        except (TypeError, ValueError):
            return None

    def _mkt_usd(m: Dict[str, Any]) -> float:
        ml = m.get("lp") or {}
        return float(_f(ml.get("baseUSD")) or 0.0) + float(_f(ml.get("quoteUSD")) or 0.0)

    total_liq_usd = sum(_mkt_usd(m) for m in markets)
    if not markets:
        main_market_share_pct: Optional[float] = None
    elif len(markets) == 1:
        main_market_share_pct = 100.0
    elif total_liq_usd > 0:
        main_market_share_pct = round(_mkt_usd(markets[0]) / total_liq_usd * 100.0, 2)
    else:
        main_market_share_pct = 0.0
    lp_mint = (lp.get("lpMint") or lp.get("lp_mint")) if lp else None
    market_type = markets[0].get("marketType") if markets else None
    market_lp_locked = _f(lp.get("lpLockedPct"))
    # RugCheck markets[].lp format: lpLocked / lpUnlocked (raw LP units), lpCurrentSupply, lpMaxSupply, lpLockedUSD.
    # Burned LP (current supply 0 of a non-zero max) is fully locked; derive pct from raw lpLocked/lpUnlocked if pct missing.
    if lp:
        cur, mx = _f(lp.get("lpCurrentSupply")), _f(lp.get("lpMaxSupply"))
        lkd, unl = _f(lp.get("lpLocked")), _f(lp.get("lpUnlocked"))
        derived = None
        if cur is not None and cur == 0 and mx is not None and mx > 0:
            derived = 100.0
        elif lkd is not None and unl is not None and lkd >= 0 and unl >= 0 and (lkd + unl) > 0:
            derived = round(lkd / (lkd + unl) * 100.0, 2)
        if derived is not None and (market_lp_locked is None or derived > market_lp_locked):
            market_lp_locked = derived
    top_lp_locked = _f(d.get("lpLockedPct"))
    dominant = main_market_share_pct is not None and main_market_share_pct >= 50.0
    if dominant and market_lp_locked is not None:
        cands = {k: v for k, v in (("summary", summary_lp_locked), ("top", top_lp_locked), ("main_market", market_lp_locked)) if v is not None}
        lp_locked_source = max(cands, key=lambda k: cands[k])
        effective_lp_locked = cands[lp_locked_source]
    else:
        if summary_lp_locked is not None:
            effective_lp_locked, lp_locked_source = summary_lp_locked, "summary"
        elif top_lp_locked is not None:
            effective_lp_locked, lp_locked_source = top_lp_locked, "top"
        else:
            effective_lp_locked, lp_locked_source = market_lp_locked, ("main_market" if market_lp_locked is not None else None)

    supply = float(t.get("supply") or 0)
    risks = d.get("risks") or []
    creator_bal = float(d.get("creatorBalance") or 0)
    active_exts = _extract_rugcheck_extensions(d.get("token_extensions"))
    raw_ins_net = d.get("insiderNetworks")
    insider_networks = list(raw_ins_net) if isinstance(raw_ins_net, list) else ([] if not raw_ins_net else [raw_ins_net])
    insider_supply_pct = compute_insider_supply_pct(insider_networks, supply)

    return {
        "found": True,
        "mint": mint,
        "symbol": (d.get("tokenMeta") or {}).get("symbol"),
        "creator": d.get("creator"),
        "rugged": bool(d.get("rugged")),
        "risk_score": d.get("score_normalised"),
        "danger": [x.get("name") for x in risks if x.get("level") == "danger"],
        "warn": [x.get("name") for x in risks if x.get("level") == "warn"],
        "lp_locked_pct": effective_lp_locked,
        "summary_lp_locked_pct": summary_lp_locked,
        "market_lp_locked_pct": market_lp_locked,
        "lp_mint": lp_mint,
        "market_type": market_type,
        "main_market_share_pct": main_market_share_pct,
        "lp_locked_source": lp_locked_source,
        "top1_pct": round(float(holders[0].get("pct") or 0), 2) if holders else None,
        "top10_pct": round(sum(float(h.get("pct") or 0) for h in holders[:10]), 2) if holders else None,
        "top10_accounts": [h.get("address") for h in holders[:10] if h.get("address")],
        "dev_pct": round((creator_bal / supply) * 100.0, 3) if supply > 0 else None,
        "insiders": sum(1 for h in holders[:10] if h.get("insider")),
        "graph_insiders": int(d.get("graphInsidersDetected") or 0),
        "insider_networks": insider_networks,
        "insider_networks_count": len(insider_networks),
        "insider_supply_pct": insider_supply_pct,
        "token_extensions": active_exts,
        "fetched_at": time.time(),
    }


def _solana_rpc(method: str, params: list, rpc_url: str = SOLANA_RPC_URL, timeout: float = 12.0) -> Any:
    try:
        resp = SESSION.post(rpc_url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=_to_timeout(timeout))
        resp.raise_for_status()
        d = resp.json()
        if "error" in d:
            raise RuntimeError(f"{method}: {d['error']}")
    except Exception:
        _rpc_note(False)
        raise
    _rpc_note(True)
    return d["result"]



LP_BURN_ADDRS = {"11111111111111111111111111111111", "1nc1nerator11111111111111111111111111111111"}


def check_lp_mint_burned_pct(lp_mint: str, rpc_url: str = SOLANA_RPC_URL, timeout: float = 8.0) -> Optional[float]:
    """On-chain LP burn check. 100.0 if LP supply is 0; else % of supply held by canonical burn addresses. None on any error (fail-closed)."""
    try:
        if not lp_mint:
            return None
        sup = (_solana_rpc("getTokenSupply", [lp_mint], rpc_url=rpc_url, timeout=timeout) or {}).get("value") or {}
        if sup.get("amount") is None:
            return None
        total = int(sup["amount"])
        if total == 0:
            return 100.0
        largest = ((_solana_rpc("getTokenLargestAccounts", [lp_mint], rpc_url=rpc_url, timeout=timeout) or {}).get("value") or [])[:5]
        if not largest:
            return None
        addrs = [a["address"] for a in largest]
        accs = ((_solana_rpc("getMultipleAccounts", [addrs, {"encoding": "jsonParsed"}], rpc_url=rpc_url, timeout=timeout) or {}).get("value") or [])
        burned = 0
        for a, acc in zip(largest, accs):
            if not acc:
                continue
            info = ((acc.get("data") or {}).get("parsed") or {}).get("info") or {}
            if info.get("owner") in LP_BURN_ADDRS or a.get("address") in LP_BURN_ADDRS:
                burned += int(a.get("amount") or 0)
        return round(burned / total * 100.0, 2)
    except Exception:
        return None

def _ui_amount(acc: Optional[Dict[str, Any]]) -> float:
    if not acc:
        return 0.0
    return float((((acc.get("data") or {}).get("parsed") or {}).get("info") or {}).get("tokenAmount", {}).get("uiAmount") or 0.0)


def solana_wallet_balance(owner: str, mint: str, rpc_url: str = SOLANA_RPC_URL) -> float:
    """Sum all SPL token accounts held by owner for mint directly from Solana RPC."""
    res = _solana_rpc("getTokenAccountsByOwner", [owner, {"mint": mint}, {"encoding": "jsonParsed"}], rpc_url=rpc_url)
    return sum(_ui_amount(a.get("account")) for a in (res.get("value") or []))


def solana_multi_balances(token_accounts: List[str], rpc_url: str = SOLANA_RPC_URL) -> Dict[str, float]:
    """Single batched getMultipleAccounts RPC call for up to 10 holder accounts. Closed/null = 0.0."""
    if not token_accounts:
        return {}
    res = _solana_rpc("getMultipleAccounts", [token_accounts, {"encoding": "jsonParsed"}], rpc_url=rpc_url)
    vals = res.get("value") or []
    return {addr: _ui_amount(acc) for addr, acc in zip(token_accounts, vals)}


def solana_token_supply(mint: str, rpc_url: str = SOLANA_RPC_URL) -> float:
    res = _solana_rpc("getTokenSupply", [mint], rpc_url=rpc_url)
    return float((res.get("value") or {}).get("uiAmount") or 0.0)


def solana_wallet_snapshot(mint: str, creator: Optional[str], top10_accounts: List[str], liq_usd: float, rpc_url: str = SOLANA_RPC_URL) -> Dict[str, Any]:
    """Capture dev wallet + top-10 holder balances at exact entry moment for 20s rug-tripwire diffing."""
    total = solana_token_supply(mint, rpc_url=rpc_url)
    dev0 = solana_wallet_balance(creator, mint, rpc_url=rpc_url) if creator else 0.0
    holders0 = solana_multi_balances(top10_accounts[:10], rpc_url=rpc_url) if top10_accounts else {}
    return {
        "mint": mint,
        "creator": creator,
        "dev0": dev0,
        "dev0_pct": round((dev0 / total) * 100.0, 3) if total > 0 else 0.0,
        "holders0": holders0,
        "liq0": float(liq_usd),
        "captured_at": time.time(),
    }

DEXSCREENER_BOOSTS_TOP_URL = "https://api.dexscreener.com/token-boosts/top/v1"
DEXSCREENER_BOOSTS_LATEST_URL = "https://api.dexscreener.com/token-boosts/latest/v1"
DEXSCREENER_PROFILES_LATEST_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
EXCLUDED_MINTS = {
    USDC_MINT,
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "So11111111111111111111111111111111111111112",    # WSOL
}


DEXSCREENER_SEARCH_URL = "https://api.dexscreener.com/latest/dex/search"
MEME_SEARCH_QUERIES = ["pumpswap", "raydium", "meteora", "orca", "pump", "bonk", "meme", "SOL"]
BONDING_CURVE_DEXES = {"pumpfun", "meteoradbc", "moonshot"}
# Majors / stables / wrapped assets that are not memecoins
EXCLUDED_SYMBOLS = {"SOL", "WSOL", "USDC", "USDT", "PYUSD", "USDS", "USDE", "DAI", "WBTC", "CBBTC", "WETH", "ETH",
                    "JUP", "RAY", "ORCA", "KMNO", "JTO", "PYTH", "MSOL", "JITOSOL", "BSOL", "JUPSOL", "INF", "EURC", "USD1"}


def _is_tradeable_meme_pair(p, min_liq):
    if p.get("chainId") != "solana":
        return False
    if str(p.get("dexId") or "").lower() in BONDING_CURVE_DEXES:
        return False
    base = p.get("baseToken") or {}
    if (base.get("address") or "") in EXCLUDED_MINTS:
        return False
    if str(base.get("symbol") or "").strip().upper() in EXCLUDED_SYMBOLS:
        return False
    return float((p.get("liquidity") or {}).get("usd") or 0.0) >= min_liq


def dexscreener_discover_solana_mints(
    anchors: Optional[List[tuple[str, str]]] = None,
    max_mints: int = 30,
    timeout: float = 8.0,
    min_liq_usd: float = 20000.0,
    min_vol_h1_usd: float = 10000.0,
) -> List[Dict[str, Any]]:
    """Discover live, active Solana memecoins: boosts/profiles (chainId==solana) + DEX search pairs.
    Every returned mint is verified to have a real Solana AMM pair (no bonding-curve-only tokens)."""
    raw: Dict[str, Dict[str, Any]] = {}
    for sym, mint in (anchors or []):
        if mint and mint not in EXCLUDED_MINTS:
            raw[mint] = {"mint": mint, "symbol": sym, "source": "anchor"}
    for src_name, url in [("boosts_top", DEXSCREENER_BOOSTS_TOP_URL), ("boosts_latest", DEXSCREENER_BOOSTS_LATEST_URL),
                          ("profiles_latest", DEXSCREENER_PROFILES_LATEST_URL)]:
        try:
            resp = SESSION.get(url, timeout=_to_timeout(timeout))
            items = resp.json() if resp.status_code == 200 else []
            for it in (items if isinstance(items, list) else []):
                if it.get("chainId") != "solana":
                    continue
                mint = str(it.get("tokenAddress") or "").strip()
                if mint and mint not in EXCLUDED_MINTS and mint not in raw:
                    raw[mint] = {"mint": mint, "symbol": None, "source": src_name}
        except Exception:
            continue
    for q in MEME_SEARCH_QUERIES:
        try:
            resp = SESSION.get(DEXSCREENER_SEARCH_URL, params={"q": q}, timeout=_to_timeout(timeout))
            if resp.status_code != 200:
                continue
            for p in (resp.json().get("pairs") or []):
                if not _is_tradeable_meme_pair(p, min_liq_usd):
                    continue
                if float((p.get("volume") or {}).get("h1") or 0.0) < min_vol_h1_usd:
                    continue
                mint = ((p.get("baseToken") or {}).get("address") or "").strip()
                if mint and mint not in raw:
                    raw[mint] = {"mint": mint, "symbol": None, "source": "search:" + q}
        except Exception:
            continue
    batch = dexscreener_tokens_batch(list(raw.keys()), timeout=12.0)
    ranked = []
    for mint, item in raw.items():
        pairs = [p for p in (batch.get(mint) or {}).get("pairs") or [] if _is_tradeable_meme_pair(p, min_liq_usd)]
        if not pairs:
            continue
        vol_h1 = max(float((p.get("volume") or {}).get("h1") or 0.0) for p in pairs)
        ranked.append((item["source"] == "anchor", vol_h1, item))
    ranked.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [t[2] for t in ranked[:max_mints]]


def dexscreener_tokens_batch(mints: List[str], timeout: float = 12.0) -> Dict[str, Dict[str, Any]]:
    """Fetch full DexScreener Solana pair stats for up to 30 mints per batch call."""
    out: Dict[str, Dict[str, Any]] = {}
    clean_mints = [m for m in mints if m]
    for i in range(0, len(clean_mints), 10):
        chunk = clean_mints[i : i + 10]
        url = DEXSCREENER_TOKEN_URL.format(mint=",".join(chunk))
        try:
            resp = SESSION.get(url, timeout=_to_timeout(timeout))
            resp.raise_for_status()
            data = resp.json()
            now = time.time()
            grouped: Dict[str, List[Dict[str, Any]]] = {m: [] for m in chunk}
            for p in (data.get("pairs") or []):
                if p.get("chainId") != "solana":
                    continue
                bmint = ((p.get("baseToken") or {}).get("address") or "").strip()
                if bmint in grouped and str(p.get("dexId") or "").lower() not in BONDING_CURVE_DEXES:
                    grouped[bmint].append(p)
            for m, plist in grouped.items():
                if not plist:
                    # tokens endpoint caps pairs per response; refetch this mint alone
                    try:
                        plist = list(dexscreener_token(m, timeout=_to_timeout(timeout)).get("pairs") or [])
                    except Exception:
                        plist = []
                plist.sort(key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0.0), reverse=True)
                out[m] = {"mint": m, "pairs": plist, "fetched_at": now}
        except Exception:
            for m in chunk:
                try:
                    out[m] = dexscreener_token(m, timeout=_to_timeout(timeout))
                except Exception:
                    out[m] = {"mint": m, "pairs": [], "fetched_at": time.time()}
    return out


# === LIVE VENUE & RECONCILIATION HELPERS ===
JUPITER_SWAP_URL = "https://lite-api.jup.ag/swap/v1/swap"
JUPITER_V6_SWAP_URL = "https://quote-api.jup.ag/v6/swap"


def hl_clearinghouse_state(user: str, timeout: float = 12.0) -> Dict[str, Any]:
    """Fetch live Hyperliquid clearinghouseState (USDC equity, withdrawable, open positions)."""
    raw = hl_post({"type": "clearinghouseState", "user": user}, timeout=_to_timeout(timeout))
    ms = raw.get("marginSummary") or {}
    positions: List[Dict[str, Any]] = []
    for item in (raw.get("assetPositions") or []):
        pos = item.get("position") or {}
        szi = float(pos.get("szi") or 0.0)
        if abs(szi) <= 0.0:
            continue
        positions.append({
            "symbol": str(pos.get("coin") or ""),
            "size": szi,
            "side": "LONG" if szi > 0 else "SHORT",
            "entry_px": float(pos.get("entryPx") or 0.0),
            "position_value_usd": float(pos.get("positionValue") or 0.0),
            "unrealized_pnl_usd": float(pos.get("unrealizedPnl") or 0.0),
            "liquidation_px": float(pos["liquidationPx"]) if pos.get("liquidationPx") else None,
        })
    return {
        "user": user,
        "account_value_usd": float(ms.get("accountValue") or 0.0),
        "withdrawable_usd": float(raw.get("withdrawable") or 0.0),
        "total_ntl_pos_usd": float(ms.get("totalNtlPos") or 0.0),
        "total_margin_used_usd": float(ms.get("totalMarginUsed") or 0.0),
        "positions": positions,
        "fetched_at": time.time(),
        "raw": raw,
    }


def hl_extra_agents(user: str, timeout: float = 12.0) -> List[Dict[str, Any]]:
    """Fetch registered Hyperliquid API agents for user with expiry metadata."""
    from datetime import datetime, timezone
    raw = hl_post({"type": "extraAgents", "user": user}, timeout=_to_timeout(timeout))
    now_ms = int(time.time() * 1000)
    out: List[Dict[str, Any]] = []
    for ag in (raw if isinstance(raw, list) else []):
        valid_ms = int(ag.get("validUntil") or 0)
        iso = datetime.fromtimestamp(valid_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if valid_ms > 0 else None
        out.append({
            "name": ag.get("name"),
            "address": str(ag.get("address") or ""),
            "valid_until_ms": valid_ms,
            "valid_until_utc": iso,
            "is_active": valid_ms > now_ms if valid_ms > 0 else False,
        })
    return out


def hl_open_orders(user: str, timeout: float = 12.0) -> List[Dict[str, Any]]:
    """Fetch live open resting/trigger orders for user on Hyperliquid."""
    raw = hl_post({"type": "frontendOpenOrders", "user": user}, timeout=_to_timeout(timeout))
    return raw if isinstance(raw, list) else []


def hl_order_status_by_cloid(user: str, cloid_hex: str, timeout: float = 12.0) -> Optional[Dict[str, Any]]:
    """Query Hyperliquid orderStatus by 16-byte hex cloid (0x + 32 hex chars)."""
    raw = hl_post({"type": "orderStatus", "user": user, "oid": cloid_hex}, timeout=_to_timeout(timeout))
    if not isinstance(raw, dict):
        return None
    if raw.get("status") == "unknownOid":
        return None
    return raw


def solana_get_slot(rpc_url: str = SOLANA_RPC_URL, timeout: float = 10.0) -> int:
    """Fetch current Solana slot via RPC (Helius when HELIUS_API_KEY is configured)."""
    res = _solana_rpc("getSlot", [], rpc_url=rpc_url, timeout=_to_timeout(timeout))
    return int(res)


def solana_sol_balance(owner: str, rpc_url: str = SOLANA_RPC_URL, timeout: float = 12.0) -> float:
    """Fetch native SOL balance for owner via Solana RPC."""
    res = _solana_rpc("getBalance", [owner, {"commitment": "confirmed"}], rpc_url=rpc_url, timeout=_to_timeout(timeout))
    lamports = int((res or {}).get("value") or 0)
    return lamports / 1_000_000_000.0


def solana_usdc_balance(owner: str, rpc_url: str = SOLANA_RPC_URL) -> float:
    """Fetch SPL USDC balance for owner via Solana RPC."""
    return solana_wallet_balance(owner, USDC_MINT, rpc_url=rpc_url)


def jupiter_swap_transaction(
    quote_response: Dict[str, Any],
    user_public_key: str,
    wrap_and_unwrap_sol: bool = True,
    priority_fee_lamports: Any = "auto",
    timeout: float = 15.0,
) -> Dict[str, Any]:
    """Build an unsigned Jupiter versioned swap transaction from a verified quoteResponse."""
    payload = {
        "quoteResponse": quote_response,
        "userPublicKey": user_public_key,
        "wrapAndUnwrapSol": wrap_and_unwrap_sol,
        "dynamicComputeUnitLimit": True,
        "prioritizationFeeLamports": priority_fee_lamports,
    }
    last_exc: Optional[Exception] = None
    for url in (JUPITER_SWAP_URL, JUPITER_V6_SWAP_URL):
        try:
            resp = SESSION.post(url, json=payload, timeout=_to_timeout(timeout))
            resp.raise_for_status()
            data = resp.json()
            if data.get("swapTransaction"):
                return data
            raise RuntimeError(f"Jupiter swap response missing swapTransaction: {data}")
        except Exception as exc:
            last_exc = exc
    raise RuntimeError(f"Jupiter swap transaction build failed: {last_exc}")


def solana_send_transaction(
    signed_tx_b64: str,
    rpc_url: str = SOLANA_RPC_URL,
    skip_preflight: bool = False,
    timeout: float = 20.0,
) -> str:
    """Submit a base64-encoded signed Solana VersionedTransaction via RPC with preflight enabled by default."""
    opts = {
        "encoding": "base64",
        "skipPreflight": bool(skip_preflight),
        "preflightCommitment": "confirmed",
        "maxRetries": 3,
    }
    sig = _solana_rpc("sendTransaction", [signed_tx_b64, opts], rpc_url=rpc_url, timeout=_to_timeout(timeout))
    return str(sig)


def solana_confirm_signature(
    signature: str,
    rpc_url: str = SOLANA_RPC_URL,
    timeout_s: float = 45.0,
    poll_interval_s: float = 1.5,
) -> Dict[str, Any]:
    """Poll getSignatureStatuses until confirmed/finalized or error/timeout."""
    deadline = time.time() + timeout_s
    last_status: Optional[Dict[str, Any]] = None
    while time.time() < deadline:
        res = _solana_rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}], rpc_url=rpc_url)
        vals = (res or {}).get("value") or [None]
        st = vals[0]
        if st is not None:
            last_status = st
            if st.get("err") is not None:
                return {"confirmed": False, "signature": signature, "error": st.get("err"), "status": st}
            if st.get("confirmationStatus") in ("confirmed", "finalized"):
                return {"confirmed": True, "signature": signature, "confirmation_status": st.get("confirmationStatus"), "slot": st.get("slot"), "status": st}
        time.sleep(poll_interval_s)
    return {"confirmed": False, "signature": signature, "error": "confirmation_timeout", "status": last_status}


# ---- GTD-8: dynamic perp universe + cached 1h trend ----
PERP_CORE_FALLBACK = ["BTC", "ETH", "SOL", "HYPE", "DOGE", "XRP", "SUI", "ARB", "AVAX", "LINK", "BNB", "ADA", "LTC", "AAVE", "ENA"]
_HTF_CACHE: Dict[str, Any] = {}


def hl_perp_universe(by_coin: Dict[str, Dict[str, Any]], size: int = 18, min_vol_usd: float = 20_000_000.0,
                     topup_min_vol_usd: float = 5_000_000.0) -> List[str]:
    """Top-N most liquid HL perps by 24h notional volume (active mark & OI); falls back to the 15-coin core list."""
    try:
        rows = [m for m in (by_coin or {}).values()
                if m.get("day_ntl_vlm", 0) >= min_vol_usd and m.get("mark_px", 0) > 0 and m.get("open_interest", 0) > 0]
        rows.sort(key=lambda m: m["day_ntl_vlm"], reverse=True)
        out = [m["name"] for m in rows[: int(size)]]
        # quiet sessions: top up with the core list (still >= scout's 24h-vol floor)
        if out and len(out) < int(size):
            extra = [m for m in (by_coin or {}).values() if m["name"] not in out and m.get("day_ntl_vlm", 0) >= topup_min_vol_usd
                     and m.get("mark_px", 0) > 0 and m.get("open_interest", 0) > 0]
            core = [m for m in extra if m["name"] in PERP_CORE_FALLBACK]
            core.sort(key=lambda m: m["day_ntl_vlm"], reverse=True)
            out += [m["name"] for m in core[: int(size) - len(out)]]
        if out:
            return out
    except Exception:
        pass
    return [c for c in PERP_CORE_FALLBACK if not by_coin or c in by_coin] or list(PERP_CORE_FALLBACK)


def _ema_series(vals: List[float], n: int) -> List[float]:
    if len(vals) < n or n < 1:
        return []
    k = 2.0 / (n + 1.0)
    e = sum(vals[:n]) / n
    out = [e]
    for v in vals[n:]:
        e = v * k + e * (1.0 - k)
        out.append(e)
    return out


def _ema(vals: List[float], n: int) -> float:
    seq = _ema_series(vals, n)
    return seq[-1] if seq else 0.0


def hl_htf_trend(coin: str, ttl_s: float = 300.0, bars_needed: int = 60) -> Optional[Dict[str, Any]]:
    """Strictly closed 1h close/EMA20 + 3h EMA20 slope (+ EMA50 compat) from candleSnapshot, cached for ttl_s."""
    now = time.time()
    hit = _HTF_CACHE.get(coin)
    if hit and now - hit["fetched_at"] < ttl_s:
        return hit
    try:
        bars = hl_candles(coin, "1h", bars_needed + 4)
        now_ms = int(now * 1000)
        closed_bars: List[Dict[str, Any]] = []
        for b in bars:
            bar_close_ms = b.get("T")
            bar_open_ms = b.get("t")
            if bar_close_ms is not None:
                if int(bar_close_ms) <= now_ms:
                    closed_bars.append(b)
            elif bar_open_ms is not None:
                if (now_ms - int(bar_open_ms)) >= 3_600_000:
                    closed_bars.append(b)
            else:
                closed_bars.append(b)
        closes = [float(b["c"]) for b in closed_bars]
        if len(closes) < 50:
            return None
        ema20_seq = _ema_series(closes, 20)
        if len(ema20_seq) < 4:
            return None
        close_now = closes[-1]
        ema20_now = ema20_seq[-1]
        ema20_prev3 = ema20_seq[-4]
        ema50_now = _ema(closes, 50)
        ema20_slope_bp = round(((ema20_now - ema20_prev3) / ema20_prev3) * 10000.0, 3) if ema20_prev3 > 0 else 0.0
        bullish = close_now > ema20_now and ema20_now > ema20_prev3
        bearish = close_now < ema20_now and ema20_now < ema20_prev3
        trend = "UP" if bullish else ("DOWN" if bearish else "NEUTRAL")
        res = {
            "coin": coin,
            "close": close_now,
            "ema20": ema20_now,
            "ema20_prev3": ema20_prev3,
            "ema20_slope_bp": ema20_slope_bp,
            "ema50": ema50_now,
            "trend": trend,
            "closed_bars_used": True,
            "n": len(closes),
            "fetched_at": now,
        }
        _HTF_CACHE[coin] = res
        return res
    except Exception:
        return None


_BTC_MACRO_CACHE: Dict[str, Any] = {}


def fetch_btc_macro_regime(
    sma_days: int = 20,
    cache_ttl_s: float = 900.0,
    force: bool = False,
    candles_override: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Compute BTC macro regime from Hyperliquid 1d candles vs N-day SMA.

    RISK_ON when btc_close >= smaN, RISK_OFF when btc_close < smaN.
    Fail-safe NEUTRAL on transient fetch error so trading is never blocked.
    """
    now = time.time()
    n = max(2, int(sma_days))
    if (
        not force
        and candles_override is None
        and _BTC_MACRO_CACHE
        and _BTC_MACRO_CACHE.get("sma_days") == n
        and (now - float(_BTC_MACRO_CACHE.get("updated_at") or 0.0)) < float(cache_ttl_s)
    ):
        return dict(_BTC_MACRO_CACHE)

    try:
        bars = candles_override if candles_override is not None else hl_candles("BTC", "1d", lookback_hours=(n + 10) * 24)
        closes = [float(b["c"]) for b in (bars or []) if float(b.get("c") or 0.0) > 0.0]
        if len(closes) < n:
            return {
                "regime": "NEUTRAL",
                "btc_close": round(closes[-1], 2) if closes else None,
                "sma20": None,
                "sma_days": n,
                "updated_at": round(now, 1),
                "error": f"insufficient_bars:{len(closes)}<{n}",
            }
        window = closes[-n:]
        btc_close = window[-1]
        sma_val = sum(window) / float(n)
        regime = "RISK_ON" if btc_close >= sma_val else "RISK_OFF"
        res = {
            "regime": regime,
            "btc_close": round(btc_close, 2),
            "sma20": round(sma_val, 2),
            "sma_days": n,
            "updated_at": round(now, 1),
            "error": None,
        }
        if candles_override is None:
            _BTC_MACRO_CACHE.clear()
            _BTC_MACRO_CACHE.update(res)
        return res
    except Exception as exc:
        return {
            "regime": "NEUTRAL",
            "btc_close": None,
            "sma20": None,
            "sma_days": n,
            "updated_at": round(now, 1),
            "error": f"{type(exc).__name__}",
        }


def macro_regime_size_mult(
    settings: Dict[str, Any],
    lane: str,
    side: str = "LONG",
    regime_info: Optional[Dict[str, Any]] = None,
) -> float:
    """Return position risk/size multiplier based on BTC macro regime."""
    mcfg = (settings or {}).get("macro_regime") or {}
    if not bool(mcfg.get("enabled", True)):
        return 1.0
    if not regime_info or str(regime_info.get("regime") or "").upper() != "RISK_OFF":
        return 1.0
    ln = str(lane or "").lower()
    if ln == "meme":
        return float(mcfg.get("risk_off_meme_mult", 0.5))
    if ln == "perp":
        if str(side or "LONG").upper() == "SHORT":
            return float(mcfg.get("risk_off_short_mult", 1.0))
        return float(mcfg.get("risk_off_long_mult", 0.5))
    return 1.0
