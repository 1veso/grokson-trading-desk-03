"""Solana Smart-Wallet Confluence & Auto-Scoring Module (Helius Enhanced Swap API + SQLite).

Tracks distinct on-chain buyer wallets within a rolling 15-minute window for Solana meme candidates,
filters out high-frequency spam/MEV/copy-bot wallets (>max_tx_per_day), seeds clean human watch wallets,
maintains a persistent scored smart_wallets ledger, and graduates consistently profitable wallets
to qualified=1 (20+ closed trades, >=55% win rate, net profitable, <=50% single-token profit share).
Never logs API keys or private keys.
"""
from __future__ import annotations

import json
import os
import sqlite3
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

import requests

HELIUS_ENHANCED_URL = "https://api.helius.xyz/v0/addresses/{address}/transactions"

# Clean human seed watch wallets (tracked with source='seed_watch', qualified=0 until they graduate).
DEFAULT_SEED_WATCH_WALLETS: Tuple[Dict[str, str], ...] = (
    {"wallet": "DEdEW3SMPU2dCfXEcgj2YppmX9H3bnMDJaU4ctn2BQDQ", "label": "King Solomon"},
    {"wallet": "8MaVa9kdt3NW4Q5HyNAm1X5LbR8PQRVDc1W8NMVK88D5", "label": "Daumen"},
    {"wallet": "95TWoKkvv2z85EXBzd2z6NwbxH2f54AvwuCA9x3NoKep", "label": "Killua"},
)

# Known Solana system, token, and DEX router/program addresses to exclude from buyer wallets.
EXCLUDED_ADDRESSES = frozenset({
    "11111111111111111111111111111111",
    "1nc1nerator11111111111111111111111111111111",
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
    "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
    "ComputeBudget111111111111111111111111111111",
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",
    "JUP4Fb2cqiRUcaTHdrPC8h2gNsA2ETXiPDD33WcGuJB",
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",
    "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C",
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
    "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",
    "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
    "So11111111111111111111111111111111111111112",
})

_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "grokson-desk/1.0"})


def _to_timeout(t: float) -> Tuple[float, float]:
    ft = max(0.5, float(t))
    return (min(2.5, ft), ft)


# In-memory TTL cache for wallet tx/day estimates: wallet -> (tx_per_day, fetched_at)
_WALLET_RATE_CACHE: Dict[str, Tuple[float, float]] = {}
_WALLET_RATE_TTL_S = 1800.0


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


def seed_watch_wallets(
    conn: sqlite3.Connection,
    wallets: Sequence[Dict[str, str]] = DEFAULT_SEED_WATCH_WALLETS,
) -> int:
    """Idempotently seed clean human watch wallets with source='seed_watch' and qualified=0."""
    now = time.time()
    added = 0
    for item in wallets:
        addr = str(item.get("wallet") or "").strip()
        if not addr or len(addr) < 32 or len(addr) > 48 or addr in EXCLUDED_ADDRESSES:
            continue
        label = str(item.get("label") or "")[:64]
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO smart_wallets
            (wallet, label, source, qualified, is_bot, last_seen_at, updated_at)
            VALUES (?, ?, 'seed_watch', 0, 0, ?, ?)
            """,
            (addr, label, now, now),
        )
        added += int(cur.rowcount or 0)
    return added


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Safe idempotent migration creating smart_wallets and wallet_confluence_log + default seed_watch wallets."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS smart_wallets (
            wallet TEXT PRIMARY KEY,
            label TEXT DEFAULT '',
            source TEXT DEFAULT 'observed',
            closed_trades INTEGER DEFAULT 0,
            wins INTEGER DEFAULT 0,
            win_rate REAL DEFAULT 0.0,
            net_pnl_usd REAL DEFAULT 0.0,
            max_single_token_share REAL DEFAULT 0.0,
            token_pnl_json TEXT DEFAULT '{}',
            qualified INTEGER DEFAULT 0,
            is_bot INTEGER DEFAULT 0,
            tx_per_day REAL DEFAULT 0.0,
            last_seen_at REAL,
            updated_at REAL
        );

        CREATE TABLE IF NOT EXISTS wallet_confluence_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            ts REAL NOT NULL,
            symbol TEXT NOT NULL,
            mint TEXT NOT NULL,
            window_min INTEGER NOT NULL,
            distinct_buyers INTEGER NOT NULL,
            smart_hits INTEGER NOT NULL,
            smart_wallets_json TEXT DEFAULT '[]',
            passed INTEGER NOT NULL,
            note TEXT DEFAULT ''
        );

        CREATE INDEX IF NOT EXISTS idx_wcl_ts ON wallet_confluence_log(ts DESC);
        CREATE INDEX IF NOT EXISTS idx_sw_qualified ON smart_wallets(qualified, source);
        """
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(smart_wallets)").fetchall()}
    if "token_pnl_json" not in cols:
        conn.execute("ALTER TABLE smart_wallets ADD COLUMN token_pnl_json TEXT DEFAULT '{}'")
    if "is_bot" not in cols:
        conn.execute("ALTER TABLE smart_wallets ADD COLUMN is_bot INTEGER DEFAULT 0")
    if "tx_per_day" not in cols:
        conn.execute("ALTER TABLE smart_wallets ADD COLUMN tx_per_day REAL DEFAULT 0.0")
    seed_watch_wallets(conn, DEFAULT_SEED_WATCH_WALLETS)


