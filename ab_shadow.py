"""Solana meme Paper Week A/B exit test.

Strategy A = the real PAPER position (40% @ +2R + 12%/10% trail) mirrored into ab_shadow_trades as variant "A".
Strategy C = pure shadow simulation (100% size, 15% trail -> 10% above +4R, no partial) as variant "C".
Shadow rows never touch governor equity or portfolio risk.
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

AB_SCHEMA = """
CREATE TABLE IF NOT EXISTS ab_shadow_trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    variant TEXT NOT NULL,
    source_position_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    mint TEXT,
    entry_price REAL NOT NULL,
    initial_stop_price REAL NOT NULL,
    stop_price REAL NOT NULL,
    peak_price REAL NOT NULL,
    size_usd REAL NOT NULL,
    qty REAL NOT NULL,
    trailing_active INTEGER NOT NULL DEFAULT 0,
    partial_taken INTEGER NOT NULL DEFAULT 0,
    bars_held INTEGER NOT NULL DEFAULT 0,
    max_bars INTEGER NOT NULL DEFAULT 12,
    status TEXT NOT NULL DEFAULT 'OPEN',
    exit_price REAL,
    exit_reason TEXT,
    gross_pnl_usd REAL NOT NULL DEFAULT 0,
    fees_usd REAL NOT NULL DEFAULT 0,
    slippage_usd REAL NOT NULL DEFAULT 0,
    net_pnl_usd REAL NOT NULL DEFAULT 0,
    opened_at REAL NOT NULL,
    closed_at REAL,
    UNIQUE(variant, source_position_id)
);
CREATE INDEX IF NOT EXISTS idx_ab_status ON ab_shadow_trades(status);
"""

MEME_FEE_RATE = 0.0025


def ensure_schema(conn) -> None:
    conn.executescript(AB_SCHEMA)


def open_rows_for_position(conn, pos: Dict[str, Any], mint: Optional[str], variants=("A", "C")) -> int:
    """Create A (mirror) and C (shadow) rows for a freshly opened meme position. Idempotent."""
    n = 0
    init_stop = float(pos.get("initial_stop_price") if pos.get("initial_stop_price") is not None else pos["stop_price"])
    for v in variants:
        cur = conn.execute(
            """INSERT OR IGNORE INTO ab_shadow_trades (variant, source_position_id, symbol, mint, entry_price, initial_stop_price,
               stop_price, peak_price, size_usd, qty, trailing_active, bars_held, max_bars, status, fees_usd, slippage_usd, opened_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,0,?,?,'OPEN',?,?,?)""",
            (v, pos["id"], pos["symbol"], mint, float(pos["entry_price"]), init_stop, init_stop, float(pos["entry_price"]),
             float(pos["notional_usd"]), float(pos["qty"]), int(pos.get("bars_held") or 0), int(pos.get("max_bars") or 12),
             float(pos.get("fees_usd") or 0.0) if v == "C" else 0.0, float(pos.get("slippage_usd") or 0.0) if v == "C" else 0.0,
             float(pos.get("opened_at") or time.time())))
        n += cur.rowcount or 0
    if mint:
        conn.execute("UPDATE ab_shadow_trades SET mint=? WHERE source_position_id=? AND mint IS NULL", (mint, pos["id"]))
    return n


# ---------- Strategy A mirror ----------
def mirror_a_trail(conn, pos: Dict[str, Any]) -> None:
    conn.execute("UPDATE ab_shadow_trades SET stop_price=?, peak_price=?, trailing_active=?, partial_taken=?, bars_held=? "
                 "WHERE variant='A' AND source_position_id=? AND status='OPEN'",
                 (float(pos["stop_price"]), float(pos["peak_price"]), int(pos.get("trailing_active") or 0),
                  int(pos.get("partial_taken") or 0), int(pos.get("bars_held") or 0), pos["id"]))


def mirror_a_leg(conn, source_id: str, gross: float, fees: float, slip: float, net: float,
                 final: bool, exit_px: float, reason: str, bars_held: int = 0) -> None:
    """Accumulate one realized leg (PARTIAL_2R or final close) of Strategy A into its A row."""
    if final:
        conn.execute("""UPDATE ab_shadow_trades SET gross_pnl_usd=round(gross_pnl_usd+?,4), fees_usd=round(fees_usd+?,4),
                        slippage_usd=round(slippage_usd+?,4), net_pnl_usd=round(net_pnl_usd+?,4), status='CLOSED', exit_price=?,
                        exit_reason=?, closed_at=?, bars_held=MAX(bars_held, ?) WHERE variant='A' AND source_position_id=? AND status='OPEN'""",
                     (gross, fees, slip, net, exit_px, reason, time.time(), int(bars_held), source_id))
    else:
        conn.execute("""UPDATE ab_shadow_trades SET gross_pnl_usd=round(gross_pnl_usd+?,4), fees_usd=round(fees_usd+?,4),
                        slippage_usd=round(slippage_usd+?,4), net_pnl_usd=round(net_pnl_usd+?,4), partial_taken=1
                        WHERE variant='A' AND source_position_id=? AND status='OPEN'""",
                     (gross, fees, slip, net, source_id))


# ---------- Strategy C simulation ----------
def c_step(row: Dict[str, Any], hi: float, lo: float, close: float, bar: bool, cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Advance one shadow C row in place. Returns close info dict if it exits."""
    entry = float(row["entry_price"])
    R = max(abs(entry - float(row["initial_stop_price"])), 1e-12)
    row["peak_price"] = max(float(row["peak_price"]), hi)
    peak_r = (row["peak_price"] - entry) / R
    if peak_r >= float(cfg["trail_activation_r"]) - 1e-9:
        row["trailing_active"] = 1
        pct = float(cfg["c_tight_trail_pct"]) if peak_r >= float(cfg["tight_trail_r"]) - 1e-9 else float(cfg["c_trail_pct"])
        row["stop_price"] = max(float(row["stop_price"]), entry, row["peak_price"] * (1.0 - pct / 100.0))
    if bar:
        row["bars_held"] = int(row["bars_held"]) + 1
    if lo <= float(row["stop_price"]):
        return {"exit_price": float(row["stop_price"]), "exit_reason": "TRAILING_STOP" if row["trailing_active"] else "STOP"}
    if bar and int(row["bars_held"]) >= int(row["max_bars"]) and not (row["trailing_active"] and cfg.get("disable_time_exit_when_trailing", True)):
        return {"exit_price": float(close), "exit_reason": "TIME_12"}
    return None


