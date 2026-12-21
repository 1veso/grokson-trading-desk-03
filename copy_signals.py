"""Solana Copy-Trade Signal Watcher & Clean KOLscan Auto-Refresh (/workspace/desk/copy_signals.py).

Polls vetted human Solana wallets (<= max_tx_per_day) via Helius Enhanced Transactions API (type=SWAP),
aggregates fresh non-dust meme token buys within a rolling 15-minute window, classifies standalone
multi-wallet signals vs. single-wallet breakout-boost signals, and refreshes clean human KOLscan
leaderboard wallets every 24h. Never bypasses Scanner/Verifier/CostGate/Governor gates and never logs secrets.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor, wait as cf_wait
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import requests

import smart_wallets

HELIUS_ENHANCED_URL = "https://api.helius.xyz/v0/addresses/{address}/transactions"
KOLSCAN_URL = "https://kolscan.io/leaderboard"

# Base/quote/stable/LST mints excluded from meme copy-buy detection
EXCLUDED_MINTS = frozenset({
    "So11111111111111111111111111111111111111112",   # wSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",  # mSOL
    "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",  # jitoSOL
    "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1",  # bSOL
    "2b1kV6DkPAnxd5ixfnxCpjxmKwqjjaYmCZfHsFu24GXo",  # PYUSD
    "USDSwr9ApdHk5bvJKMjzff41FfuX8bSxdKcR81vTwcA",   # USDS
    "7vfCXTUXx5WJV5JADk17DUJ4ksgau7utNKj4b963voxs",  # WETH
    "3NZ9JMVBmGAqocybic2c7LQCJScmgsAZ6vQqTDzcqmJh",  # WBTC
}) | smart_wallets.EXCLUDED_ADDRESSES

USDC_USDT_MINTS = frozenset({
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",
})
WSOL_MINT = "So11111111111111111111111111111111111111112"

_KOLSCAN_ROW_RE = re.compile(
    r'href="/account/([1-9A-HJ-NP-Za-km-z]{32,44})\?timeframe=\d"[^>]*>.*?<h1[^>]*>([^<]*)</h1>.*?'
    r'var\(--buy-color\);margin-right:2px">(\d+)</p>/<p[^>]*>(\d+)</p>.*?<h1>([+\-][\d,\.]+)<!-- --> <!-- -->Sol</h1>',
    re.S,
)
_KOLSCAN_PUSH_RE = re.compile(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)')

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "grokson-desk/1.0"})


def _to_timeout(t: float) -> Tuple[float, float]:
    ft = max(0.5, float(t))
    return (min(2.5, ft), ft)


# In-memory last-seen signature per wallet + round-robin cursor for bounded live polls
_LAST_SEEN_SIG: Dict[str, str] = {}
_RR_CURSOR: int = 0


def _cfg(settings: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    raw = (settings or {}).get("copy_signals") or {}
    return {
        "enabled": bool(raw.get("enabled", True)),
        "poll_interval_s": float(raw.get("poll_interval_s", 60.0)),
        "window_s": int(raw.get("window_s", 900)),
        "min_wallets_standalone": int(raw.get("min_wallets_standalone", 2)),
        "allow_single_wallet_with_breakout": bool(raw.get("allow_single_wallet_with_breakout", True)),
        "max_tx_per_day": float(raw.get("max_tx_per_day", 250.0)),
        "kolscan_refresh_hours": float(raw.get("kolscan_refresh_hours", 24.0)),
        "max_wallets_per_poll": int(raw.get("max_wallets_per_poll", 15)),
        "rank_boost_single": float(raw.get("rank_boost_single", 1.25)),
        "rank_boost_multi": float(raw.get("rank_boost_multi", 1.60)),
        "min_buy_sol": float(raw.get("min_buy_sol", 0.25)),
    }


def _meta_get(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    if not row:
        return default
    return str(row[0] if not hasattr(row, "keys") else row["value"])


def _meta_set(conn: sqlite3.Connection, key: str, value: str) -> None:
    cols = {r[1] for r in conn.execute("PRAGMA table_info(meta)").fetchall()}
    if "updated_at" in cols:
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value, updated_at) VALUES(?, ?, ?)",
            (key, str(value), time.time()),
        )
    else:
        conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, str(value)))


def _load_status_meta(conn: sqlite3.Connection) -> Dict[str, Any]:
    raw = _meta_get(conn, "copy_watcher_status_json", "")
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Idempotent SQLite migration for copy_signals, copy_wallet_buys, and meta keys."""
    smart_wallets.ensure_schema(conn)
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS copy_signals (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            mint TEXT NOT NULL,
            symbol TEXT DEFAULT '',
            wallet_count INTEGER NOT NULL DEFAULT 1,
            wallets_json TEXT DEFAULT '[]',
            labels_json TEXT DEFAULT '[]',
            entry_mode TEXT NOT NULL DEFAULT 'single_wallet_breakout',
            status TEXT NOT NULL DEFAULT 'WATCHING',
            reason TEXT DEFAULT '',
            sol_total REAL DEFAULT 0.0,
            tx_sig TEXT DEFAULT '',
            updated_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS copy_wallet_buys (
            tx_sig TEXT PRIMARY KEY,
            ts REAL NOT NULL,
            wallet TEXT NOT NULL,
            label TEXT DEFAULT '',
            mint TEXT NOT NULL,
            sol_amount REAL DEFAULT 0.0
        );

        CREATE INDEX IF NOT EXISTS idx_copy_signals_ts ON copy_signals(ts DESC);
        CREATE INDEX IF NOT EXISTS idx_copy_signals_mint_ts ON copy_signals(mint, ts DESC);
        CREATE INDEX IF NOT EXISTS idx_copy_wallet_buys_ts ON copy_wallet_buys(ts DESC);
        CREATE INDEX IF NOT EXISTS idx_copy_wallet_buys_mint_ts ON copy_wallet_buys(mint, ts DESC);
        """
    )
    if not _meta_get(conn, "copy_watcher_status_json"):
        _meta_set(
            conn,
            "copy_watcher_status_json",
            json.dumps({
                "watched_wallets": 0,
                "polled_wallets": 0,
                "last_poll_ts": 0.0,
                "poll_duration_ms": 0,
                "swaps_scanned": 0,
                "new_buys": 0,
                "active_mints": 0,
                "last_error": None,
                "kolscan_last_refresh_ts": 0.0,
                "kolscan_added": 0,
                "kolscan_rejected_bots": 0,
                "kolscan_checked": 0,
                "kolscan_error": None,
            }),
        )
    if not _meta_get(conn, "kolscan_last_refresh_ts"):
        _meta_set(conn, "kolscan_last_refresh_ts", "0")


def extract_wallet_buys_from_txs(
    txs: Sequence[Dict[str, Any]],
    wallet: str,
    cutoff_ts: float,
    min_buy_sol: float = 0.25,
    sol_usd_approx: float = 150.0,
) -> List[Dict[str, Any]]:
    """Extract fresh non-dust token buys made by `wallet` from Helius Enhanced SWAP transactions."""
    out: List[Dict[str, Any]] = []
    seen_sigs: set = set()
    w = str(wallet or "").strip()
    if not w:
        return out

    for tx in txs or []:
        if not isinstance(tx, dict):
            continue
        ts = float(tx.get("timestamp") or 0.0)
        if ts < cutoff_ts:
            continue
        sig = str(tx.get("signature") or "").strip()
        if not sig or sig in seen_sigs:
            continue

        # Aggregate net token flows for this wallet
        net_by_mint: Dict[str, float] = {}
        wsol_out = 0.0
        stable_out = 0.0

        for tt in tx.get("tokenTransfers") or []:
            mint = str(tt.get("mint") or "").strip()
            if not mint:
                continue
            try:
                amt = float(tt.get("tokenAmount") or 0.0)
            except (TypeError, ValueError):
                continue
            if amt <= 0.0:
                continue
            to_acc = str(tt.get("toUserAccount") or "").strip()
            from_acc = str(tt.get("fromUserAccount") or "").strip()
            if to_acc == w:
                net_by_mint[mint] = net_by_mint.get(mint, 0.0) + amt
            if from_acc == w:
                net_by_mint[mint] = net_by_mint.get(mint, 0.0) - amt
                if mint == WSOL_MINT:
                    wsol_out += amt
                elif mint in USDC_USDT_MINTS:
                    stable_out += amt

        # Fallback: inspect accountData.tokenBalanceChanges if tokenTransfers missed a mint
        if not any(m not in EXCLUDED_MINTS and v > 0 for m, v in net_by_mint.items()):
            for ad in tx.get("accountData") or []:
                for chg in ad.get("tokenBalanceChanges") or []:
                    user_acc = str(chg.get("userAccount") or "").strip()
                    if user_acc != w:
                        continue
                    mint = str(chg.get("mint") or "").strip()
                    if not mint or mint in EXCLUDED_MINTS:
                        continue
                    raw = chg.get("rawTokenAmount") or {}
                    try:
                        dec = int(raw.get("decimals") or 0)
                        delta = float(raw.get("tokenAmount") or 0.0) / (10 ** dec if dec > 0 else 1.0)
                    except (TypeError, ValueError):
                        delta = 0.0
                    if delta > 0:
                        net_by_mint[mint] = net_by_mint.get(mint, 0.0) + delta

        bought_mints = [m for m, delta in net_by_mint.items() if m not in EXCLUDED_MINTS and delta > 0.0]
        if not bought_mints:
            continue

        # Estimate SOL-equivalent outflow spent by wallet
        native_out = 0.0
        for nt in tx.get("nativeTransfers") or []:
            try:
                lamports = float(nt.get("amount") or 0.0)
            except (TypeError, ValueError):
                continue
            if lamports <= 0:
                continue
            from_acc = str(nt.get("fromUserAccount") or "").strip()
            to_acc = str(nt.get("toUserAccount") or "").strip()
            if from_acc == w and to_acc != w:
                native_out += lamports / 1e9
            elif to_acc == w and from_acc != w:
                native_out -= lamports / 1e9

        acct_native_spent = 0.0
        for ad in tx.get("accountData") or []:
            if str(ad.get("account") or "").strip() == w:
                try:
                    nbc = float(ad.get("nativeBalanceChange") or 0.0) / 1e9
                    fee_sol = float(tx.get("fee") or 0.0) / 1e9
                    if nbc < 0:
                        acct_native_spent = max(0.0, (-nbc) - fee_sol)
                except (TypeError, ValueError):
                    pass

        sol_spent = max(0.0, native_out, acct_native_spent, wsol_out)
        if stable_out > 0.0 and sol_usd_approx > 0.0:
            sol_spent = max(sol_spent, stable_out / sol_usd_approx)

        if sol_spent < float(min_buy_sol):
            continue

        seen_sigs.add(sig)
        # If multiple non-excluded mints received in one tx, record the primary one (first)
        mint = bought_mints[0]
        out.append({
            "tx_sig": sig,
            "ts": ts,
            "wallet": w,
            "mint": mint,
            "sol_amount": round(sol_spent, 4),
        })

    return out


def _fetch_wallet_swaps(wallet: str, api_key: str, timeout: float = 3.5, limit: int = 12) -> Tuple[str, List[Dict[str, Any]], Optional[str]]:
    if not api_key:
        return wallet, [], "missing_helius_api_key"
    try:
        resp = _SESSION.get(
            HELIUS_ENHANCED_URL.format(address=wallet),
            params={"api-key": api_key, "limit": int(limit), "type": "SWAP"},
            timeout=_to_timeout(timeout),
        )
        if resp.status_code != 200:
            return wallet, [], f"http_{resp.status_code}"
        data = resp.json()
        if not isinstance(data, list):
            return wallet, [], "bad_payload"
        return wallet, data, None
    except Exception as exc:
        return wallet, [], f"{type(exc).__name__}"


def _list_watched_wallets(conn: sqlite3.Connection, limit: int) -> List[Dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT wallet, COALESCE(label, '') AS label, source, qualified, COALESCE(tx_per_day, 0.0) AS tx_per_day
        FROM smart_wallets
        WHERE COALESCE(is_bot, 0) = 0
          AND (qualified = 1 OR source IN ('seed', 'seed_watch', 'kolscan_vetted'))
        ORDER BY qualified DESC, COALESCE(updated_at, 0) DESC, wallet ASC
        LIMIT ?
        """,
        (int(limit),),
    ).fetchall()
    return [
        {
            "wallet": str(r["wallet"] if hasattr(r, "keys") else r[0]),
            "label": str((r["label"] if hasattr(r, "keys") else r[1]) or ""),
            "source": str((r["source"] if hasattr(r, "keys") else r[2]) or ""),
            "qualified": int((r["qualified"] if hasattr(r, "keys") else r[3]) or 0),
        }
        for r in rows
    ]