def seed_wallets(conn: sqlite3.Connection, wallets: Sequence[Dict[str, str]]) -> int:
    """Optionally seed known Solana wallets with source='seed' (pre-qualified). Idempotent."""
    ensure_schema(conn)
    now = time.time()
    added = 0
    for item in wallets:
        addr = str(item.get("wallet") or "").strip()
        if not addr or len(addr) < 32 or len(addr) > 48 or addr in EXCLUDED_ADDRESSES:
            continue
        label = str(item.get("label") or "")[:64]
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO smart_wallets
            (wallet, label, source, qualified, is_bot, last_seen_at, updated_at)
            VALUES (?, ?, 'seed', 1, 0, ?, ?)
            """,
            (addr, label, now, now),
        )
        added += int(cur.rowcount or 0)
    return added


def _cfg(settings: Dict[str, Any]) -> Dict[str, Any]:
    raw = (settings or {}).get("meme_confluence") or {}
    return {
        "enabled": bool(raw.get("enabled", True)),
        "window_min": int(raw.get("window_min", 15)),
        "min_distinct_buyers": int(raw.get("min_distinct_buyers", 2)),
        "require_qualified_smart_wallet": bool(raw.get("require_qualified_smart_wallet", False)),
        "smart_boost_mult": float(raw.get("smart_boost_mult", 1.5)),
        "min_trades_to_qualify": int(raw.get("min_trades_to_qualify", 20)),
        "min_win_rate": float(raw.get("min_win_rate", 0.55)),
        "max_single_token_profit_share": float(raw.get("max_single_token_profit_share", 0.50)),
        "max_tx_per_day": float(raw.get("max_tx_per_day", 250.0)),
    }


def estimate_wallet_tx_per_day(
    wallet: str,
    rpc_url: Optional[str] = None,
    timeout: float = 2.5,
    limit: int = 50,
) -> Optional[float]:
    """Lightweight cached RPC tx-rate estimator using getSignaturesForAddress.

    Returns estimated tx/day, or None on transient RPC error (fail-safe: never blocks valid trades).
    """
    now = time.time()
    cached = _WALLET_RATE_CACHE.get(wallet)
    if cached and (now - cached[1]) < _WALLET_RATE_TTL_S:
        return cached[0]

    url = rpc_url or _resolve_solana_rpc()
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "getSignaturesForAddress",
        "params": [wallet, {"limit": int(limit)}],
    }
    try:
        resp = _SESSION.post(url, json=payload, timeout=_to_timeout(timeout))
        if resp.status_code != 200:
            return None
        data = resp.json()
        sigs = data.get("result")
        if not isinstance(sigs, list):
            return None
        if len(sigs) < 2:
            rate = float(len(sigs))
            _WALLET_RATE_CACHE[wallet] = (rate, now)
            return rate
        times = [int(s["blockTime"]) for s in sigs if isinstance(s, dict) and s.get("blockTime")]
        if len(times) < 2:
            return None
        span_s = max(60.0, float(max(times) - min(times)))
        rate = round((len(sigs) / span_s) * 86400.0, 2)
        _WALLET_RATE_CACHE[wallet] = (rate, now)
        return rate
    except Exception:
        return None


def mark_wallet_bot(conn: sqlite3.Connection, wallet: str, tx_per_day: float = 0.0) -> None:
    """Persistently flag a spam/MEV/copy-bot wallet so it never counts toward confluence or qualifies."""
    now = time.time()
    conn.execute(
        """
        INSERT INTO smart_wallets (wallet, label, source, qualified, is_bot, tx_per_day, last_seen_at, updated_at)
        VALUES (?, 'bot_filtered', 'observed', 0, 1, ?, ?, ?)
        ON CONFLICT(wallet) DO UPDATE SET
            is_bot=1,
            qualified=0,
            tx_per_day=MAX(COALESCE(smart_wallets.tx_per_day, 0.0), excluded.tx_per_day),
            updated_at=excluded.updated_at
        """,
        (wallet, round(float(tx_per_day), 2), now, now),
    )


def filter_spam_wallets(
    conn: sqlite3.Connection,
    buyers: Sequence[str],
    max_tx_per_day: float = 250.0,
    tx_rate_override: Optional[Dict[str, float]] = None,
    check_rpc: bool = True,
    max_rpc_checks: int = 8,
) -> Tuple[List[str], List[str]]:
    """Filter out known bot wallets (is_bot=1) and high-frequency spam wallets (>max_tx_per_day).

    Fail-safe on transient RPC errors: if tx-rate cannot be fetched, the wallet is kept.
    Returns (clean_buyers, filtered_bots).
    """
    if not buyers:
        return [], []

    placeholders = ",".join("?" for _ in buyers)
    rows = conn.execute(
        f"SELECT wallet, COALESCE(is_bot, 0) AS is_bot, COALESCE(tx_per_day, 0.0) AS tx_per_day "
        f"FROM smart_wallets WHERE wallet IN ({placeholders})",
        tuple(buyers),
    ).fetchall()
    db_map = {str(r["wallet"]): (int(r["is_bot"]), float(r["tx_per_day"])) for r in rows}

    clean: List[str] = []
    bots: List[str] = []
    rpc_checked = 0

    for w in buyers:
        is_bot, db_rate = db_map.get(w, (0, 0.0))
        if is_bot == 1 or (max_tx_per_day > 0 and db_rate > max_tx_per_day):
            if is_bot != 1:
                mark_wallet_bot(conn, w, db_rate)
            bots.append(w)
            continue

        rate: Optional[float] = None
        if tx_rate_override is not None and w in tx_rate_override:
            rate = float(tx_rate_override[w])
        elif check_rpc and rpc_checked < max_rpc_checks:
            rpc_checked += 1
            rate = estimate_wallet_tx_per_day(w)

        if rate is not None and max_tx_per_day > 0 and rate > max_tx_per_day:
            mark_wallet_bot(conn, w, rate)
            bots.append(w)
            continue

        clean.append(w)

    return clean, bots


def _extract_buyers_from_txs(
    txs: Sequence[Dict[str, Any]],
    mint: str,
    pair_address: Optional[str],
    cutoff_ts: float,
) -> List[str]:
    """Parse distinct buyer wallet addresses from Helius enhanced SWAP transactions."""
    excluded = set(EXCLUDED_ADDRESSES)
    excluded.add(mint)
    if pair_address:
        excluded.add(pair_address)

    buyers = set()
    for tx in txs or []:
        ts = float(tx.get("timestamp") or 0.0)
        if ts < cutoff_ts:
            continue
        fee_payer = str(tx.get("feePayer") or "").strip()
        tx_bought = False
        for tt in tx.get("tokenTransfers") or []:
            if tt.get("mint") != mint:
                continue
            amt = float(tt.get("tokenAmount") or 0.0)
            if amt <= 0.0:
                continue
            to_acc = str(tt.get("toUserAccount") or "").strip()
            from_acc = str(tt.get("fromUserAccount") or "").strip()
            if not to_acc or to_acc in excluded:
                continue
            # Prefer direct buyer receiving the target mint (feePayer or recipient from pool)
            if fee_payer and to_acc == fee_payer:
                buyers.add(fee_payer)
                tx_bought = True
            elif pair_address and from_acc == pair_address:
                buyers.add(to_acc)
                tx_bought = True
        if not tx_bought and fee_payer and fee_payer not in excluded:
            # Fallback: check accountData tokenBalanceChanges for positive mint delta on feePayer
            for ad in tx.get("accountData") or []:
                for chg in ad.get("tokenBalanceChanges") or []:
                    if chg.get("mint") != mint:
                        continue
                    user_acc = str(chg.get("userAccount") or "").strip()
                    raw_amt = (chg.get("rawTokenAmount") or {}).get("tokenAmount")
                    try:
                        delta = float(raw_amt or 0.0)
                    except (TypeError, ValueError):
                        delta = 0.0
                    if delta > 0 and user_acc and user_acc == fee_payer:
                        buyers.add(fee_payer)
                        break
    return sorted(buyers)


def fetch_recent_buyers(
    mint: str,
    pair_address: Optional[str] = None,
    window_s: int = 900,
    timeout: float = 5.0,
    limit: int = 25,
) -> Dict[str, Any]:
    """Query Helius Enhanced Transactions API (type=SWAP) for distinct buyer wallets in last window_s."""
    api_key = os.environ.get("HELIUS_API_KEY", "").strip()
    if not api_key:
        return {"buyers": [], "tx_scanned": 0, "error": "helius_transient_error:missing_api_key"}

    target = (pair_address or mint).strip()
    t0 = time.time()
    try:
        resp = _SESSION.get(
            HELIUS_ENHANCED_URL.format(address=target),
            params={"api-key": api_key, "limit": limit, "type": "SWAP"},
            timeout=_to_timeout(timeout),
        )
        if resp.status_code != 200:
            return {
                "buyers": [],
                "tx_scanned": 0,
                "elapsed_s": round(time.time() - t0, 3),
                "error": f"helius_transient_error:http_{resp.status_code}",
            }
        txs = resp.json()
        if not isinstance(txs, list):
            return {
                "buyers": [],
                "tx_scanned": 0,
                "elapsed_s": round(time.time() - t0, 3),
                "error": "helius_transient_error:bad_payload",
            }
        cutoff = time.time() - float(window_s)
        buyers = _extract_buyers_from_txs(txs, mint, pair_address, cutoff)
        return {
            "buyers": buyers,
            "tx_scanned": len(txs),
            "elapsed_s": round(time.time() - t0, 3),
            "error": None,
        }
    except Exception as exc:
        return {
            "buyers": [],
            "tx_scanned": 0,
            "elapsed_s": round(time.time() - t0, 3),
            "error": f"helius_transient_error:{type(exc).__name__}",
        }


def check_confluence(
    db: Any,
    settings: Dict[str, Any],
    symbol: str,
    mint: str,
    pair_address: Optional[str] = None,
    buyers_override: Optional[Sequence[str]] = None,
    error_override: Optional[str] = None,
    tx_rate_override: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """Evaluate 15m on-chain buyer confluence (excluding spam/bot wallets) and log to wallet_confluence_log."""
    cfg = _cfg(settings)
    now = time.time()

    if not cfg["enabled"]:
        return {
            "passed": True,
            "enabled": False,
            "distinct_buyers": 0,
            "min_distinct_buyers": cfg["min_distinct_buyers"],
            "buyers": [],
            "filtered_bots": 0,
            "smart_hits": 0,
            "smart_matched": [],
            "boost_mult": 1.0,
            "tag": "",
            "note": "disabled",
        }

    if buyers_override is not None or error_override is not None:
        raw_buyers = sorted({str(b).strip() for b in (buyers_override or []) if str(b).strip() and str(b).strip() not in EXCLUDED_ADDRESSES})
        err = error_override
        elapsed_s = 0.0
        do_rpc_rate_check = False
    else:
        res = fetch_recent_buyers(mint, pair_address=pair_address, window_s=cfg["window_min"] * 60, timeout=5.0)
        raw_buyers = res["buyers"]
        err = res.get("error")
        elapsed_s = float(res.get("elapsed_s") or 0.0)
        do_rpc_rate_check = True

    smart_matched: List[str] = []
    filtered_bots: List[str] = []
    with db.connect() as conn:
        ensure_schema(conn)
        if raw_buyers and not err:
            buyers, filtered_bots = filter_spam_wallets(
                conn,
                raw_buyers,
                max_tx_per_day=cfg["max_tx_per_day"],
                tx_rate_override=tx_rate_override,
                check_rpc=do_rpc_rate_check,
            )
        else:
            buyers = raw_buyers

        if buyers:
            placeholders = ",".join("?" for _ in buyers)
            rows = conn.execute(
                f"SELECT wallet FROM smart_wallets WHERE wallet IN ({placeholders}) "
                f"AND COALESCE(is_bot, 0) = 0 AND (qualified = 1 OR source = 'seed')",
                tuple(buyers),
            ).fetchall()
            smart_matched = [str(r["wallet"]) for r in rows]

        distinct_buyers = len(buyers)
        smart_hits = len(smart_matched)

        if err:
            passed = False
            note = "helius_transient_error"
        else:
            ok_buyers = distinct_buyers >= cfg["min_distinct_buyers"]
            ok_smart = (not cfg["require_qualified_smart_wallet"]) or (smart_hits >= 1)
            passed = bool(ok_buyers and ok_smart)
            bot_suffix = f",bots_filtered={len(filtered_bots)}" if filtered_bots else ""
            if not ok_buyers:
                note = f"buyers={distinct_buyers}<{cfg['min_distinct_buyers']}{bot_suffix}"
            elif not ok_smart:
                note = f"no_qualified_smart_wallet{bot_suffix}"
            else:
                note = f"ok:buyers={distinct_buyers},smart={smart_hits}{bot_suffix}"

        conn.execute(
            """
            INSERT INTO wallet_confluence_log
            (ts, symbol, mint, window_min, distinct_buyers, smart_hits, smart_wallets_json, passed, note)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now,
                symbol,
                mint,
                cfg["window_min"],
                distinct_buyers,
                smart_hits,
                json.dumps([w[:6] + ".." + w[-4:] for w in smart_matched]),
                1 if passed else 0,
                note,
            ),
        )

    boost_mult = cfg["smart_boost_mult"] if smart_hits >= 1 else 1.0
    tag = f"[SMART x{smart_hits}]" if smart_hits >= 1 else ""
    return {
        "passed": passed,
        "enabled": True,
        "window_min": cfg["window_min"],
        "distinct_buyers": distinct_buyers,
        "min_distinct_buyers": cfg["min_distinct_buyers"],
        "buyers": buyers,
        "filtered_bots": len(filtered_bots),
        "smart_hits": smart_hits,
        "smart_matched": [w[:6] + ".." + w[-4:] for w in smart_matched],
        "boost_mult": boost_mult,
        "tag": tag,
        "note": note,
        "elapsed_s": elapsed_s,
    }