def close_c(conn, row: Dict[str, Any], exit_px: float, reason: str) -> Dict[str, Any]:
    qty = float(row["qty"]); entry = float(row["entry_price"])
    gross = round((exit_px - entry) * qty, 4)
    fees = round(float(row["fees_usd"]) + exit_px * qty * MEME_FEE_RATE, 4)
    slip = float(row["slippage_usd"])
    net = round(gross - fees - slip, 4)
    conn.execute("""UPDATE ab_shadow_trades SET status='CLOSED', exit_price=?, exit_reason=?, gross_pnl_usd=?, fees_usd=?,
                    net_pnl_usd=?, stop_price=?, peak_price=?, trailing_active=?, bars_held=?, closed_at=? WHERE id=?""",
                 (exit_px, reason, gross, fees, net, float(row["stop_price"]), float(row["peak_price"]), int(row["trailing_active"]),
                  int(row["bars_held"]), time.time(), row["id"]))
    return {"variant": "C", "source_position_id": row["source_position_id"], "symbol": row["symbol"],
            "exit_reason": reason, "exit_price": exit_px, "net_pnl_usd": net}


def tick_c(conn, source_id: str, hi: float, lo: float, close: float, bar: bool, cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for r in conn.execute("SELECT * FROM ab_shadow_trades WHERE variant='C' AND status='OPEN' AND source_position_id=?", (source_id,)).fetchall():
        row = dict(r)
        res = c_step(row, hi, lo, close, bar, cfg)
        if res:
            out.append(close_c(conn, row, res["exit_price"], res["exit_reason"]))
        else:
            conn.execute("UPDATE ab_shadow_trades SET stop_price=?, peak_price=?, trailing_active=?, bars_held=? WHERE id=?",
                         (float(row["stop_price"]), float(row["peak_price"]), int(row["trailing_active"]), int(row["bars_held"]), row["id"]))
    return out


def close_c_for_source(conn, source_id: str, exit_px: float, reason: str) -> List[Dict[str, Any]]:
    return [close_c(conn, dict(r), exit_px, reason) for r in conn.execute(
        "SELECT * FROM ab_shadow_trades WHERE variant='C' AND status='OPEN' AND source_position_id=?", (source_id,)).fetchall()]


def open_c_rows(conn) -> List[Dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM ab_shadow_trades WHERE variant='C' AND status='OPEN'").fetchall()]


# ---------- scorecard ----------
def summary(conn) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    try:
        rows = conn.execute("SELECT variant, status, net_pnl_usd FROM ab_shadow_trades").fetchall()
    except Exception:
        rows = []
    for v in ("A", "C"):
        vr = [r for r in rows if r["variant"] == v]
        closed = [r for r in vr if r["status"] == "CLOSED"]
        out[v] = {"closed": len(closed), "wins": sum(1 for r in closed if float(r["net_pnl_usd"]) > 0),
                  "losses": sum(1 for r in closed if float(r["net_pnl_usd"]) <= 0),
                  "net_usd": round(sum(float(r["net_pnl_usd"]) for r in closed), 2),
                  "open": sum(1 for r in vr if r["status"] == "OPEN")}
    out["A"]["label"] = "Strategy A (40%@2R + 12%/10% trail)"
    out["C"]["label"] = "Strategy C (100% 15%/10% trail)"
    if out["A"]["closed"] + out["C"]["closed"] >= 1:
        d = round(out["A"]["net_usd"] - out["C"]["net_usd"], 2)
        out["leader"] = "TIE" if abs(d) < 0.005 else ("A" if d > 0 else "C")
        out["lead_usd"] = abs(d)
    else:
        out["leader"] = None
        out["lead_usd"] = 0.0
    return out


def format_scorecard(s: Dict[str, Any]) -> str:
    lines = ["SOLANA MEME A/B TEST (PAPER WEEK):"]
    for v in ("A", "C"):
        d = s[v]
        lines.append(f"{d['label']}: {d['closed']} closed ({d['wins']}W/{d['losses']}L) | Net ${d['net_usd']:+.2f} | Open: {d['open']}")
    if s.get("leader") == "TIE":
        lines.append("Leader: tied")
    elif s.get("leader"):
        lines.append(f"Leader: Strategy {s['leader']} by ${s['lead_usd']:.2f}")
    return "\n".join(lines)
