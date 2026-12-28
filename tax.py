"""German (DE) dual-bucket tax ledger, live FX conversion, and Steuerberater CSV export.

Implements separate German tax buckets:
- DE_20_TERMINGESCHAEFT (§ 20 Abs. 2 S. 1 Nr. 3 EStG): Hyperliquid Perps
  Abgeltungsteuer (25% + 5.5% Soli = 26.375%, or exact § 32d Abs. 1 EStG formula with Kirchensteuer),
  with Sparer-Pauschbetrag (€1,000 single / €2,000 married).
- DE_23_PRIVATES_VERAEUSSERUNGSGESCHAEFT (§ 23 EStG): Solana Spot Memes
  Personal marginal income tax rate (default 42%) on holdings < 365 days once YTD net >= €1,000 Freigrenze
  (all-or-nothing: reaching €1,000 taxes the entire YTD net profit). Holdings >= 365 days are tax-exempt.

Buckets NEVER offset each other, and PAPER trades are strictly separated from LIVE trades.
"""
from __future__ import annotations

import csv
import io
import json
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

try:
    from zoneinfo import ZoneInfo
    BERLIN_TZ = ZoneInfo("Europe/Berlin")
except Exception:  # pragma: no cover
    BERLIN_TZ = timezone(timedelta(hours=1))

BUCKET_PERP = "DE_20_TERMINGESCHAEFT"
BUCKET_SPOT = "DE_23_PRIVATES_VERAEUSSERUNGSGESCHAEFT"
DISCLAIMER = "Estimated German tax bookkeeping (not formal tax advice). PAPER mode is simulated and non-taxable."

FX_URL = "https://api.frankfurter.app/latest?from=USD&to=EUR"
FX_CACHE_TTL_S = 900.0  # 15 minutes
_FX_CACHE: Dict[str, Any] = {"rate": None, "source": None, "ts": 0.0}

CSV_COLUMNS = [
    "closed_at_cet",
    "closed_at_utc",
    "tax_year",
    "mode",
    "tax_bucket",
    "lane",
    "venue",
    "symbol",
    "side",
    "event_kind",
    "holding_days",
    "qty",
    "entry_price_usd",
    "exit_price_usd",
    "gross_pnl_usd",
    "fees_usd",
    "funding_usd",
    "slippage_usd",
    "net_pnl_usd",
    "usd_eur_rate",
    "fx_source",
    "gross_pnl_eur",
    "fees_eur",
    "net_pnl_eur",
    "tax_delta_eur",
    "bucket_ytd_net_eur",
    "bucket_ytd_tax_eur",
    "position_id",
    "note",
]


def _tax_cfg(settings: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return dict((settings or {}).get("tax") or {})


def tax_year_berlin(ts: Optional[float] = None) -> int:
    t = time.time() if ts is None else float(ts)
    return datetime.fromtimestamp(t, tz=BERLIN_TZ).year


def fmt_berlin_iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=BERLIN_TZ).strftime("%Y-%m-%d %H:%M:%S %Z")