def record_trade_outcome(
    db: Any,
    settings: Dict[str, Any],
    buyers: Sequence[str],
    symbol: str,
    mint: str,
    net_pnl_usd: float,
) -> int:
    """Update per-wallet stats when a Solana meme trade closes and auto-qualify consistent winners."""
    clean_buyers = sorted({str(b).strip() for b in (buyers or []) if str(b).strip() and str(b).strip() not in EXCLUDED_ADDRESSES})
    if not clean_buyers:
        return 0

    cfg = _cfg(settings)
    now = time.time()
    token_key = (mint or symbol).strip()
    is_win = 1 if float(net_pnl_usd) > 0.0 else 0
    updated = 0

    with db.connect() as conn:
        ensure_schema(conn)
        for wallet in clean_buyers:
            row = conn.execute(
                "SELECT source, closed_trades, wins, net_pnl_usd, token_pnl_json, COALESCE(is_bot, 0) AS is_bot "
                "FROM smart_wallets WHERE wallet=?",
                (wallet,),
            ).fetchone()
            if row is None:
                source = "observed"
                is_bot = 0
                closed_trades = 1
                wins = is_win
                total_pnl = float(net_pnl_usd)
                token_pnl: Dict[str, float] = {token_key: round(float(net_pnl_usd), 6)}
            else:
                source = str(row["source"] or "observed")
                is_bot = int(row["is_bot"] or 0)
                closed_trades = int(row["closed_trades"] or 0) + 1
                wins = int(row["wins"] or 0) + is_win
                total_pnl = float(row["net_pnl_usd"] or 0.0) + float(net_pnl_usd)
                try:
                    token_pnl = json.loads(row["token_pnl_json"] or "{}")
                    if not isinstance(token_pnl, dict):
                        token_pnl = {}
                except Exception:
                    token_pnl = {}
                token_pnl[token_key] = round(float(token_pnl.get(token_key, 0.0)) + float(net_pnl_usd), 6)

            win_rate = wins / closed_trades if closed_trades > 0 else 0.0
            pos_profits = [v for v in token_pnl.values() if v > 0.0]
            sum_pos = sum(pos_profits)
            max_share = (max(pos_profits) / sum_pos) if sum_pos > 0.0 else 1.0

            qualified = 0 if is_bot == 1 else (
                1 if (
                    source == "seed"
                    or (
                        closed_trades >= cfg["min_trades_to_qualify"]
                        and win_rate >= cfg["min_win_rate"]
                        and total_pnl > 0.0
                        and max_share <= cfg["max_single_token_profit_share"]
                    )
                ) else 0
            )

            conn.execute(
                """
                INSERT INTO smart_wallets
                (wallet, label, source, closed_trades, wins, win_rate, net_pnl_usd,
                 max_single_token_share, token_pnl_json, qualified, is_bot, last_seen_at, updated_at)
                VALUES (?, '', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(wallet) DO UPDATE SET
                    closed_trades=excluded.closed_trades,
                    wins=excluded.wins,
                    win_rate=excluded.win_rate,
                    net_pnl_usd=excluded.net_pnl_usd,
                    max_single_token_share=excluded.max_single_token_share,
                    token_pnl_json=excluded.token_pnl_json,
                    qualified=excluded.qualified,
                    last_seen_at=excluded.last_seen_at,
                    updated_at=excluded.updated_at
                """,
                (
                    wallet,
                    source,
                    closed_trades,
                    wins,
                    round(win_rate, 4),
                    round(total_pnl, 4),
                    round(max_share, 4),
                    json.dumps(token_pnl),
                    qualified,
                    is_bot,
                    now,
                    now,
                ),
            )
            updated += 1
    return updated