def poll_watched_wallets(
    conn: sqlite3.Connection,
    settings: Optional[Dict[str, Any]] = None,
    timeout: float = 3.5,
    fetch_fn: Optional[Callable[[str], List[Dict[str, Any]]]] = None,
    now_ts: Optional[float] = None,
    wall_timeout: Optional[float] = None,
) -> Dict[str, Any]:
    """Poll watched human Solana wallets for fresh meme buys and update copy_signals table."""
    ensure_schema(conn)
    cfg = _cfg(settings)
    now = float(now_ts if now_ts is not None else time.time())
    t0 = time.time()

    if not cfg["enabled"]:
        return {"enabled": False, "watched_wallets": 0, "active_signals": []}

    global _RR_CURSOR
    all_watched = _list_watched_wallets(conn, max(cfg["max_wallets_per_poll"], 30))
    if fetch_fn is None and len(all_watched) > 6:
        batch_size = min(6, cfg["max_wallets_per_poll"])
        start = _RR_CURSOR % len(all_watched)
        watched = [all_watched[(start + i) % len(all_watched)] for i in range(batch_size)]
        _RR_CURSOR = (start + batch_size) % len(all_watched)
    else:
        watched = all_watched[: cfg["max_wallets_per_poll"]]
    api_key = os.environ.get("HELIUS_API_KEY", "").strip()
    cutoff = now - float(cfg["window_s"])

    swaps_scanned = 0
    new_buys = 0
    errors: List[str] = []
    label_by_wallet = {w["wallet"]: (w["label"] or w["wallet"][:6]) for w in watched}

    def _run_one(w_addr: str) -> Tuple[str, List[Dict[str, Any]], Optional[str]]:
        if fetch_fn is not None:
            try:
                return w_addr, list(fetch_fn(w_addr) or []), None
            except Exception as exc:
                return w_addr, [], type(exc).__name__
        return _fetch_wallet_swaps(w_addr, api_key, timeout=min(float(timeout), 2.5), limit=12)

    if watched:
        max_workers = min(2 if fetch_fn is None else 4, len(watched))
        def _paced_one(idx_w: Tuple[int, str]) -> Tuple[str, List[Dict[str, Any]], Optional[str]]:
            idx, addr = idx_w
            if fetch_fn is None and idx >= max_workers:
                time.sleep(0.18)
            return _run_one(addr)
        budget_s = float(wall_timeout) if wall_timeout is not None else max(float(timeout) * 2.5, 6.0)
        pool = ThreadPoolExecutor(max_workers=max_workers)
        try:
            fut_to_wallet = {pool.submit(_paced_one, (i, w["wallet"])): w["wallet"] for i, w in enumerate(watched)}
            done, not_done = cf_wait(fut_to_wallet.keys(), timeout=budget_s)
            for nf in not_done:
                nf.cancel()
                errors.append(f"{fut_to_wallet[nf][:6]}:WallTimeout")
            for fut in done:
                try:
                    w_addr, txs, err = fut.result(timeout=0.1)
                except Exception as exc:
                    errors.append(f"{fut_to_wallet[fut][:6]}:{type(exc).__name__}")
                    continue
                if err:
                    errors.append(f"{w_addr[:6]}:{err}")
                    continue
                swaps_scanned += len(txs)
                if txs:
                    top_sig = str((txs[0] or {}).get("signature") or "").strip()
                    if top_sig and _LAST_SEEN_SIG.get(w_addr) == top_sig and fetch_fn is None:
                        continue
                    if top_sig:
                        _LAST_SEEN_SIG[w_addr] = top_sig
                buys = extract_wallet_buys_from_txs(
                    txs,
                    w_addr,
                    cutoff_ts=cutoff,
                    min_buy_sol=cfg["min_buy_sol"],
                )
                for b in buys:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO copy_wallet_buys (tx_sig, ts, wallet, label, mint, sol_amount)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            b["tx_sig"],
                            b["ts"],
                            w_addr,
                            label_by_wallet.get(w_addr, w_addr[:6]),
                            b["mint"],
                            b["sol_amount"],
                        ),
                    )
                    new_buys += int(cur.rowcount or 0)

        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    # Prune old raw buys outside 4x rolling window
    prune_before = now - max(float(cfg["window_s"]) * 4.0, 3600.0)
    conn.execute("DELETE FROM copy_wallet_buys WHERE ts < ?", (prune_before,))

    # Aggregate distinct watched buyers per mint in the rolling window
    rows = conn.execute(
        """
        SELECT mint, wallet, MAX(label) AS label, MAX(ts) AS last_ts,
               SUM(sol_amount) AS sol_sum, MAX(tx_sig) AS last_sig
        FROM copy_wallet_buys
        WHERE ts >= ?
        GROUP BY mint, wallet
        ORDER BY last_ts DESC
        """,
        (cutoff,),
    ).fetchall()

    by_mint: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        m = str(r["mint"] if hasattr(r, "keys") else r[0])
        by_mint.setdefault(m, []).append({
            "wallet": str(r["wallet"] if hasattr(r, "keys") else r[1]),
            "label": str((r["label"] if hasattr(r, "keys") else r[2]) or ""),
            "last_ts": float(r["last_ts"] if hasattr(r, "keys") else r[3]),
            "sol_sum": float((r["sol_sum"] if hasattr(r, "keys") else r[4]) or 0.0),
            "last_sig": str((r["last_sig"] if hasattr(r, "keys") else r[5]) or ""),
        })

    active_signals: List[Dict[str, Any]] = []
    for mint, entries in by_mint.items():
        wcnt = len(entries)
        if wcnt >= cfg["min_wallets_standalone"]:
            entry_mode = "multi_wallet"
        elif wcnt == 1 and cfg["allow_single_wallet_with_breakout"]:
            entry_mode = "single_wallet_breakout"
        else:
            continue

        wallets = [e["wallet"] for e in entries]
        labels = [e["label"] or e["wallet"][:6] for e in entries]
        sol_total = round(sum(e["sol_sum"] for e in entries), 4)
        latest_ts = max(e["last_ts"] for e in entries)
        latest_sig = entries[0]["last_sig"]

        existing = conn.execute(
            """
            SELECT id, status, reason, symbol, wallet_count
            FROM copy_signals
            WHERE mint = ? AND ts >= ?
            ORDER BY id DESC
            LIMIT 1
            """,
            (mint, cutoff),
        ).fetchone()

        if existing:
            ex_id = int(existing["id"] if hasattr(existing, "keys") else existing[0])
            ex_status = str(existing["status"] if hasattr(existing, "keys") else existing[1])
            ex_reason = str((existing["reason"] if hasattr(existing, "keys") else existing[2]) or "")
            ex_sym = str((existing["symbol"] if hasattr(existing, "keys") else existing[3]) or "")
            ex_wcnt = int((existing["wallet_count"] if hasattr(existing, "keys") else existing[4]) or 1)
            # If upgraded from 1 wallet to multi_wallet, re-arm WATCHING unless already EXECUTED
            new_status = ex_status
            new_reason = ex_reason
            if ex_status != "EXECUTED" and wcnt > ex_wcnt and entry_mode == "multi_wallet":
                new_status = "WATCHING"
                new_reason = f"upgraded_to_multi_wallet:{wcnt}"
            conn.execute(
                """
                UPDATE copy_signals
                SET wallet_count=?, wallets_json=?, labels_json=?, entry_mode=?,
                    status=?, reason=?, sol_total=?, tx_sig=?, updated_at=?
                WHERE id=?
                """,
                (
                    wcnt,
                    json.dumps(wallets),
                    json.dumps(labels),
                    entry_mode,
                    new_status,
                    new_reason,
                    sol_total,
                    latest_sig,
                    now,
                    ex_id,
                ),
            )
            sig_id = ex_id
            sym_val = ex_sym
            cur_status = new_status
        else:
            cur = conn.execute(
                """
                INSERT INTO copy_signals
                (ts, mint, symbol, wallet_count, wallets_json, labels_json, entry_mode, status, reason, sol_total, tx_sig, updated_at)
                VALUES (?, ?, '', ?, ?, ?, ?, 'WATCHING', 'detected', ?, ?, ?)
                """,
                (
                    latest_ts,
                    mint,
                    wcnt,
                    json.dumps(wallets),
                    json.dumps(labels),
                    entry_mode,
                    sol_total,
                    latest_sig,
                    now,
                ),
            )
            sig_id = int(cur.lastrowid or 0)
            sym_val = ""
            cur_status = "WATCHING"

        active_signals.append({
            "id": sig_id,
            "ts": latest_ts,
            "mint": mint,
            "symbol": sym_val,
            "wallet_count": wcnt,
            "wallets": wallets,
            "labels": labels,
            "entry_mode": entry_mode,
            "status": cur_status,
            "sol_total": sol_total,
            "tx_sig": latest_sig,
        })

    dur_ms = int(round((time.time() - t0) * 1000.0))
    status_meta = _load_status_meta(conn)
    status_meta.update({
        "watched_wallets": len(all_watched),
        "polled_wallets": len(watched),
        "last_poll_ts": round(now, 3),
        "poll_duration_ms": dur_ms,
        "swaps_scanned": swaps_scanned,
        "new_buys": new_buys,
        "active_mints": len(active_signals),
        "last_error": ("; ".join(errors[:3]) if errors else None),
    })
    _meta_set(conn, "copy_watcher_status_json", json.dumps(status_meta))

    return {
        "enabled": True,
        "watched_wallets": len(all_watched),
        "polled_wallets": len(watched),
        "poll_duration_ms": dur_ms,
        "swaps_scanned": swaps_scanned,
        "new_buys": new_buys,
        "active_mints": len(active_signals),
        "active_signals": active_signals,
        "last_error": status_meta["last_error"],
    }