def fmt_utc_iso(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def tax_bucket_for_lane(lane: str) -> str:
    ln = str(lane or "").strip().lower()
    if ln == "perp":
        return BUCKET_PERP
    return BUCKET_SPOT


def _fetch_frankfurter_rate(timeout: float = 3.0) -> Optional[float]:
    req = urllib.request.Request(FX_URL, headers={"User-Agent": "grokson-trading-desk/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    rate = float((data.get("rates") or {}).get("EUR") or 0.0)
    if 0.2 < rate < 5.0:
        return rate
    return None


def clear_fx_cache() -> None:
    _FX_CACHE["rate"] = None
    _FX_CACHE["source"] = None
    _FX_CACHE["ts"] = 0.0


def get_usd_eur_rate(
    settings: Optional[Dict[str, Any]] = None,
    *,
    force_refresh: bool = False,
) -> Tuple[float, str]:
    """Fetch live ECB USD->EUR rate (15m cache, 3s timeout), falling back cleanly on error. Never raises."""
    cfg = _tax_cfg(settings)
    fallback = float(cfg.get("fallback_usd_eur_rate", 0.92) or 0.92)
    now = time.time()
    if (
        not force_refresh
        and _FX_CACHE.get("rate") is not None
        and (now - float(_FX_CACHE.get("ts") or 0.0)) < FX_CACHE_TTL_S
    ):
        return float(_FX_CACHE["rate"]), str(_FX_CACHE["source"])
    try:
        rate = _fetch_frankfurter_rate(timeout=3.0)
        if rate is not None and rate > 0.0:
            _FX_CACHE["rate"] = rate
            _FX_CACHE["source"] = "ecb_frankfurter"
            _FX_CACHE["ts"] = now
            return rate, "ecb_frankfurter"
    except Exception:
        pass
    # Cache fallback briefly? No — store fallback only if nothing cached, or return fallback cleanly.
    # Returning fallback without locking out recovery for 15m unless we want to avoid repeated 3s stalls:
    # cache fallback for 60s so offline execution stays fast while still recovering quickly.
    _FX_CACHE["rate"] = fallback
    _FX_CACHE["source"] = "fallback"
    _FX_CACHE["ts"] = now - (FX_CACHE_TTL_S - 60.0)
    return fallback, "fallback"


def effective_abgeltungsteuer_rate(
    base_pct: float = 25.0,
    soli_pct: float = 5.5,
    kirchensteuer_pct: float = 0.0,
) -> float:
    """Exact German § 32d Abs. 1 EStG Abgeltungsteuer effective rate (decimal, e.g. 0.26375)."""
    base = max(0.0, float(base_pct)) / 100.0
    soli = max(0.0, float(soli_pct)) / 100.0
    k = max(0.0, float(kirchensteuer_pct)) / 100.0
    if k <= 0.0:
        return base * (1.0 + soli)
    e = base / (1.0 + base * k)
    return e * (1.0 + soli + k)


def compute_bucket_tax(
    tax_bucket: str,
    ytd_taxable_net_eur: float,
    settings: Optional[Dict[str, Any]] = None,
) -> Dict[str, float]:
    """Compute YTD estimated German tax & loss carryforward for a single isolated tax bucket."""
    cfg = _tax_cfg(settings)
    net = float(ytd_taxable_net_eur)
    loss_cf = round(abs(min(0.0, net)), 2)

    if tax_bucket == BUCKET_PERP:
        base_pct = float(cfg.get("perp_abgeltungsteuer_pct", 25.0))
        soli_pct = float(cfg.get("soli_pct", 5.5))
        kist_pct = float(cfg.get("kirchensteuer_pct", 0.0))
        allowance = float(cfg.get("sparer_pauschbetrag_eur", 1000.0))
        eff_rate = effective_abgeltungsteuer_rate(base_pct, soli_pct, kist_pct)
        taxable = max(0.0, net - allowance)
        ytd_tax = round(taxable * eff_rate, 2)
        return {
            "effective_rate_pct": round(eff_rate * 100.0, 4),
            "allowance_or_freigrenze_eur": round(allowance, 2),
            "taxable_eur": round(taxable, 2),
            "ytd_tax_eur": ytd_tax,
            "loss_carryforward_eur": loss_cf,
        }

    # BUCKET_SPOT: § 23 EStG Privates Veräußerungsgeschäft
    spot_pct = float(cfg.get("spot_income_tax_pct", 42.0))
    freigrenze = float(cfg.get("freigrenze_23_eur", 1000.0))
    eff_rate = max(0.0, spot_pct) / 100.0
    if net < freigrenze:
        taxable = 0.0
        ytd_tax = 0.0
    else:
        taxable = net
        ytd_tax = round(net * eff_rate, 2)
    return {
        "effective_rate_pct": round(eff_rate * 100.0, 4),
        "allowance_or_freigrenze_eur": round(freigrenze, 2),
        "taxable_eur": round(taxable, 2),
        "ytd_tax_eur": ytd_tax,
        "loss_carryforward_eur": loss_cf,
    }


def record_trade_tax(
    db: Any,
    settings: Optional[Dict[str, Any]],
    *,
    position_id: str,
    event_kind: str,
    lane: str,
    venue: str,
    symbol: str,
    side: str,
    opened_at: float,
    closed_at: float,
    qty: float,
    entry_price: float,
    exit_price: float,
    gross_pnl_usd: float,
    fees_usd: float,
    funding_usd: float = 0.0,
    slippage_usd: float = 0.0,
    net_pnl_usd: Optional[float] = None,
    mode: Optional[str] = None,
    note: Optional[str] = None,
    usd_eur_rate: Optional[float] = None,
    fx_source: Optional[str] = None,
    log_event: bool = True,
) -> Dict[str, Any]:
    """Record a single realized trade leg (PARTIAL or CLOSE) in tax_ledger and compute exact tax_delta_eur."""
    kind = str(event_kind or "CLOSE").strip().upper()
    if kind not in ("PARTIAL", "CLOSE"):
        kind = "CLOSE"
    eff_mode = str(mode or (settings or {}).get("mode") or "PAPER").strip().upper()
    eff_lane = str(lane or "perp").strip().lower()
    bucket = tax_bucket_for_lane(eff_lane)
    opened_ts = float(opened_at or closed_at or time.time())
    closed_ts = float(closed_at or time.time())
    holding_days = round(max(0.0, (closed_ts - opened_ts) / 86400.0), 6)
    year = tax_year_berlin(closed_ts)

    gross_usd = float(gross_pnl_usd or 0.0)
    fees_u = float(fees_usd or 0.0)
    fund_u = float(funding_usd or 0.0)
    slip_u = float(slippage_usd or 0.0)
    net_usd = float(net_pnl_usd) if net_pnl_usd is not None else round(gross_usd - fees_u - fund_u - slip_u, 4)

    if usd_eur_rate is not None and float(usd_eur_rate) > 0.0:
        rate = float(usd_eur_rate)
        src = str(fx_source or "override")
    else:
        rate, src = get_usd_eur_rate(settings)

    gross_eur = round(gross_usd * rate, 4)
    fees_eur = round(fees_u * rate, 4)
    net_eur = round(net_usd * rate, 4)

    exempt_spot = bucket == BUCKET_SPOT and holding_days >= 365.0
    eff_note = str(note or "").strip()
    if exempt_spot:
        eff_note = f"{eff_note};EXEMPT_HOLDING_GE_1Y".lstrip(";")

    now_ts = time.time()
    with db.connect() as conn:
        # Idempotency guard: never double-count the same (position_id, event_kind)
        existing = conn.execute(
            """
            SELECT * FROM tax_ledger
            WHERE position_id=? AND event_kind=?
            LIMIT 1
            """,
            (str(position_id), kind),
        ).fetchone()
        if existing is not None:
            return dict(existing)

        # Sum prior taxable YTD net for this exact (tax_year, mode, tax_bucket)
        row = conn.execute(
            """
            SELECT COALESCE(SUM(
                CASE
                    WHEN tax_bucket = ? AND holding_days >= 365.0 THEN 0.0
                    ELSE net_pnl_eur
                END
            ), 0.0) AS ytd_net
            FROM tax_ledger
            WHERE tax_year=? AND mode=? AND tax_bucket=?
            """,
            (BUCKET_SPOT, year, eff_mode, bucket),
        ).fetchone()
        prev_ytd_net = float(row["ytd_net"] if row is not None else 0.0)
        prev_calc = compute_bucket_tax(bucket, prev_ytd_net, settings)
        prev_ytd_tax = float(prev_calc["ytd_tax_eur"])

        taxable_delta = 0.0 if exempt_spot else net_eur
        new_ytd_net = round(prev_ytd_net + taxable_delta, 4)
        new_calc = compute_bucket_tax(bucket, new_ytd_net, settings)
        new_ytd_tax = float(new_calc["ytd_tax_eur"])
        tax_delta = round(new_ytd_tax - prev_ytd_tax, 2)

        cur = conn.execute(
            """
            INSERT INTO tax_ledger (
                ts, tax_year, mode, position_id, event_kind, lane, venue, symbol, side,
                tax_bucket, opened_at, closed_at, holding_days, qty, entry_price, exit_price,
                gross_pnl_usd, fees_usd, funding_usd, slippage_usd, net_pnl_usd,
                usd_eur_rate, fx_source, gross_pnl_eur, fees_eur, net_pnl_eur,
                tax_delta_eur, bucket_ytd_net_eur, bucket_ytd_tax_eur, note
            )
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                now_ts,
                year,
                eff_mode,
                str(position_id),
                kind,
                eff_lane,
                str(venue or ""),
                str(symbol or ""),
                str(side or "LONG").upper(),
                bucket,
                opened_ts,
                closed_ts,
                holding_days,
                float(qty or 0.0),
                float(entry_price or 0.0),
                float(exit_price or 0.0),
                gross_usd,
                fees_u,
                fund_u,
                slip_u,
                net_usd,
                rate,
                src,
                gross_eur,
                fees_eur,
                net_eur,
                tax_delta,
                new_ytd_net,
                new_ytd_tax,
                eff_note or None,
            ),
        )
        row_id = int(cur.lastrowid)

    if log_event:
        try:
            db.log_event(
                "tax",
                "TAX_RECORDED",
                (
                    f"[{eff_mode}] {symbol} {kind} ({bucket}) "
                    f"net=€{net_eur:+.2f} tax_delta=€{tax_delta:+.2f} ytd_tax=€{new_ytd_tax:.2f}"
                ),
                symbol=str(symbol or ""),
            )
        except Exception:
            pass

    return {
        "id": row_id,
        "ts": now_ts,
        "tax_year": year,
        "mode": eff_mode,
        "position_id": str(position_id),
        "event_kind": kind,
        "lane": eff_lane,
        "venue": str(venue or ""),
        "symbol": str(symbol or ""),
        "side": str(side or "LONG").upper(),
        "tax_bucket": bucket,
        "opened_at": opened_ts,
        "closed_at": closed_ts,
        "holding_days": holding_days,
        "qty": float(qty or 0.0),
        "entry_price": float(entry_price or 0.0),
        "exit_price": float(exit_price or 0.0),
        "gross_pnl_usd": gross_usd,
        "fees_usd": fees_u,
        "funding_usd": fund_u,
        "slippage_usd": slip_u,
        "net_pnl_usd": net_usd,
        "usd_eur_rate": rate,
        "fx_source": src,
        "gross_pnl_eur": gross_eur,
        "fees_eur": fees_eur,
        "net_pnl_eur": net_eur,
        "tax_delta_eur": tax_delta,
        "bucket_ytd_net_eur": new_ytd_net,
        "bucket_ytd_tax_eur": new_ytd_tax,
        "note": eff_note or None,
    }


def backfill_closed_positions(
    db: Any,
    settings: Optional[Dict[str, Any]] = None,
    *,
    mode: Optional[str] = None,
) -> int:
    """Idempotently import already-closed rows from positions into tax_ledger."""
    eff_mode = str(mode or (settings or {}).get("mode") or "PAPER").strip().upper()
    with db.connect() as conn:
        existing_ids = {
            str(r["position_id"])
            for r in conn.execute("SELECT DISTINCT position_id FROM tax_ledger").fetchall()
        }
        closed_rows = conn.execute(
            """
            SELECT * FROM positions
            WHERE status='CLOSED'
            ORDER BY COALESCE(closed_at, opened_at) ASC, id ASC
            """
        ).fetchall()

    added = 0
    rate: Optional[float] = None
    src: Optional[str] = None
    for r in closed_rows:
        pid = str(r["id"])
        if pid in existing_ids:
            continue
        if rate is None:
            rate, src = get_usd_eur_rate(settings)
        exit_reason = str(r["exit_reason"] or "")
        kind = "PARTIAL" if (exit_reason.startswith("PARTIAL") or pid.endswith("-P2R") or pid.endswith("-P075") or pid.endswith("-P150")) else "CLOSE"
        closed_ts = float(r["closed_at"] or r["opened_at"] or time.time())
        record_trade_tax(
            db,
            settings,
            position_id=pid,
            event_kind=kind,
            lane=str(r["lane"] or "perp"),
            venue=str(r["venue"] or ""),
            symbol=str(r["symbol"] or ""),
            side=str(r["side"] or "LONG"),
            opened_at=float(r["opened_at"] or closed_ts),
            closed_at=closed_ts,
            qty=float(r["qty"] or 0.0),
            entry_price=float(r["entry_price"] or 0.0),
            exit_price=float(r["exit_price"] or r["entry_price"] or 0.0),
            gross_pnl_usd=float(r["gross_pnl_usd"] or 0.0),
            fees_usd=float(r["fees_usd"] or 0.0),
            funding_usd=float(r["funding_usd"] or 0.0),
            slippage_usd=float(r["slippage_usd"] or 0.0),
            net_pnl_usd=float(r["net_pnl_usd"] or 0.0),
            mode=eff_mode,
            note=f"backfill:{exit_reason}" if exit_reason else "backfill",
            usd_eur_rate=rate,
            fx_source=src,
            log_event=False,
        )
        added += 1
    return added


def get_tax_summary(
    db: Any,
    settings: Optional[Dict[str, Any]] = None,
    *,
    mode: Optional[str] = None,
    year: Optional[int] = None,
) -> Dict[str, Any]:
    """Return structured German dual-bucket tax summary for (mode, year)."""
    eff_mode = str(mode or (settings or {}).get("mode") or "PAPER").strip().upper()
    eff_year = int(year) if year is not None else tax_year_berlin()
    rate, fx_src = get_usd_eur_rate(settings)

    with db.connect() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM tax_ledger
                WHERE tax_year=? AND mode=?
                ORDER BY closed_at DESC, id DESC
                """,
                (eff_year, eff_mode),
            ).fetchall()
        ]

    buckets: Dict[str, Dict[str, Any]] = {}
    for bucket_name in (BUCKET_PERP, BUCKET_SPOT):
        b_rows = [r for r in rows if r["tax_bucket"] == bucket_name]
        trades = len(b_rows)
        wins = sum(1 for r in b_rows if float(r["net_pnl_eur"]) > 0.0)
        losses = sum(1 for r in b_rows if float(r["net_pnl_eur"]) < 0.0)
        gross_eur = round(sum(float(r["gross_pnl_eur"]) for r in b_rows), 2)
        fees_eur = round(sum(float(r["fees_eur"]) for r in b_rows), 2)
        net_eur = round(sum(float(r["net_pnl_eur"]) for r in b_rows), 2)
        exempt_trades = sum(
            1 for r in b_rows
            if bucket_name == BUCKET_SPOT and float(r["holding_days"]) >= 365.0
        )
        taxable_net_eur = round(
            sum(
                0.0 if (bucket_name == BUCKET_SPOT and float(r["holding_days"]) >= 365.0) else float(r["net_pnl_eur"])
                for r in b_rows
            ),
            2,
        )
        calc = compute_bucket_tax(bucket_name, taxable_net_eur, settings)
        est_tax = float(calc["ytd_tax_eur"])
        buckets[bucket_name] = {
            "trades": trades,
            "wins": wins,
            "losses": losses,
            "exempt_trades": exempt_trades,
            "gross_pnl_eur": gross_eur,
            "fees_eur": fees_eur,
            "net_pnl_eur": net_eur,
            "taxable_net_eur": taxable_net_eur,
            "allowance_or_freigrenze_eur": float(calc["allowance_or_freigrenze_eur"]),
            "effective_rate_pct": float(calc["effective_rate_pct"]),
            "estimated_tax_eur": est_tax,
            "net_after_tax_eur": round(net_eur - est_tax, 2),
            "loss_carryforward_eur": float(calc["loss_carryforward_eur"]),
        }

    total_net_usd = round(sum(float(r["net_pnl_usd"]) for r in rows), 2)
    total_net_eur = round(sum(float(r["net_pnl_eur"]) for r in rows), 2)
    total_tax_eur = round(
        sum(float(buckets[b]["estimated_tax_eur"]) for b in (BUCKET_PERP, BUCKET_SPOT)),
        2,
    )
    return {
        "disclaimer": DISCLAIMER,
        "jurisdiction": str(_tax_cfg(settings).get("jurisdiction", "DE")),
        "base_currency": str(_tax_cfg(settings).get("base_currency", "EUR")),
        "mode": eff_mode,
        "tax_year": eff_year,
        "usd_eur_rate": round(rate, 6),
        "fx_source": fx_src,
        "buckets": buckets,
        "totals": {
            "trades": len(rows),
            "net_pnl_usd": total_net_usd,
            "net_pnl_eur": total_net_eur,
            "estimated_tax_eur": total_tax_eur,
            "net_after_tax_eur": round(total_net_eur - total_tax_eur, 2),
        },
        "recent": rows[:25],
    }


def export_tax_csv(
    db: Any,
    settings: Optional[Dict[str, Any]] = None,
    *,
    mode: str = "LIVE",
    year: Optional[int] = None,
) -> str:
    """Export German Steuerberater-ready UTF-8 CSV for (mode, year)."""
    eff_mode = str(mode or "LIVE").strip().upper()
    eff_year = int(year) if year is not None else tax_year_berlin()
    with db.connect() as conn:
        rows = conn.execute(
            """
            SELECT * FROM tax_ledger
            WHERE tax_year=? AND mode=?
            ORDER BY closed_at ASC, id ASC
            """,
            (eff_year, eff_mode),
        ).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(CSV_COLUMNS)
    for r in rows:
        closed_ts = float(r["closed_at"])
        writer.writerow([
            fmt_berlin_iso(closed_ts),
            fmt_utc_iso(closed_ts),
            int(r["tax_year"]),
            str(r["mode"]),
            str(r["tax_bucket"]),
            str(r["lane"]),
            str(r["venue"]),
            str(r["symbol"]),
            str(r["side"]),
            str(r["event_kind"]),
            round(float(r["holding_days"]), 6),
            float(r["qty"]),
            float(r["entry_price"]),
            float(r["exit_price"]),
            round(float(r["gross_pnl_usd"]), 4),
            round(float(r["fees_usd"]), 4),
            round(float(r["funding_usd"]), 4),
            round(float(r["slippage_usd"] or 0.0), 4),
            round(float(r["net_pnl_usd"]), 4),
            round(float(r["usd_eur_rate"]), 6),
            str(r["fx_source"]),
            round(float(r["gross_pnl_eur"]), 4),
            round(float(r["fees_eur"]), 4),
            round(float(r["net_pnl_eur"]), 4),
            round(float(r["tax_delta_eur"]), 2),
            round(float(r["bucket_ytd_net_eur"]), 4),
            round(float(r["bucket_ytd_tax_eur"]), 2),
            str(r["position_id"]),
            str(r["note"] or ""),
        ])
    return buf.getvalue()