def get_stats(conn: sqlite3.Connection, recent_limit: int = 8) -> Dict[str, Any]:
    """Read-only summary for /api/state and Telegram /profit."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "smart_wallets" not in tables or "wallet_confluence_log" not in tables:
        return {
            "tracked_count": 0,
            "qualified_count": 0,
            "seeded_count": 0,
            "seed_watch_count": 0,
            "seed_watch_wallets": [],
            "bot_filtered_count": 0,
            "checks_total": 0,
            "checks_passed": 0,
            "smart_hit_checks": 0,
            "recent_checks": [],
        }

    cols = {r[1] for r in conn.execute("PRAGMA table_info(smart_wallets)").fetchall()}
    has_is_bot = "is_bot" in cols

    tracked = int(conn.execute("SELECT COUNT(*) FROM smart_wallets").fetchone()[0])
    qualified = int(conn.execute("SELECT COUNT(*) FROM smart_wallets WHERE qualified = 1").fetchone()[0])
    seeded = int(conn.execute("SELECT COUNT(*) FROM smart_wallets WHERE source = 'seed'").fetchone()[0])
    seed_watch_rows = conn.execute(
        "SELECT wallet, label, closed_trades, win_rate, qualified FROM smart_wallets WHERE source = 'seed_watch' ORDER BY label ASC"
    ).fetchall()
    bot_filtered = int(conn.execute("SELECT COUNT(*) FROM smart_wallets WHERE is_bot = 1").fetchone()[0]) if has_is_bot else 0
    checks_total = int(conn.execute("SELECT COUNT(*) FROM wallet_confluence_log").fetchone()[0])
    checks_passed = int(conn.execute("SELECT COUNT(*) FROM wallet_confluence_log WHERE passed = 1").fetchone()[0])
    smart_hit_checks = int(conn.execute("SELECT COUNT(*) FROM wallet_confluence_log WHERE smart_hits >= 1").fetchone()[0])
    recent_rows = conn.execute(
        "SELECT ts, symbol, mint, window_min, distinct_buyers, smart_hits, passed, note "
        "FROM wallet_confluence_log ORDER BY id DESC LIMIT ?",
        (recent_limit,),
    ).fetchall()
    return {
        "tracked_count": tracked,
        "qualified_count": qualified,
        "seeded_count": seeded,
        "seed_watch_count": len(seed_watch_rows),
        "seed_watch_wallets": [
            {
                "wallet": str(r["wallet"])[:6] + ".." + str(r["wallet"])[-4:],
                "label": str(r["label"] or ""),
                "closed_trades": int(r["closed_trades"] or 0),
                "win_rate": float(r["win_rate"] or 0.0),
                "qualified": int(r["qualified"] or 0),
            }
            for r in seed_watch_rows
        ],
        "bot_filtered_count": bot_filtered,
        "checks_total": checks_total,
        "checks_passed": checks_passed,
        "smart_hit_checks": smart_hit_checks,
        "recent_checks": [dict(r) for r in recent_rows],
    }