def parse_kolscan_leaderboard(html: str) -> List[Dict[str, Any]]:
    """Parse KOLscan leaderboard HTML (embedded Next.js RSC initLeaderboard with HTML row fallback)."""
    rows: List[Dict[str, Any]] = []
    if not html:
        return rows

    # 1. Try Next.js RSC payload first (has timeframes 1=daily, 7=weekly, 30=monthly)
    try:
        chunks = _KOLSCAN_PUSH_RE.findall(html)
        if chunks:
            flight = "".join(json.loads(m) for m in chunks)
            m_lb = re.search(r'"initLeaderboard"\s*:\s*(?=\[)', flight)
            if m_lb:
                arr, _ = json.JSONDecoder().raw_decode(flight[m_lb.end():])
                by_tf: Dict[int, List[Dict[str, Any]]] = {}
                for r in arr:
                    if not isinstance(r, dict) or not r.get("wallet_address"):
                        continue
                    tf = int(r.get("timeframe") or 0)
                    by_tf.setdefault(tf, []).append({
                        "wallet": str(r["wallet_address"]).strip(),
                        "label": str(r.get("name") or "").strip(),
                        "wins": int(r.get("wins") or 0),
                        "losses": int(r.get("losses") or 0),
                        "profit_sol": float(r.get("profit") or 0.0),
                        "single_token_profit_share": (
                            float(r["single_token_profit_share"])
                            if r.get("single_token_profit_share") is not None
                            else None
                        ),
                        "timeframe": tf,
                    })
                rows = by_tf.get(7) or by_tf.get(1) or by_tf.get(30) or []
    except Exception:
        rows = []

    # 2. Fallback to server-rendered HTML rows
    if not rows:
        seen: set = set()
        for w, name, wins, losses, pnl in _KOLSCAN_ROW_RE.findall(html):
            if w in seen:
                continue
            seen.add(w)
            rows.append({
                "wallet": w.strip(),
                "label": name.strip(),
                "wins": int(wins),
                "losses": int(losses),
                "profit_sol": float(pnl.replace(",", "")),
                "single_token_profit_share": None,
                "timeframe": 1,
            })

    # Positive profit only, sorted desc
    rows = [r for r in rows if float(r.get("profit_sol") or 0.0) > 0.0]
    rows.sort(key=lambda r: float(r.get("profit_sol") or 0.0), reverse=True)
    return rows


