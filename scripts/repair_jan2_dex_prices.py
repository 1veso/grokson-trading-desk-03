#!/usr/bin/env python3
"""Idempotent repair script for the Jan 1-2, 2027 bogus DexScreener meme closes:
  - CLAUDIA (POS-TKT-323D6AA43B) last leg
  - USELESS (POS-TKT-0D741ED49C) both legs (voided, net 0)
  - Paper equity, daily P&L, equity chart, Strategy A/C shadow rows, and German tax ledger.

Usage (inside Docker container grokson-trading-desk-03):
  docker compose exec grokson-desk-03 python scripts/repair_jan2_dex_prices.py --dry-run
  docker compose exec grokson-desk-03 python scripts/repair_jan2_dex_prices.py --apply
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import tax
from db import load_settings

CLAUDIA_ID = "POS-TKT-323D6AA43B"
USELESS_ID = "POS-TKT-0D741ED49C"

CLAUDIA_FIXED_EXIT_PRICE = 0.0061214062
CLAUDIA_FIXED_GROSS = -10.5135
CLAUDIA_FIXED_FEES = 4.8110
CLAUDIA_FIXED_NET = -15.3245

EXPECTED_JAN1_SUBTRACT = 8_231_723.65
EXPECTED_JAN2_SUBTRACT = 14_848_671.15
EXPECTED_TOTAL_SUBTRACT = 23_080_394.80
EXPECTED_REALIZED_EQUITY_0940 = 5_413.95

REPAIR_META_KEY = "repair_jan2_dex_prices_v1_applied"
MEME_FEE_RATE = 0.0025


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,),
    ).fetchone()
    return row is not None


def _get_meta(conn: sqlite3.Connection, key: str, default: Optional[str] = None) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row is not None else default


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (key, str(value), time.time()),
    )


def backup_sqlite_db(db_path: str) -> str:
    """Create a timestamped online SQLite backup using sqlite3.Connection.backup().
    Raises RuntimeError if backup fails or produces an empty file."""
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    backup_path = f"{db_path}.bak-jan2-repair-{ts}"
    src = sqlite3.connect(db_path, timeout=30.0)
    dst = sqlite3.connect(backup_path, timeout=30.0)
    try:
        src.backup(dst)
        dst.commit()
    except Exception as exc:
        try:
            dst.close()
        except Exception:
            pass
        if os.path.exists(backup_path):
            try:
                os.remove(backup_path)
            except Exception:
                pass
        raise RuntimeError(f"Backup failed: {exc}") from exc
    finally:
        try:
            src.close()
        except Exception:
            pass
        try:
            dst.close()
        except Exception:
            pass
    if not os.path.exists(backup_path) or os.path.getsize(backup_path) <= 0:
        raise RuntimeError(f"Backup file missing or empty: {backup_path}")
    return backup_path


def _recalc_tax_ledger(conn: sqlite3.Connection, settings: Dict[str, Any]) -> int:
    """Recompute cumulative tax_delta_eur, bucket_ytd_net_eur, bucket_ytd_tax_eur for all tax_ledger rows."""
    if not _table_exists(conn, "tax_ledger"):
        return 0
    rows = conn.execute(
        """
        SELECT id, tax_year, mode, tax_bucket, holding_days, net_pnl_eur
        FROM tax_ledger
        ORDER BY COALESCE(closed_at, ts) ASC, id ASC
        """
    ).fetchall()
    running: Dict[tuple[int, str, str], tuple[float, float]] = {}
    updated = 0
    for r in rows:
        key = (int(r["tax_year"]), str(r["mode"]), str(r["tax_bucket"]))
        prev_net, prev_tax = running.get(key, (0.0, 0.0))
        exempt = str(r["tax_bucket"]) == tax.BUCKET_SPOT and float(r["holding_days"] or 0.0) >= 365.0
        delta_eur = 0.0 if exempt else float(r["net_pnl_eur"] or 0.0)
        new_net = round(prev_net + delta_eur, 4)
        new_calc = tax.compute_bucket_tax(str(r["tax_bucket"]), new_net, settings)
        new_tax = float(new_calc["ytd_tax_eur"])
        tax_delta = round(new_tax - prev_tax, 2)
        conn.execute(
            """
            UPDATE tax_ledger
            SET tax_delta_eur=?, bucket_ytd_net_eur=?, bucket_ytd_tax_eur=?
            WHERE id=?
            """,
            (tax_delta, new_net, new_tax, int(r["id"])),
        )
        running[key] = (new_net, new_tax)
        updated += 1
    return updated


def run_repair(
    db_path: str,
    *,
    apply: bool = False,
    tolerance: float = 5.0,
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Run the Jan 2 DexScreener price repair (dry-run or apply).
    Returns a structured summary dict. Raises RuntimeError on failure (leaving DB untouched)."""
    if not os.path.exists(db_path):
        raise RuntimeError(f"Database not found: {db_path}")

    eff_settings = settings or load_settings()
    start_equity = float(eff_settings.get("paper_equity", 10000.0))

    # First check idempotency in read-only fashion before even taking a backup
    probe = sqlite3.connect(db_path, timeout=30.0)
    probe.row_factory = sqlite3.Row
    try:
        already_ts = _get_meta(probe, REPAIR_META_KEY)
        claudia_row = probe.execute("SELECT * FROM positions WHERE id=?", (CLAUDIA_ID,)).fetchone()
        useless_rows = probe.execute(
            "SELECT * FROM positions WHERE id=? OR id LIKE ?",
            (USELESS_ID, f"{USELESS_ID}-%"),
        ).fetchall()
        if already_ts is not None:
            claudia_ok = (
                claudia_row is not None
                and abs(float(claudia_row["net_pnl_usd"]) - CLAUDIA_FIXED_NET) < 1e-3
                and abs(float(claudia_row["exit_price"] or 0.0) - CLAUDIA_FIXED_EXIT_PRICE) < 1e-7
            )
            useless_ok = bool(useless_rows) and all(
                str(r["exit_reason"] or "") == "VOID" and abs(float(r["net_pnl_usd"])) < 1e-6
                for r in useless_rows
            )
            if claudia_ok and useless_ok:
                cutoff_ts = max(float(r["closed_at"] or 0.0) for r in useless_rows)
                realized_0940 = start_equity + float(
                    probe.execute(
                        "SELECT COALESCE(SUM(net_pnl_usd), 0.0) FROM positions WHERE status='CLOSED' AND COALESCE(closed_at, opened_at) <= ?",
                        (cutoff_ts,),
                    ).fetchone()[0]
                )
                return {
                    "already_repaired": True,
                    "repaired_at": already_ts,
                    "applied": False,
                    "backup_path": None,
                    "realized_equity_at_0940": round(realized_0940, 2),
                    "paper_equity_after": round(float(_get_meta(probe, "paper_equity", str(start_equity)) or start_equity), 2),
                }
    finally:
        probe.close()

    backup_path: Optional[str] = None
    if apply:
        backup_path = backup_sqlite_db(db_path)

    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN IMMEDIATE")

        claudia = conn.execute("SELECT * FROM positions WHERE id=?", (CLAUDIA_ID,)).fetchone()
        if claudia is None:
            raise RuntimeError(f"CLAUDIA closing leg {CLAUDIA_ID} not found in positions")
        useless_legs = conn.execute(
            "SELECT * FROM positions WHERE id=? OR id LIKE ? ORDER BY COALESCE(closed_at, opened_at) ASC, id ASC",
            (USELESS_ID, f"{USELESS_ID}-%"),
        ).fetchall()
        if not useless_legs:
            raise RuntimeError(f"USELESS position {USELESS_ID} not found in positions")

        # --- Capture BEFORE values ---
        old_claudia_net = float(claudia["net_pnl_usd"] or 0.0)
        old_useless_net = sum(float(r["net_pnl_usd"] or 0.0) for r in useless_legs)
        useless_close_ts = max(float(r["closed_at"] or r["opened_at"] or 0.0) for r in useless_legs)

        old_paper_equity = float(_get_meta(conn, "paper_equity", str(start_equity)) or start_equity)
        old_daily_pnl = float(_get_meta(conn, "daily_pnl_usd", "0.0") or 0.0)
        daily_date_utc = str(_get_meta(conn, "daily_date_utc", "") or "")

        realized_0940_before = start_equity + float(
            conn.execute(
                "SELECT COALESCE(SUM(net_pnl_usd), 0.0) FROM positions WHERE status='CLOSED' AND COALESCE(closed_at, opened_at) <= ?",
                (useless_close_ts,),
            ).fetchone()[0]
        )

        # --- 1. Repair CLAUDIA last leg ---
        claudia_entry = float(claudia["entry_price"] or 0.0)
        claudia_peak = claudia["peak_price"]
        new_claudia_peak = (
            max(claudia_entry, CLAUDIA_FIXED_EXIT_PRICE)
            if (claudia_peak is not None and float(claudia_peak) > 1.0)
            else claudia_peak
        )
        conn.execute(
            """
            UPDATE positions
            SET exit_price=?, gross_pnl_usd=?, fees_usd=?, net_pnl_usd=?, peak_price=?
            WHERE id=?
            """,
            (
                CLAUDIA_FIXED_EXIT_PRICE,
                CLAUDIA_FIXED_GROSS,
                CLAUDIA_FIXED_FEES,
                CLAUDIA_FIXED_NET,
                new_claudia_peak,
                CLAUDIA_ID,
            ),
        )
        claudia_delta = round(CLAUDIA_FIXED_NET - old_claudia_net, 4)

        # --- 2. Void USELESS (all legs) ---
        for leg in useless_legs:
            leg_entry = float(leg["entry_price"] or 0.0)
            leg_stop = float(leg["initial_stop_price"] if leg["initial_stop_price"] is not None else leg["stop_price"])
            conn.execute(
                """
                UPDATE positions
                SET status='CLOSED', exit_reason='VOID', exit_price=?, peak_price=?, stop_price=?,
                    gross_pnl_usd=0.0, fees_usd=0.0, funding_usd=0.0, slippage_usd=0.0, net_pnl_usd=0.0
                WHERE id=?
                """,
                (leg_entry, leg_entry, leg_stop, leg["id"]),
            )
        useless_delta = round(0.0 - old_useless_net, 4)

        # --- 3. Repair paper_equity and daily_pnl_usd in meta ---
        total_delta = round(claudia_delta + useless_delta, 4)
        new_paper_equity = round(old_paper_equity + total_delta, 6)
        _set_meta(conn, "paper_equity", f"{new_paper_equity:.6f}")

        daily_pnl_adjusted_by = 0.0
        new_daily_pnl = old_daily_pnl
        if daily_date_utc == "2027-01-02":
            daily_pnl_adjusted_by = useless_delta
            new_daily_pnl = round(old_daily_pnl + useless_delta, 6)
            _set_meta(conn, "daily_pnl_usd", f"{new_daily_pnl:.6f}")
        elif daily_date_utc == "2027-01-01":
            daily_pnl_adjusted_by = claudia_delta
            new_daily_pnl = round(old_daily_pnl + claudia_delta, 6)
            _set_meta(conn, "daily_pnl_usd", f"{new_daily_pnl:.6f}")

        # --- 4. Repair ab_shadow_trades (Strategy A mirror & Strategy C shadow) ---
        shadow_repaired = 0
        if _table_exists(conn, "ab_shadow_trades"):
            # CLAUDIA variant A: sum repaired legs from positions
            claudia_all_legs = conn.execute(
                "SELECT * FROM positions WHERE id=? OR id LIKE ?",
                (CLAUDIA_ID, f"{CLAUDIA_ID}-%"),
            ).fetchall()
            c_a_gross = round(sum(float(r["gross_pnl_usd"] or 0.0) for r in claudia_all_legs), 4)
            c_a_fees = round(sum(float(r["fees_usd"] or 0.0) for r in claudia_all_legs), 4)
            c_a_slip = round(sum(float(r["slippage_usd"] or 0.0) for r in claudia_all_legs), 4)
            c_a_net = round(sum(float(r["net_pnl_usd"] or 0.0) for r in claudia_all_legs), 4)
            cur = conn.execute(
                """
                UPDATE ab_shadow_trades
                SET exit_price=?, gross_pnl_usd=?, fees_usd=?, slippage_usd=?, net_pnl_usd=?,
                    peak_price=CASE WHEN peak_price > 1.0 THEN MAX(entry_price, ?) ELSE peak_price END
                WHERE variant='A' AND source_position_id=?
                """,
                (CLAUDIA_FIXED_EXIT_PRICE, c_a_gross, c_a_fees, c_a_slip, c_a_net, CLAUDIA_FIXED_EXIT_PRICE, CLAUDIA_ID),
            )
            shadow_repaired += cur.rowcount or 0

            # CLAUDIA variant C: repair if corrupted by bogus DexScreener spike
            c_row = conn.execute(
                "SELECT * FROM ab_shadow_trades WHERE variant='C' AND source_position_id=?",
                (CLAUDIA_ID,),
            ).fetchone()
            if c_row is not None:
                c_exit = float(c_row["exit_price"] or 0.0)
                c_peak = float(c_row["peak_price"] or 0.0)
                c_net_old = float(c_row["net_pnl_usd"] or 0.0)
                if c_exit > 1.0 or c_peak > 1.0 or abs(c_net_old) > 100_000.0:
                    c_entry = float(c_row["entry_price"] or 0.0)
                    c_qty = float(c_row["qty"] or 0.0)
                    c_slip = float(c_row["slippage_usd"] or 0.0)
                    c_gross = round((CLAUDIA_FIXED_EXIT_PRICE - c_entry) * c_qty, 4)
                    c_fees = round((c_entry * c_qty * MEME_FEE_RATE) + (CLAUDIA_FIXED_EXIT_PRICE * c_qty * MEME_FEE_RATE), 4)
                    c_net = round(c_gross - c_fees - c_slip, 4)
                    c_new_peak = max(c_entry, CLAUDIA_FIXED_EXIT_PRICE) if c_peak > 1.0 else c_peak
                    c_new_stop = float(c_row["initial_stop_price"]) if float(c_row["stop_price"] or 0.0) > 1.0 else float(c_row["stop_price"] or 0.0)
                    cur = conn.execute(
                        """
                        UPDATE ab_shadow_trades
                        SET status='CLOSED', exit_price=?, peak_price=?, stop_price=?,
                            gross_pnl_usd=?, fees_usd=?, net_pnl_usd=?
                        WHERE id=?
                        """,
                        (CLAUDIA_FIXED_EXIT_PRICE, c_new_peak, c_new_stop, c_gross, c_fees, c_net, int(c_row["id"])),
                    )
                    shadow_repaired += cur.rowcount or 0

            # USELESS variants A & C: void completely
            cur = conn.execute(
                """
                UPDATE ab_shadow_trades
                SET status='CLOSED', exit_reason='VOID', exit_price=entry_price,
                    peak_price=entry_price, stop_price=initial_stop_price,
                    gross_pnl_usd=0.0, fees_usd=0.0, slippage_usd=0.0, net_pnl_usd=0.0
                WHERE source_position_id=?
                """,
                (USELESS_ID,),
            )
            shadow_repaired += cur.rowcount or 0

        # --- 5. Repair tax_ledger rows and recompute cumulative YTD totals ---
        tax_rows_recalculated = 0
        if _table_exists(conn, "tax_ledger"):
            # CLAUDIA closing leg
            for tr in conn.execute("SELECT id, usd_eur_rate FROM tax_ledger WHERE position_id=?", (CLAUDIA_ID,)).fetchall():
                rate = float(tr["usd_eur_rate"] or 0.92)
                conn.execute(
                    """
                    UPDATE tax_ledger
                    SET exit_price=?, gross_pnl_usd=?, fees_usd=?, net_pnl_usd=?,
                        gross_pnl_eur=?, fees_eur=?, net_pnl_eur=?
                    WHERE id=?
                    """,
                    (
                        CLAUDIA_FIXED_EXIT_PRICE,
                        CLAUDIA_FIXED_GROSS,
                        CLAUDIA_FIXED_FEES,
                        CLAUDIA_FIXED_NET,
                        round(CLAUDIA_FIXED_GROSS * rate, 4),
                        round(CLAUDIA_FIXED_FEES * rate, 4),
                        round(CLAUDIA_FIXED_NET * rate, 4),
                        int(tr["id"]),
                    ),
                )
            # USELESS both legs -> void / net 0
            conn.execute(
                """
                UPDATE tax_ledger
                SET exit_price=entry_price,
                    gross_pnl_usd=0.0, fees_usd=0.0, funding_usd=0.0, slippage_usd=0.0, net_pnl_usd=0.0,
                    gross_pnl_eur=0.0, fees_eur=0.0, net_pnl_eur=0.0,
                    note='VOID'
                WHERE position_id=? OR position_id LIKE ?
                """,
                (USELESS_ID, f"{USELESS_ID}-%"),
            )
            tax_rows_recalculated = _recalc_tax_ledger(conn, eff_settings)

        # --- 6. Verification check: realized equity after 09:40 CET close on Jan 2 ---
        realized_0940_after = start_equity + float(
            conn.execute(
                "SELECT COALESCE(SUM(net_pnl_usd), 0.0) FROM positions WHERE status='CLOSED' AND COALESCE(closed_at, opened_at) <= ?",
                (useless_close_ts,),
            ).fetchone()[0]
        )
        realized_total_after = start_equity + float(
            conn.execute("SELECT COALESCE(SUM(net_pnl_usd), 0.0) FROM positions WHERE status='CLOSED'").fetchone()[0]
        )
        diff_from_expected = abs(realized_0940_after - EXPECTED_REALIZED_EQUITY_0940)
        check_ok = diff_from_expected <= float(tolerance)

        summary = {
            "already_repaired": False,
            "applied": False,
            "backup_path": backup_path,
            "claudia_old_net": round(old_claudia_net, 4),
            "claudia_new_net": CLAUDIA_FIXED_NET,
            "claudia_delta": round(claudia_delta, 4),
            "useless_legs_voided": len(useless_legs),
            "useless_old_net": round(old_useless_net, 4),
            "useless_new_net": 0.0,
            "useless_delta": round(useless_delta, 4),
            "total_delta": round(total_delta, 4),
            "paper_equity_before": round(old_paper_equity, 2),
            "paper_equity_after": round(new_paper_equity, 2),
            "daily_date_utc": daily_date_utc,
            "daily_pnl_before": round(old_daily_pnl, 2),
            "daily_pnl_after": round(new_daily_pnl, 2),
            "daily_pnl_adjusted_by": round(daily_pnl_adjusted_by, 2),
            "shadow_rows_repaired": shadow_repaired,
            "tax_rows_recalculated": tax_rows_recalculated,
            "realized_equity_at_0940_before": round(realized_0940_before, 2),
            "realized_equity_at_0940_after": round(realized_0940_after, 2),
            "realized_equity_total_after": round(realized_total_after, 2),
            "expected_realized_equity_0940": EXPECTED_REALIZED_EQUITY_0940,
            "tolerance": float(tolerance),
            "check_ok": check_ok,
        }

        if not check_ok:
            conn.rollback()
            raise RuntimeError(
                f"SAFETY CHECK FAILED (transaction rolled back, DB untouched): "
                f"realized equity after 09:40 CET close on Jan 2 = {realized_0940_after:.2f}, "
                f"expected ~{EXPECTED_REALIZED_EQUITY_0940:.2f} (diff={diff_from_expected:.2f} > tol={tolerance:.2f})"
            )

        if apply:
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            _set_meta(conn, REPAIR_META_KEY, now_iso)
            conn.commit()
            summary["applied"] = True
            summary["repaired_at"] = now_iso
        else:
            conn.rollback()

        return summary
    except Exception:
        try:
            conn.rollback()
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _print_summary(s: Dict[str, Any], *, apply: bool) -> None:
    if s.get("already_repaired"):
        print(f"Already repaired at {s['repaired_at']}; no changes made.")
        print(f"Realized equity after Jan 2 09:40 CET close: ${s['realized_equity_at_0940']:,.2f}")
        print(f"Current paper_equity meta:                   ${s['paper_equity_after']:,.2f}")
        return
    mode_lbl = "APPLY (COMMITTED)" if s.get("applied") else "DRY-RUN (NO CHANGES WRITTEN)"
    print(f"=== Jan 2 DexScreener Price Repair: {mode_lbl} ===")
    if s.get("backup_path"):
        print(f"Backup created:          {s['backup_path']}")
    print(f"CLAUDIA ({CLAUDIA_ID}):  {s['claudia_old_net']:+,.4f} -> {s['claudia_new_net']:+,.4f} (delta {s['claudia_delta']:+,.2f})")
    print(f"USELESS ({USELESS_ID}):  {s['useless_old_net']:+,.4f} -> 0.0000 ({s['useless_legs_voided']} legs VOID, delta {s['useless_delta']:+,.2f})")
    print(f"Total equity delta:      {s['total_delta']:+,.2f} (spec: -{EXPECTED_TOTAL_SUBTRACT:,.2f})")
    print(f"paper_equity meta:       ${s['paper_equity_before']:,.2f} -> ${s['paper_equity_after']:,.2f}")
    print(f"daily_pnl_usd ({s['daily_date_utc'] or 'n/a'}): ${s['daily_pnl_before']:,.2f} -> ${s['daily_pnl_after']:,.2f} (adj {s['daily_pnl_adjusted_by']:+,.2f})")
    print(f"Shadow A/C rows fixed:   {s['shadow_rows_repaired']}")
    print(f"Tax ledger rows recalc:  {s['tax_rows_recalculated']}")
    print(f"Realized equity @ 09:40: ${s['realized_equity_at_0940_before']:,.2f} -> ${s['realized_equity_at_0940_after']:,.2f} (expected ~{s['expected_realized_equity_0940']:,.2f}, PASS)")
    print(f"Realized equity (all):   ${s['realized_equity_total_after']:,.2f}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Repair bogus Jan 1-2 DexScreener meme closes (CLAUDIA & USELESS).")
    parser.add_argument("--db", default="/workspace/desk/data/desk.db", help="Path to desk.db")
    grp = parser.add_mutually_exclusive_group()
    grp.add_argument("--dry-run", action="store_true", help="Print before/after numbers without writing (default)")
    grp.add_argument("--apply", action="store_true", help="Back up desk.db and apply the repair atomically")
    parser.add_argument("--tolerance", type=float, default=5.0, help="Allowed +/- USD tolerance around 5413.95 (default: 5.0)")
    args = parser.parse_args(argv)
    try:
        summary = run_repair(args.db, apply=bool(args.apply), tolerance=float(args.tolerance))
        _print_summary(summary, apply=bool(args.apply))
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