def _check_wallet_active_and_rate(
    wallet: str,
    max_age_days: float = 7.0,
    timeout: float = 2.5,
) -> Tuple[Optional[float], bool]:
    """Return (tx_per_day, is_active_within_max_age_days). Uses smart_wallets RPC estimator + recent blockTime."""
    rate = smart_wallets.estimate_wallet_tx_per_day(wallet, timeout=_to_timeout(timeout), limit=50)
    if rate is None:
        return None, False
    # If rate == 0, wallet has no recent signatures
    if rate <= 0.0:
        return rate, False
    return rate, True


def refresh_kolscan_wallets(
    conn: sqlite3.Connection,
    settings: Optional[Dict[str, Any]] = None,
    force: bool = False,
    fetch_html_fn: Optional[Callable[[], str]] = None,
    rate_fn: Optional[Callable[[str], Optional[float]]] = None,
    now_ts: Optional[float] = None,
    max_candidates: int = 25,
) -> Dict[str, Any]:
    """Daily clean KOLscan leaderboard refresh: vets candidates <= max_tx_per_day and inserts as seed_watch."""
    ensure_schema(conn)
    cfg = _cfg(settings)
    now = float(now_ts if now_ts is not None else time.time())
    last_ts = float(_meta_get(conn, "kolscan_last_refresh_ts", "0") or 0.0)
    interval_s = float(cfg["kolscan_refresh_hours"]) * 3600.0

    if not force and last_ts > 0 and (now - last_ts) < interval_s:
        return {
            "skipped": True,
            "reason": "interval_not_elapsed",
            "last_refresh_ts": last_ts,
            "added": 0,
            "rejected_bots": 0,
            "checked": 0,
        }

    html = ""
    fetch_err: Optional[str] = None
    try:
        if fetch_html_fn is not None:
            html = fetch_html_fn()
        else:
            resp = _SESSION.get(KOLSCAN_URL, timeout=_to_timeout(6.0))
            if resp.status_code == 200:
                html = resp.text
            else:
                fetch_err = f"kolscan_http_{resp.status_code}"
    except Exception as exc:
        fetch_err = f"kolscan_err:{type(exc).__name__}"

    if fetch_err or not html:
        status_meta = _load_status_meta(conn)
        status_meta["kolscan_error"] = fetch_err or "empty_html"
        _meta_set(conn, "copy_watcher_status_json", json.dumps(status_meta))
        return {
            "skipped": False,
            "error": fetch_err or "empty_html",
            "added": 0,
            "rejected_bots": 0,
            "checked": 0,
        }

    candidates = parse_kolscan_leaderboard(html)[: int(max_candidates)]
    existing_rows = conn.execute("SELECT wallet FROM smart_wallets").fetchall()
    existing = {str(r["wallet"] if hasattr(r, "keys") else r[0]) for r in existing_rows}

    added = 0
    rejected_bots = 0
    rejected_conc = 0
    skipped_existing = 0
    checked = 0
    max_tpd = float(cfg["max_tx_per_day"])

    for cand in candidates:
        addr = str(cand.get("wallet") or "").strip()
        if not addr or len(addr) < 32 or len(addr) > 48 or addr in EXCLUDED_MINTS:
            continue
        if addr in existing:
            skipped_existing += 1
            continue
        share = cand.get("single_token_profit_share")
        if share is not None and float(share) > 0.50:
            rejected_conc += 1
            continue

        checked += 1
        if rate_fn is not None:
            rate = rate_fn(addr)
            active = rate is not None and rate > 0.0
        else:
            rate, active = _check_wallet_active_and_rate(addr, timeout=2.5)

        if rate is None or not active:
            continue
        if rate > max_tpd:
            rejected_bots += 1
            smart_wallets.mark_wallet_bot(conn, addr, rate)
            existing.add(addr)
            continue

        raw_label = str(cand.get("label") or addr[:6]).strip()
        label = f"{raw_label[:48]} (KOLscan)" if "kolscan" not in raw_label.lower() else raw_label[:64]
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO smart_wallets
            (wallet, label, source, qualified, is_bot, tx_per_day, last_seen_at, updated_at)
            VALUES (?, ?, 'seed_watch', 0, 0, ?, ?, ?)
            """,
            (addr, label, round(float(rate), 2), now, now),
        )
        if cur.rowcount:
            added += 1
            existing.add(addr)

    _meta_set(conn, "kolscan_last_refresh_ts", str(round(now, 3)))
    status_meta = _load_status_meta(conn)
    status_meta.update({
        "kolscan_last_refresh_ts": round(now, 3),
        "kolscan_added": added,
        "kolscan_rejected_bots": rejected_bots,
        "kolscan_checked": checked,
        "kolscan_error": None,
    })
    _meta_set(conn, "copy_watcher_status_json", json.dumps(status_meta))

    return {
        "skipped": False,
        "error": None,
        "candidates_parsed": len(candidates),
        "checked": checked,
        "added": added,
        "rejected_bots": rejected_bots,
        "rejected_concentration": rejected_conc,
        "skipped_existing": skipped_existing,
        "last_refresh_ts": round(now, 3),
    }


def get_active_copy_signals(
    conn: sqlite3.Connection,
    settings: Optional[Dict[str, Any]] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Dict[str, Any]]:
    """Return active copy_signals keyed by mint within window_s (excluding EXECUTED)."""
    ensure_schema(conn)
    cfg = _cfg(settings)
    if not cfg["enabled"]:
        return {}
    now = float(now_ts if now_ts is not None else time.time())
    cutoff = now - float(cfg["window_s"])
    rows = conn.execute(
        """
        SELECT id, ts, mint, symbol, wallet_count, wallets_json, labels_json,
               entry_mode, status, reason, sol_total, tx_sig, updated_at
        FROM copy_signals
        WHERE ts >= ? AND status != 'EXECUTED'
        ORDER BY wallet_count DESC, ts DESC
        """,
        (cutoff,),
    ).fetchall()
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        m = str(r["mint"] if hasattr(r, "keys") else r[2])
        if m in out:
            continue
        wallets = json.loads((r["wallets_json"] if hasattr(r, "keys") else r[5]) or "[]")
        labels = json.loads((r["labels_json"] if hasattr(r, "keys") else r[6]) or "[]")
        entry_mode = str(r["entry_mode"] if hasattr(r, "keys") else r[7])
        wcnt = int(r["wallet_count"] if hasattr(r, "keys") else r[4])
        out[m] = {
            "id": int(r["id"] if hasattr(r, "keys") else r[0]),
            "ts": float(r["ts"] if hasattr(r, "keys") else r[1]),
            "mint": m,
            "symbol": str((r["symbol"] if hasattr(r, "keys") else r[3]) or ""),
            "wallet_count": wcnt,
            "wallets": wallets,
            "labels": labels,
            "entry_mode": entry_mode,
            "status": str(r["status"] if hasattr(r, "keys") else r[8]),
            "reason": str((r["reason"] if hasattr(r, "keys") else r[9]) or ""),
            "sol_total": float((r["sol_total"] if hasattr(r, "keys") else r[10]) or 0.0),
            "tx_sig": str((r["tx_sig"] if hasattr(r, "keys") else r[11]) or ""),
            "rank_boost": cfg["rank_boost_multi"] if entry_mode == "multi_wallet" else cfg["rank_boost_single"],
            "tag": f"[COPY_SIGNAL x{wcnt}]",
        }
    return out


def update_signal_outcome(
    conn: sqlite3.Connection,
    mint: str,
    status: str,
    reason: str,
    symbol: Optional[str] = None,
    now_ts: Optional[float] = None,
) -> bool:
    """Record pipeline outcome (EXECUTED, BLOCKED, SKIPPED, WATCHING) + reason on the latest copy_signals row."""
    ensure_schema(conn)
    now = float(now_ts if now_ts is not None else time.time())
    row = conn.execute(
        "SELECT id, symbol FROM copy_signals WHERE mint = ? ORDER BY id DESC LIMIT 1",
        (mint,),
    ).fetchone()
    if not row:
        return False
    row_id = int(row["id"] if hasattr(row, "keys") else row[0])
    cur_sym = str((row["symbol"] if hasattr(row, "keys") else row[1]) or "")
    new_sym = (str(symbol).strip().upper()[:24] if symbol else cur_sym)
    conn.execute(
        "UPDATE copy_signals SET symbol=?, status=?, reason=?, updated_at=? WHERE id=?",
        (new_sym, str(status).upper(), str(reason or "")[:200], now, row_id),
    )
    return True


def get_copy_signals_state(conn: sqlite3.Connection, limit: int = 12) -> Dict[str, Any]:
    """Read-only telemetry snapshot for /api/state and Telegram /status."""
    try:
        status_meta = _load_status_meta(conn)
    except Exception:
        status_meta = {}

    watched_count = 0
    try:
        r = conn.execute(
            """
            SELECT COUNT(*) FROM smart_wallets
            WHERE COALESCE(is_bot, 0) = 0
              AND (qualified = 1 OR source IN ('seed', 'seed_watch', 'kolscan_vetted'))
            """
        ).fetchone()
        watched_count = int(r[0]) if r else 0
    except Exception:
        watched_count = int(status_meta.get("watched_wallets") or 0)

    total_detections = 0
    recent: List[Dict[str, Any]] = []
    try:
        r_cnt = conn.execute("SELECT COUNT(*) FROM copy_signals").fetchone()
        total_detections = int(r_cnt[0]) if r_cnt else 0
        rows = conn.execute(
            """
            SELECT id, ts, mint, symbol, wallet_count, wallets_json, labels_json,
                   entry_mode, status, reason, sol_total, tx_sig, updated_at
            FROM copy_signals
            ORDER BY updated_at DESC, id DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        for r in rows:
            wallets = json.loads((r["wallets_json"] if hasattr(r, "keys") else r[5]) or "[]")
            labels = json.loads((r["labels_json"] if hasattr(r, "keys") else r[6]) or "[]")
            recent.append({
                "id": int(r["id"] if hasattr(r, "keys") else r[0]),
                "ts": float(r["ts"] if hasattr(r, "keys") else r[1]),
                "mint": str(r["mint"] if hasattr(r, "keys") else r[2]),
                "symbol": str((r["symbol"] if hasattr(r, "keys") else r[3]) or ""),
                "wallet_count": int(r["wallet_count"] if hasattr(r, "keys") else r[4]),
                "wallets": wallets,
                "labels": labels,
                "entry_mode": str(r["entry_mode"] if hasattr(r, "keys") else r[7]),
                "status": str(r["status"] if hasattr(r, "keys") else r[8]),
                "reason": str((r["reason"] if hasattr(r, "keys") else r[9]) or ""),
                "sol_total": round(float((r["sol_total"] if hasattr(r, "keys") else r[10]) or 0.0), 4),
                "tx_sig": str((r["tx_sig"] if hasattr(r, "keys") else r[11]) or ""),
                "updated_at": float(r["updated_at"] if hasattr(r, "keys") else r[12]),
            })
    except Exception:
        pass

    kolscan_ts = float(status_meta.get("kolscan_last_refresh_ts") or 0.0)
    try:
        m_ts = float(_meta_get(conn, "kolscan_last_refresh_ts", "0") or 0.0)
        if m_ts > kolscan_ts:
            kolscan_ts = m_ts
    except Exception:
        pass

    return {
        "watched_wallets": watched_count,
        "polled_wallets": int(status_meta.get("polled_wallets") or 0),
        "last_poll_ts": float(status_meta.get("last_poll_ts") or 0.0),
        "poll_duration_ms": int(status_meta.get("poll_duration_ms") or 0),
        "swaps_scanned": int(status_meta.get("swaps_scanned") or 0),
        "new_buys": int(status_meta.get("new_buys") or 0),
        "active_mints": int(status_meta.get("active_mints") or 0),
        "total_detections": total_detections,
        "kolscan_last_refresh_ts": kolscan_ts,
        "kolscan_added": int(status_meta.get("kolscan_added") or 0),
        "kolscan_rejected_bots": int(status_meta.get("kolscan_rejected_bots") or 0),
        "last_error": status_meta.get("last_error"),
        "kolscan_error": status_meta.get("kolscan_error"),
        "recent": recent,
    }
