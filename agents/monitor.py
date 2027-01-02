"""Agent 7 — Monitor: 5m exits, 5s meme quote polling, UNPRICED partial exit handling, 3-miss watchdog, midnight & live venue reconcile, flatten."""
from __future__ import annotations

import functools
import json
import threading
import time
from typing import Any, Dict, List, Optional

from db import DeskDB, load_settings
from feeds import hl_clearinghouse_state, solana_sol_balance, solana_usdc_balance
from governor import RiskGovernor
import ab_shadow
import tax
import smart_wallets
from feeds import jupiter_sell_price

MEME_DEX_JUMP_PCT = 0.25
MEME_DEX_DROP_CONFIRMATIONS = 3
MEME_POOL_GONE_CONFIRMATIONS = 3
NO_RELIABLE_PRICE_MSG = "no reliable price"


def _locked(fn):
    """Serialize position changes between the live exit thread and the main loop."""
    @functools.wraps(fn)
    def wrapper(self, *a, **k):
        lock = getattr(self, "_lock", None)
        if lock is None:
            return fn(self, *a, **k)
        with lock:
            return fn(self, *a, **k)
    return wrapper


class MonitorAgent:
    LIVE_GAP_S = 30.0  # longer than this without a live price = the closed 5m bar has to cover the gap

    def __init__(self, db: DeskDB, governor: RiskGovernor, settings: Optional[Dict[str, Any]] = None):
        self._lock = threading.RLock()
        self._live_since: Optional[float] = None
        self._live_last: Optional[float] = None
        self._gap_stops: Dict[str, float] = {}
        self.db = db
        self.governor = governor
        self.settings = settings or load_settings()
        self.active_positions: Dict[str, Dict[str, Any]] = {}
        self.missed_beats: Dict[str, int] = {}
        self._meme_partial_evt: Optional[Dict[str, Any]] = None
        self._liq_drop_strikes: Dict[str, int] = {}
        self._jupiter_sell_quote_fn = jupiter_sell_price
        self._meme_last_good_px: Dict[str, float] = {}
        self._meme_last_good_ts: Dict[str, float] = {}
        self._meme_drop_streak: Dict[str, int] = {}
        self._meme_price_status: Dict[str, str] = {}
        # Scale-out only reacts to prices observed by this version. Peaks stored in peak_price before
        # this process started are never used; the post-start peak per position is kept in meta so a
        # restart of this version does not forget a level it already saw.
        self._scale_started_at = time.time()
        self._scale_peaks: Dict[str, float] = self._load_scale_peaks()
        with self.db.connect() as conn:
            ab_shadow.ensure_schema(conn)
        self.rebuild_state()

    @_locked
    def rebuild_state(self) -> Dict[str, Dict[str, Any]]:
        self.active_positions = {}
        # Which 5m sub-bars were already applied must survive rebuilds and restarts; otherwise old lows are
        # replayed against a stop that has since been raised, which fakes a trailing exit.
        applied = self._load_applied_bars()
        with self.db.connect() as conn:
            rows = conn.execute("SELECT * FROM positions WHERE status IN ('OPEN', 'UNPRICED')").fetchall()
            for r in rows:
                stop_row = conn.execute("SELECT * FROM orders WHERE cloid = ?", (r["stop_cloid"],)).fetchone()
                pos = dict(r)
                pos["stop_order_status"] = stop_row["status"] if stop_row else "MISSING"
                self._init_trail_state(conn, pos)
                if applied.get(r["id"]):
                    pos["_last_sub_T"] = int(applied[r["id"]])
                self.active_positions[r["id"]] = pos
                if pos.get("lane") == "meme" and self._ab_enabled():
                    ab_shadow.open_rows_for_position(conn, pos, self._mint_of(pos))
        self.db.log_event("monitor", "STATE_REBUILT", f"Rebuilt {len(self.active_positions)} open positions with stops intact")
        self.db.heartbeat("monitor", "OK", f"Tracking {len(self.active_positions)} open positions")
        return self.active_positions

    def _load_scale_peaks(self) -> Dict[str, float]:
        try:
            raw = json.loads(self.db.get_meta("perp_scale_peaks_json", "") or "{}")
            return {str(k): float(v) for k, v in raw.items()}
        except Exception:
            return {}

    def _save_scale_peaks(self) -> None:
        live = {pid: self._scale_peaks[pid] for pid in self.active_positions if pid in self._scale_peaks}
        self._scale_peaks = live
        self.db.set_meta("perp_scale_peaks_json", json.dumps(live))

    def _scale_peak_r(self, pos: Dict[str, Any], observed: Optional[float], entry: float, R: float, sgn: float, better) -> Optional[float]:
        """Best favorable price seen for this position since this version started, in R. None if nothing seen yet."""
        pid = str(pos["id"])
        prev = self._scale_peaks.get(pid)
        if observed is not None:
            cur = float(observed) if prev is None else better(float(prev), float(observed))
            if prev is None or cur != prev:
                self._scale_peaks[pid] = cur
                self._save_scale_peaks()
            prev = cur
        if prev is None or R <= 0:
            return None
        return (sgn * (float(prev) - entry) / R) + 1e-9

    def _load_applied_bars(self) -> Dict[str, int]:
        try:
            raw = json.loads(self.db.get_meta("perp_applied_sub_bars_json", "") or "{}")
            return {str(k): int(v) for k, v in raw.items()}
        except Exception:
            return {}

    def _save_applied_bars(self) -> None:
        self.db.set_meta("perp_applied_sub_bars_json", json.dumps({
            pid: int(p["_last_sub_T"]) for pid, p in self.active_positions.items() if p.get("_last_sub_T")
        }))

    @staticmethod
    def _closed_bars_since_open(pos: Dict[str, Any], bar: Dict[str, Any]) -> int:
        """Number of closed perp bars whose end (T) is after the position opened, given the latest CLOSED bar.
        Stateless, so restarts and repeated 5m cycles on the same 15m bar never double count."""
        t0, t1 = int(bar["t"]), int(bar["T"])
        tf_ms = max(1, t1 - t0 + 1)
        span_ms = t1 - float(pos["opened_at"]) * 1000.0
        if span_ms <= 0:
            return 0
        return int(-(-span_ms // tf_ms))  # ceil

    @_locked
    def check_bar(
        self,
        symbol: str,
        bar: Dict[str, Any],
        funding_rate_hourly: float = 0.0,
        *,
        bar_clock: bool = False,
        count_bar: bool = True,
        accrue_funding: bool = True,
    ) -> List[Dict[str, Any]]:
        """bar_clock=False: legacy behavior (every call = one bar, stops + time rules; memes, tests).
        bar_clock=True (perps, split duties so nothing is double counted or skipped):
          count_bar=False -> STOP PASS on a closed 5m sub-bar: stops/trail/partials only, bar clock untouched.
                             Each sub-bar is processed once per position (covers exactly the window since last cycle).
          count_bar=True  -> CLOCK PASS on the latest closed strategy bar (15m): bars_held = real closed bars since
                             open (stateless, restart-proof); time/stall/failed-breakout rules run only on a new close."""
        closed_events: List[Dict[str, Any]] = []
        for pos_id, pos in list(self.active_positions.items()):
            if pos["symbol"] != symbol:
                continue
            new_bar_closed = True
            run_stop_step = True
            if bar_clock and pos["lane"] == "perp":
                if pos.get("opened_at") is not None and "T" in bar and int(bar["T"]) <= float(pos["opened_at"]) * 1000.0:
                    continue  # bar ended before this position existed (e.g. its own signal bar)
                if count_bar:
                    if "t" not in bar or "T" not in bar or pos.get("opened_at") is None:
                        continue
                    run_stop_step = False
                    held_now = self._closed_bars_since_open(pos, bar)
                    new_bar_closed = held_now > int(pos["bars_held"])
                    bars_held = max(held_now, int(pos["bars_held"]))
                    if not new_bar_closed:
                        continue
                else:
                    sub_T = int(bar.get("T") or 0)
                    if sub_T and sub_T <= int(pos.get("_last_sub_T") or 0):
                        continue  # this 5m sub-bar was already applied to this position
                    if sub_T:
                        pos["_last_sub_T"] = sub_T
                        self._save_applied_bars()
                    new_bar_closed = False
                    bars_held = int(pos["bars_held"])
            else:
                bars_held = int(pos["bars_held"]) + 1
            _adv_fund = (-funding_rate_hourly if str(pos.get("side") or "LONG").upper() == "SHORT" else funding_rate_hourly)
            if pos["lane"] == "perp" and accrue_funding and _adv_fund > 0:
                slice_fund = round(float(pos["notional_usd"]) * (_adv_fund / 12.0), 4)
                pos["funding_usd"] = round(float(pos.get("funding_usd", 0.0)) + slice_fund, 4)

            exit_reason: Optional[str] = None
            exit_px: Optional[float] = None
            if pos["lane"] == "meme":
                bh, bl, bc = float(bar["h"]), float(bar["l"]), float(bar.get("c", bar["l"]))
                if bh == bl == bc:
                    vpx, _ = self._validate_meme_dex_price(pos, bc)
                    if vpx is None:
                        continue
                    bh = bl = bc = vpx
                else:
                    vh, _ = self._validate_meme_dex_price(pos, bh)
                    if vh is None:
                        continue
                    vc, _ = self._validate_meme_dex_price(pos, bc)
                    if vc is None:
                        continue
                    bh = vh
                    bc = vc
                    if bl > bh:
                        bl = bh
                self.ab_tick(pos_id, bh, bl, bc, bar=True, already_validated=True, pos=pos)
                self._meme_partial_evt = None
                exit_reason, exit_px = self._meme_step(pos, bh, bl)
                live = self._drop_confirmed_live_px(pos_id, bc, exit_reason)
                if live is not None:
                    exit_px = live
                if not exit_reason and bars_held >= int(pos["max_bars"]):
                    if not (int(pos.get("trailing_active") or 0) and self._meme_cfg()["disable_time_exit_when_trailing"]):
                        exit_reason, exit_px = "TIME_12", bc
                if self._meme_partial_evt:
                    closed_events.append(self._meme_partial_evt)
                    self._meme_partial_evt = None
            else:
                partial_evt = None
                gap_stop: Optional[float] = None
                if run_stop_step and bar_clock:
                    run_stop_step, gap_stop = self._bar_needs_stop_pass(pos, bar)
                if gap_stop is not None:
                    is_short = str(pos.get("side") or "LONG").upper() == "SHORT"
                    if (float(bar["h"]) >= gap_stop) if is_short else (float(bar["l"]) <= gap_stop):
                        o = float(bar.get("o") or gap_stop)
                        exit_reason, exit_px = "STOP", (max(gap_stop, o) if is_short else min(gap_stop, o))
                if run_stop_step:
                    # A bar that began before this version started may hold older prices: not a scale-out observation.
                    bar_t = bar.get("t")
                    scale_observed = bar_t is None or float(bar_t) / 1000.0 >= self._scale_started_at
                    exit_reason, exit_px, partial_evt = self._perp_step(
                        pos, float(bar["h"]), float(bar["l"]), float(bar["o"]) if bar.get("o") else None,
                        scale_observed=scale_observed,
                    )
                if partial_evt:
                    closed_events.extend(partial_evt if isinstance(partial_evt, list) else [partial_evt])
                # Time / failed-breakout / stall rules are bar-close rules: only evaluate when a new bar closed
                if not exit_reason and new_bar_closed:
                    pcfg = self._perp_cfg()
                    close_px = float(bar["c"])
                    short = str(pos.get("side") or "LONG").upper() == "SHORT"
                    sgn = -1.0 if short else 1.0
                    entry = float(pos["entry_price"])
                    R = self._r_unit(pos)
                    cur_r = (sgn * (close_px - entry) / R) if R > 0 else 0.0
                    if (
                        pcfg["use_failed_breakout_exit"]
                        and 1 <= bars_held <= pcfg["failed_breakout_max_bars"]
                        and ((close_px > entry) if short else (close_px < entry))
                        and cur_r <= pcfg["failed_breakout_min_loss_r"] + 1e-9
                    ):
                        exit_reason, exit_px = "FAILED_BREAKOUT_EXIT", close_px
                    elif bars_held >= self._effective_perp_max_bars(pos, pcfg, bar) and not (int(pos.get("trailing_active") or 0) == 1 and pcfg["disable_time_exit_when_trailing"]):
                        if not pcfg["profit_aware_time_exit"]:
                            exit_reason, exit_px = "TIME_12", close_px
                        else:
                            peak = float(pos.get("peak_price") or entry)
                            peak_r = (sgn * (peak - entry) / R) if R > 0 else 0.0
                            if (
                                int(pos.get("trailing_active") or 0) == 0
                                and peak_r < pcfg["trail_activation_r"]
                                and cur_r < pcfg["time_exit_max_r"]
                            ):
                                exit_reason, exit_px = "TIME_12", close_px
                    elif (
                        pcfg["use_early_stall_exit"]
                        and bars_held >= pcfg["early_stall_bars"]
                        and int(pos.get("trailing_active") or 0) == 0
                        and cur_r <= pcfg["early_stall_max_r"] + 1e-9
                    ):
                        peak = float(pos.get("peak_price") or entry)
                        peak_r = (sgn * (peak - entry) / R) if R > 0 else 0.0
                        if peak_r < pcfg["trail_activation_r"] and peak_r < pcfg["breakeven_r"]:
                            exit_reason, exit_px = "EARLY_STALL_EXIT", close_px

            if exit_reason and exit_px is not None:
                evt = self._close_position(pos, exit_px, exit_reason, bars_held)
                if evt.get("no_reliable_price"):
                    continue
                self.active_positions.pop(pos_id, None)
                if not evt.get("already_closed"):
                    closed_events.append(evt)
            else:
                pos["bars_held"] = bars_held
                with self.db.connect() as conn:
                    conn.execute("UPDATE positions SET bars_held=?, funding_usd=? WHERE id=?", (bars_held, float(pos.get("funding_usd", 0.0)), pos_id))
                    if pos["lane"] == "meme":
                        conn.execute("UPDATE ab_shadow_trades SET bars_held=? WHERE variant='A' AND source_position_id=? AND status='OPEN'", (bars_held, pos_id))
        return closed_events

    # ---------- live perp exits (every ~2s) ----------
    @_locked
    def mark_live_coverage(self, now: Optional[float] = None) -> None:
        """Remember since when prices have been watched without a gap."""
        t = float(now if now is not None else time.time())
        if self._live_last is None or t - self._live_last > self.LIVE_GAP_S:
            self._live_since = t
            self._gap_stops = {pid: float(p["stop_price"]) for pid, p in self.active_positions.items() if p.get("lane") == "perp"}
        self._live_last = t

    @_locked
    def check_perp_live(self, mids: Dict[str, float], book_fn=None, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Check every open perp against the live mid. Exits fill at the real order book for the position's size."""
        events: List[Dict[str, Any]] = []
        self.mark_live_coverage(now)
        for pos_id, pos in list(self.active_positions.items()):
            if pos.get("lane") != "perp":
                continue
            if not self._db_still_open(pos_id):  # closed from the HUD
                self.active_positions.pop(pos_id, None)
                continue
            px = float(mids.get(pos["symbol"]) or 0.0)
            if px <= 0.0:
                continue
            reason, level, partial = self._perp_step(pos, px, px, px)
            if partial:
                events.extend(partial if isinstance(partial, list) else [partial])
            if not reason:
                continue
            fill, exact = float(level), reason == "TAKE_PROFIT"  # take profit = resting limit at its level
            if not exact and book_fn is not None:
                vwap = self._exit_vwap(pos, book_fn)
                if vwap:
                    short = str(pos.get("side") or "LONG").upper() == "SHORT"
                    fill, exact = (max(fill, vwap) if short else min(fill, vwap)), True
            evt = self._close_position(pos, fill, reason, int(pos["bars_held"]), px_is_fill=exact)
            self.active_positions.pop(pos_id, None)
            if not evt.get("already_closed"):
                events.append(evt)
        return events

    @staticmethod
    def _exit_vwap(pos: Dict[str, Any], book_fn) -> Optional[float]:
        """Average price for closing the full size against the current book; None if unavailable."""
        from agents.cost import walk_book
        try:
            book = book_fn(pos["symbol"])
            levels = book["asks"] if str(pos.get("side") or "LONG").upper() == "SHORT" else book["bids"]
            walked = walk_book(levels, float(pos["qty"]) * float(levels[0][0]))
            return float(walked["vwap"] if walked["filled"] else walked["worst_px"]) or None
        except Exception:
            return None

    def _bar_needs_stop_pass(self, pos: Dict[str, Any], bar: Dict[str, Any]) -> tuple[bool, Optional[float]]:
        """Closed 5m bars are only the backup for times without live prices. Re-checking a bar the live engine
        already watched would compare its early lows with a stop that was raised later in the same bar.
        Returns (run the normal stop step, stop level that applied before live prices started)."""
        if self._live_since is None or self._live_last is None or "t" not in bar or "T" not in bar:
            return True, None
        t0, t1 = float(bar["t"]) / 1000.0, float(bar["T"]) / 1000.0
        opened = float(pos.get("opened_at") or 0.0)
        if t1 < self._live_since:
            return True, None
        if t1 > self._live_last + self.LIVE_GAP_S:
            return not int(pos.get("trailing_active") or 0), None
        if t0 >= self._live_since or opened >= self._live_since:
            return False, None
        return False, self._gap_stops.get(pos["id"])

    def _ensure_meme_price_state(self) -> None:
        if not hasattr(self, "_meme_last_good_px"):
            self._meme_last_good_px = {}
        if not hasattr(self, "_meme_prev_good_px"):
            self._meme_prev_good_px = {}
        if not hasattr(self, "_meme_last_good_ts"):
            self._meme_last_good_ts = {}
        if not hasattr(self, "_meme_drop_streak"):
            self._meme_drop_streak = {}
        if not hasattr(self, "_meme_price_status"):
            self._meme_price_status = {}
        if not hasattr(self, "_meme_valid_src"):
            self._meme_valid_src: Dict[str, str] = {}
        if not hasattr(self, "_meme_empty_streak"):
            self._meme_empty_streak: Dict[str, int] = {}

    @staticmethod
    def _decimals_of(pos: Dict[str, Any]) -> int:
        try:
            snap = json.loads(pos["wallet_snap_json"]) if pos.get("wallet_snap_json") else {}
            if snap.get("decimals") is not None:
                return int(snap["decimals"])
        except Exception:
            pass
        return 6

    def _get_meme_last_good(self, sid: str, fallback_entry: float = 0.0) -> float:
        self._ensure_meme_price_state()
        if sid in self._meme_last_good_px and self._meme_last_good_px[sid] > 0.0:
            return float(self._meme_last_good_px[sid])
        # Seed from persisted meme_marks_json if available (e.g. fresh manual_close monitor or restart)
        if not sid.startswith("C:") and getattr(self, "db", None) is not None:
            try:
                raw = self.db.get_meta("meme_marks_json", "")
                if raw:
                    mm = (json.loads(raw) or {}).get(sid) or {}
                    mpx = float(mm.get("px") or 0.0)
                    if mpx > 0.0:
                        self._meme_last_good_px[sid] = mpx
                        return mpx
            except Exception:
                pass
        if fallback_entry > 0.0:
            self._meme_last_good_px[sid] = float(fallback_entry)
            return float(fallback_entry)
        return 0.0

    def _set_meme_last_good(self, sid: str, px: float) -> None:
        self._ensure_meme_price_state()
        if px > 0.0:
            prev = self._meme_last_good_px.get(sid)
            if prev is not None and prev > 0.0:
                self._meme_prev_good_px[sid] = float(prev)
            self._meme_last_good_px[sid] = float(px)
            self._meme_last_good_ts[sid] = time.time()

    def _set_meme_price_status(self, sid: str, status: str) -> None:
        self._ensure_meme_price_state()
        self._meme_price_status[sid] = str(status or "")
        if not sid.startswith("C:") and getattr(self, "db", None) is not None:
            try:
                raw = self.db.get_meta("meme_marks_json", "")
                marks = json.loads(raw) if raw else {}
                if not isinstance(marks, dict):
                    marks = {}
                cur = dict(marks.get(sid) or {})
                lg = self._meme_last_good_px.get(sid)
                if lg and lg > 0.0:
                    cur["px"] = float(lg)
                cur["ts"] = float(self._meme_last_good_ts.get(sid) or cur.get("ts") or time.time())
                cur["price_status"] = str(status or "")
                marks[sid] = cur
                self.db.set_meta("meme_marks_json", json.dumps(marks))
            except Exception:
                pass

    def get_meme_price_status(self, pos_id: str) -> str:
        self._ensure_meme_price_state()
        return str(self._meme_price_status.get(pos_id) or "")

    def get_meme_last_good_price(self, pos_id: str) -> Optional[float]:
        self._ensure_meme_price_state()
        px = self._meme_last_good_px.get(pos_id)
        return float(px) if (px is not None and px > 0.0) else None

    def get_meme_mark(self, pos_id: str) -> Optional[Dict[str, Any]]:
        """Validated HUD mark payload for a meme position (never returns an unconfirmed DexScreener spike)."""
        self._ensure_meme_price_state()
        px = self._meme_last_good_px.get(pos_id)
        status = self._meme_price_status.get(pos_id, "")
        if px is None and not status:
            return None
        out: Dict[str, Any] = {
            "px": float(px or 0.0),
            "ts": float(self._meme_last_good_ts.get(pos_id) or time.time()),
        }
        if status:
            out["price_status"] = status
        return out

    def _fetch_jupiter_sell_price(
        self,
        pos_or_row: Dict[str, Any],
        *,
        mint: Optional[str] = None,
        decimals: Optional[int] = None,
        qty_ui: Optional[float] = None,
    ) -> Optional[float]:
        eff_mint = mint or pos_or_row.get("mint") or self._mint_of(pos_or_row)
        if not eff_mint:
            return None
        eff_dec = int(decimals) if decimals is not None else self._decimals_of(pos_or_row)
        eff_qty = float(qty_ui if qty_ui is not None else pos_or_row.get("qty") or 0.0)
        if eff_qty <= 0.0:
            return None
        try:
            q = self._jupiter_sell_quote_fn(str(eff_mint), eff_qty, decimals=eff_dec, timeout=3.5)
            if q and float(q.get("price") or 0.0) > 0.0:
                return float(q["price"])
        except Exception:
            pass
        return None

    def _validate_meme_dex_price(
        self,
        pos_or_row: Dict[str, Any],
        dex_px: float,
        *,
        source_id: Optional[str] = None,
        mint: Optional[str] = None,
        decimals: Optional[int] = None,
        qty_ui: Optional[float] = None,
    ) -> tuple[Optional[float], str]:
        """Validate a DexScreener meme price tick before updating peak, stop, partial, HUD, or shadow C.
        - Within 25% of last good price: accept and update last good price.
        - Moved > 25%: confirm with Jupiter. Not confirmed -> ignore tick.
        - No Jupiter quote: above last good -> ignore; drop below last good seen 3x in a row -> real (rugs still close)."""
        self._ensure_meme_price_state()
        sid = source_id or str(pos_or_row.get("source_position_id") or pos_or_row.get("id") or "")
        px_out, src = self._validate_meme_dex_price_inner(
            pos_or_row, dex_px, sid, mint=mint, decimals=decimals, qty_ui=qty_ui,
        )
        if dex_px > 0.0:
            self._meme_empty_streak[sid] = 0  # any non-empty DexScreener answer resets the empty/zero counter
        if px_out is not None:
            self._meme_valid_src[sid] = src
        return px_out, src

    def _validate_meme_dex_price_inner(
        self,
        pos_or_row: Dict[str, Any],
        dex_px: float,
        sid: str,
        *,
        mint: Optional[str] = None,
        decimals: Optional[int] = None,
        qty_ui: Optional[float] = None,
    ) -> tuple[Optional[float], str]:
        if dex_px <= 0.0:
            return None, "invalid"
        last_good = self._get_meme_last_good(sid, float(pos_or_row.get("entry_price") or 0.0))
        rel_move = (abs(dex_px - last_good) / last_good) if last_good > 0.0 else 0.0
        if rel_move <= MEME_DEX_JUMP_PCT + 1e-12:
            self._meme_drop_streak[sid] = 0
            self._set_meme_price_status(sid, "")
            self._set_meme_last_good(sid, dex_px)
            return float(dex_px), "dexscreener"

        # DexScreener moved >25% from last good price -> confirm with Jupiter.
        jup_px = self._fetch_jupiter_sell_price(pos_or_row, mint=mint, decimals=decimals, qty_ui=qty_ui)
        if jup_px is not None and jup_px > 0.0:
            same_dir = (dex_px > last_good and jup_px > last_good) or (dex_px < last_good and jup_px < last_good)
            ratio = dex_px / jup_px
            close_to_dex = (1.0 / (1.0 + MEME_DEX_JUMP_PCT)) <= ratio <= (1.0 + MEME_DEX_JUMP_PCT)
            jup_confirms_drop = (
                dex_px < last_good
                and jup_px < last_good
                and ((last_good - jup_px) / last_good) > MEME_DEX_JUMP_PCT
            )
            self._meme_drop_streak[sid] = 0
            if same_dir and (close_to_dex or jup_confirms_drop):
                self._set_meme_price_status(sid, "")
                self._set_meme_last_good(sid, jup_px)
                return float(jup_px), "jupiter_live"
            # DexScreener not confirmed, but Jupiter has a quote: Jupiter decides this check
            # (stop, trailing stop, time exit, HUD mark).
            self._set_meme_price_status(sid, "")
            self._set_meme_last_good(sid, jup_px)
            return float(jup_px), "jupiter_live"

        # No Jupiter quote available
        if dex_px > last_good:
            self._meme_drop_streak[sid] = 0
            return None, "unconfirmed_dex_jump"

        # Drop below last good price with no Jupiter quote: 3 consecutive drops count as real (rugs still close)
        streak = self._meme_drop_streak.get(sid, 0) + 1
        self._meme_drop_streak[sid] = streak
        if streak < MEME_DEX_DROP_CONFIRMATIONS:
            self._set_meme_price_status(sid, NO_RELIABLE_PRICE_MSG)
            return None, "drop_unconfirmed"
        self._set_meme_price_status(sid, "")
        self._set_meme_last_good(sid, dex_px)
        return float(dex_px), "dexscreener_drop_confirmed"

    def _drop_confirmed_live_px(self, sid: str, live_px: float, reason: Optional[str]) -> Optional[float]:
        """No Jupiter + Dex drop confirmed 3x in a row: book the live DexScreener price, never the higher stop."""
        self._ensure_meme_price_state()
        if reason in ("STOP", "TRAILING_STOP") and self._meme_valid_src.get(sid) == "dexscreener_drop_confirmed" and live_px > 0:
            return float(live_px)
        return None

    def _meme_empty_answer(
        self,
        sid: str,
        pos_or_row: Dict[str, Any],
        *,
        mint: Optional[str] = None,
        decimals: Optional[int] = None,
        qty_ui: Optional[float] = None,
    ) -> tuple[Optional[float], bool]:
        """Empty/zero DexScreener answer. Returns (jupiter_px, book_zero).
        Jupiter quote -> use it (caller runs the normal stop/trail check). No Jupiter -> count; book 0 only on the 3rd in a row."""
        self._ensure_meme_price_state()
        jup_px = self._fetch_jupiter_sell_price(pos_or_row, mint=mint, decimals=decimals, qty_ui=qty_ui)
        if jup_px is not None and jup_px > 0.0:
            self._meme_empty_streak[sid] = 0
            self._meme_drop_streak[sid] = 0
            self._meme_valid_src[sid] = "jupiter_live"
            self._set_meme_price_status(sid, "")
            self._set_meme_last_good(sid, jup_px)
            return float(jup_px), False
        n = self._meme_empty_streak.get(sid, 0) + 1
        self._meme_empty_streak[sid] = n
        if n < MEME_POOL_GONE_CONFIRMATIONS:
            self._set_meme_price_status(sid, NO_RELIABLE_PRICE_MSG)
            return None, False
        return None, True

    @_locked
    def check_meme_price(self, pos_id: str, px: float, dex_tick: bool = True) -> Optional[Dict[str, Any]]:
        """Live 20s price check for an open meme position (no bar increment).
        Returns the close event, or the PARTIAL_2R event (evt["partial"]=True); a close that follows a partial
        on the same tick carries it as evt["partial_evt"]."""
        pos = self.active_positions.get(pos_id)
        if not pos or px <= 0:
            return None
        if dex_tick:
            valid_px, _ = self._validate_meme_dex_price(pos, float(px))
            if valid_px is None:
                return None
        else:
            valid_px = float(px)
        self.ab_tick(pos_id, valid_px, valid_px, valid_px, bar=False, already_validated=True, pos=pos)
        self._meme_partial_evt = None
        reason, exit_px = self._meme_step(pos, valid_px, valid_px)
        live = self._drop_confirmed_live_px(pos_id, valid_px, reason)
        if live is not None:
            exit_px = live
        partial, self._meme_partial_evt = self._meme_partial_evt, None
        if not reason:
            return partial
        evt = self._close_position(pos, exit_px, reason, int(pos["bars_held"]))
        if evt.get("no_reliable_price"):
            return partial
        self.active_positions.pop(pos_id, None)
        if evt.get("already_closed"):
            return None
        if partial:
            evt["partial_evt"] = partial
        return evt

    # ---------- Solana meme A/B shadow (Strategy C) ----------
    def _ab_enabled(self) -> bool:
        return str((self.settings.get("meme_exit") or {}).get("ab_shadow_c_enabled", True)).lower() in ("true", "1", "yes")

    @staticmethod
    def _mint_of(pos: Dict[str, Any]) -> Optional[str]:
        try:
            return (json.loads(pos["wallet_snap_json"]) if pos.get("wallet_snap_json") else {}).get("mint")
        except Exception:
            return None

    def _source_snap(self, conn, source_id: str, pos: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        if pos and pos.get("wallet_snap_json"):
            try:
                return json.loads(pos["wallet_snap_json"])
            except Exception:
                return {}
        try:
            r = conn.execute("SELECT wallet_snap_json FROM positions WHERE id=?", (source_id,)).fetchone()
            if r and r["wallet_snap_json"]:
                return json.loads(r["wallet_snap_json"])
        except Exception:
            pass
        return {}

    def ab_tick(
        self,
        source_id: str,
        hi: float,
        lo: float,
        close: float,
        bar: bool = False,
        *,
        already_validated: bool = False,
        pos: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """Advance open Strategy C shadow rows for a source position (works even after Strategy A closed).
        Applies the same Jupiter-first & 25% jump / 3-drop price rules as Strategy A."""
        if not self._ab_enabled() or hi <= 0:
            return []
        cfg = self._meme_cfg()
        evts: List[Dict[str, Any]] = []
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM ab_shadow_trades WHERE variant='C' AND status='OPEN' AND source_position_id=?",
                (source_id,),
            ).fetchall()
            snap = self._source_snap(conn, source_id, pos=pos) if rows else {}
            snap_dec = int(snap["decimals"]) if snap.get("decimals") is not None else 6
            for r in rows:
                row = dict(r)
                mint = row.get("mint") or snap.get("mint")
                c_sid = source_id
                r_hi, r_lo, r_close = float(hi), float(lo), float(close)
                if not already_validated:
                    if r_hi == r_lo == r_close:
                        vpx, _ = self._validate_meme_dex_price(
                            row, r_close, source_id=c_sid, mint=mint, decimals=snap_dec, qty_ui=float(row["qty"]),
                        )
                        if vpx is None:
                            continue
                        r_hi = r_lo = r_close = vpx
                    else:
                        vh, _ = self._validate_meme_dex_price(
                            row, r_hi, source_id=c_sid, mint=mint, decimals=snap_dec, qty_ui=float(row["qty"]),
                        )
                        if vh is None:
                            continue
                        vc, _ = self._validate_meme_dex_price(
                            row, r_close, source_id=c_sid, mint=mint, decimals=snap_dec, qty_ui=float(row["qty"]),
                        )
                        if vc is None:
                            continue
                        r_hi = vh
                        r_close = vc
                        if r_lo > r_hi:
                            r_lo = r_hi
                res = ab_shadow.c_step(row, r_hi, r_lo, r_close, bar, cfg)
                if res:
                    c_pos_proxy = {
                        "id": source_id,
                        "source_position_id": source_id,
                        "lane": "meme",
                        "entry_price": float(row["entry_price"]),
                        "qty": float(row["qty"]),
                        "mint": mint,
                    }
                    exec_px, _src = self._resolve_meme_paper_exit_price(
                        c_pos_proxy, float(res["exit_price"]), qty_override=float(row["qty"]),
                        reason=str(res["exit_reason"]), source_id=c_sid, mint=mint, decimals=snap_dec,
                    )
                    if exec_px is None:
                        # No reliable price -> keep shadow C open
                        continue
                    if _src != "jupiter_live":
                        live = self._drop_confirmed_live_px(c_sid, r_close, str(res["exit_reason"]))
                        if live is not None and _src == "dexscreener_fallback":
                            exec_px = live
                    evts.append(ab_shadow.close_c(conn, row, exec_px, res["exit_reason"]))
                else:
                    conn.execute(
                        "UPDATE ab_shadow_trades SET stop_price=?, peak_price=?, trailing_active=?, bars_held=? WHERE id=?",
                        (float(row["stop_price"]), float(row["peak_price"]), int(row["trailing_active"]), int(row["bars_held"]), row["id"]),
                    )
        for ev in evts:
            self.db.log_event("monitor", "AB_SHADOW_CLOSED", f"[C shadow] {ev['symbol']} {ev['exit_reason']} net=${ev['net_pnl_usd']:+.2f}", symbol=ev["symbol"])
        return evts

    def ab_open_orphans(self) -> List[Dict[str, Any]]:
        """Open C shadow rows whose Strategy A position already closed (still need live price polling)."""
        with self.db.connect() as conn:
            rows = ab_shadow.open_c_rows(conn)
        return [r for r in rows if r["source_position_id"] not in self.active_positions]

    def ab_tripwire(self, source_id: str, snap: Dict[str, Any], px: float, liq: float,
                    dev_bal: Optional[float] = None, holders_bal: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
        reason = self._tripwire_reason(snap, px, liq, dev_bal, holders_bal)
        if reason == "POOL_GONE":
            with self.db.connect() as conn:
                c_rows = [dict(r) for r in conn.execute(
                    "SELECT * FROM ab_shadow_trades WHERE variant='C' AND status='OPEN' AND source_position_id=?",
                    (source_id,),
                ).fetchall()]
            if not c_rows:
                return []
            c0 = c_rows[0]
            snap_dec0 = int(snap["decimals"]) if (snap and snap.get("decimals") is not None) else 6
            jup_px, book_zero = self._meme_empty_answer(
                source_id, c0, mint=c0.get("mint") or (snap.get("mint") if snap else None),
                decimals=snap_dec0, qty_ui=float(c0["qty"]),
            )
            if jup_px is not None:
                return self.ab_tick(source_id, jup_px, jup_px, jup_px, bar=False, already_validated=True)
            if not book_zero:
                return []
        elif px > 0:
            self._ensure_meme_price_state()
            self._meme_empty_streak[source_id] = 0
        if not reason:
            return []
        snap_dec = int(snap["decimals"]) if (snap and snap.get("decimals") is not None) else 6
        evts: List[Dict[str, Any]] = []
        with self.db.connect() as conn:
            for r in conn.execute(
                "SELECT * FROM ab_shadow_trades WHERE variant='C' AND status='OPEN' AND source_position_id=?",
                (source_id,),
            ).fetchall():
                row = dict(r)
                mint = row.get("mint") or (snap.get("mint") if snap else None)
                c_pos_proxy = {
                    "id": source_id,
                    "source_position_id": source_id,
                    "lane": "meme",
                    "entry_price": float(row["entry_price"]),
                    "qty": float(row["qty"]),
                    "mint": mint,
                }
                exec_px, _ = self._resolve_meme_paper_exit_price(
                    c_pos_proxy, max(float(px), 0.0), qty_override=float(row["qty"]),
                    reason=reason, source_id=source_id, mint=mint, decimals=snap_dec,
                )
                if exec_px is None:
                    continue
                evts.append(ab_shadow.close_c(conn, row, exec_px, reason))
        return evts

    # ---------- trailing-stop engine ----------
    def _meme_cfg(self) -> Dict[str, Any]:
        c = dict(self.settings.get("meme_exit") or {})
        partial_r = c.get("partial_take_r", c.get("partial_r", 2.5))
        if "partial_take_pct" in c:
            partial_pct = float(c["partial_take_pct"])
        elif "partial_fraction" in c:
            partial_pct = float(c["partial_fraction"]) * 100.0
        else:
            partial_pct = 25.0
        return {"trail_activation_r": float(c.get("trail_activation_r", 1.5)), "trail_pct": float(c.get("trail_pct", 18.0)),
                "partial_take_r": float(partial_r), "partial_take_pct": partial_pct,
                "c_trail_pct": float(c.get("ab_shadow_c_trail_pct", 15.0)), "c_tight_trail_pct": float(c.get("ab_shadow_c_tight_trail_pct", 10.0)),
                "tight_trail_r": float(c.get("tight_trail_r", 4.0)), "tight_trail_pct": float(c.get("tight_trail_pct", 14.0)),
                "disable_time_exit_when_trailing": str(c.get("disable_time_exit_when_trailing", True)).lower() in ("true", "1", "yes")}

    def _perp_cfg(self) -> Dict[str, Any]:
        c = dict(self.settings.get("perp_exit") or {})
        f = lambda k, d: float(c.get(k, d))
        b = lambda k, d: str(c.get(k, d)).lower() in ("true", "1", "yes")
        return {
            "stop_loss_r": f("stop_loss_r", 1.0),
            "take_profit_r": f("take_profit_r", 0.0),
            "breakeven_r": f("breakeven_r", 1.0),
            "breakeven_offset_r": f("breakeven_offset_r", 0.1),
            "use_fee_covered_breakeven": b("use_fee_covered_breakeven", False),
            "fee_covered_breakeven_r": f("fee_covered_breakeven_r", 0.20),
            "fee_covered_breakeven_min_bp": f("fee_covered_breakeven_min_bp", 15.0),
            "trail_activation_r": f("trail_activation_r", 1.4),
            "early_trail_r": f("early_trail_r", 0.55),
            "partial_r": f("partial_r", 2.0),
            "partial_fraction": f("partial_fraction", 0.30),
            # Two-step scale-out: fractions are shares of the ORIGINAL position size.
            "scale_out_enabled": b("scale_out_enabled", False),
            "scale_out_1_r": f("scale_out_1_r", 0.75),
            "scale_out_1_fraction": f("scale_out_1_fraction", 0.30),
            "scale_out_2_r": f("scale_out_2_r", 1.5),
            "scale_out_2_fraction": f("scale_out_2_fraction", 0.50),
            "runner_trail_r": f("runner_trail_r", 0.45),
            "tight_trail_r": f("tight_trail_r", 3.0),
            "tight_trail_distance_r": f("tight_trail_distance_r", 0.35),
            "disable_time_exit_when_trailing": b("disable_time_exit_when_trailing", True),
            "profit_aware_time_exit": b("profit_aware_time_exit", False),
            "time_exit_max_r": f("time_exit_max_r", 0.35),
            "use_extended_5m_time_stop": b("use_extended_5m_time_stop", False),
            "extended_5m_time_bars": int(c.get("extended_5m_time_bars", 48)),
            "use_midway_risk_reduction": b("use_midway_risk_reduction", False),
            "midway_reduce_r": f("midway_reduce_r", 0.65),
            "midway_stop_r": f("midway_stop_r", -0.35),
            "use_failed_breakout_exit": b("use_failed_breakout_exit", False),
            "failed_breakout_max_bars": int(c.get("failed_breakout_max_bars", 2)),
            "failed_breakout_min_loss_r": f("failed_breakout_min_loss_r", -0.35),
            "use_early_stall_exit": b("use_early_stall_exit", False),
            "early_stall_bars": int(c.get("early_stall_bars", 6)),
            "early_stall_max_r": f("early_stall_max_r", 0.20),
        }

    def _effective_perp_max_bars(self, pos: Dict[str, Any], pcfg: Dict[str, Any], bar: Optional[Dict[str, Any]] = None) -> int:
        base_max = int(pos["max_bars"])
        if not pcfg.get("use_extended_5m_time_stop"):
            return base_max
        if bar is not None and "t" in bar and "T" in bar:
            bar_ms = int(bar["T"]) - int(bar["t"]) + 1
            if bar_ms >= 600_000:
                return base_max
        tf = str(
            pos.get("timeframe")
            or (self.settings.get("scout") or {}).get("perp_timeframe")
            or "5m"
        ).strip().lower()
        if tf == "5m":
            return max(base_max, int(pcfg.get("extended_5m_time_bars", 48)))
        return base_max

    def _init_trail_state(self, conn, pos: Dict[str, Any]) -> None:
        changed = False
        if pos.get("initial_stop_price") is None:
            pos["initial_stop_price"] = float(pos["stop_price"]); changed = True
        if pos.get("peak_price") is None:
            pos["peak_price"] = float(pos["entry_price"]); changed = True
        pos["trailing_active"] = int(pos.get("trailing_active") or 0)
        pos["partial_taken"] = int(pos.get("partial_taken") or 0)
        if changed and pos.get("lane") == "perp":
            cfg = self._perp_cfg()
            sgn = -1.0 if str(pos.get("side") or "LONG").upper() == "SHORT" else 1.0
            entry, R = float(pos["entry_price"]), self._r_unit(pos)
            if 0.0 < cfg["stop_loss_r"] < 1.0:
                pos["stop_price"] = round(entry - sgn * cfg["stop_loss_r"] * R, 8)
                conn.execute("UPDATE orders SET limit_price=? WHERE cloid=?", (pos["stop_price"], pos.get("stop_cloid")))
            if cfg["take_profit_r"] > 0.0:
                pos["target_price"] = round(entry + sgn * cfg["take_profit_r"] * R, 8)
        if changed:
            conn.execute("UPDATE positions SET initial_stop_price=?, peak_price=?, stop_price=?, target_price=? WHERE id=?",
                         (pos["initial_stop_price"], pos["peak_price"], float(pos["stop_price"]), float(pos["target_price"]), pos["id"]))

    def _persist_trail(self, pos: Dict[str, Any]) -> None:
        with self.db.connect() as conn:
            conn.execute("UPDATE positions SET stop_price=?, peak_price=?, trailing_active=?, partial_taken=?, initial_stop_price=?, qty=?, notional_usd=?, risk_usd=?, fees_usd=?, slippage_usd=?, funding_usd=? WHERE id=?",
                         (float(pos["stop_price"]), float(pos["peak_price"]), int(pos["trailing_active"]), int(pos.get("partial_taken") or 0),
                          float(pos["initial_stop_price"]), float(pos["qty"]), float(pos["notional_usd"]), float(pos["risk_usd"]), float(pos["fees_usd"]),
                          float(pos.get("slippage_usd") or 0.0), float(pos.get("funding_usd") or 0.0), pos["id"]))
            if pos.get("lane") == "meme":
                ab_shadow.mirror_a_trail(conn, pos)

    def _r_unit(self, pos: Dict[str, Any]) -> float:
        init = float(pos.get("initial_stop_price") if pos.get("initial_stop_price") is not None else pos["stop_price"])
        return max(abs(float(pos["entry_price"]) - init), 1e-12)

    def _meme_step(self, pos: Dict[str, Any], hi: float, lo: float):
        """Meme Strategy A: BE+trail at +1.5R, bank partial_take_pct at +partial_take_r, trail rest trail_pct (tight above +4R)."""
        if pos.get("initial_stop_price") is None:
            pos["initial_stop_price"] = float(pos["stop_price"])
        cfg = self._meme_cfg()
        entry = float(pos["entry_price"]); R = self._r_unit(pos)
        old = (float(pos["stop_price"]), float(pos.get("peak_price") or entry), int(pos.get("trailing_active") or 0))
        pos["peak_price"] = max(float(pos.get("peak_price") or entry), hi)
        pos["trailing_active"] = int(pos.get("trailing_active") or 0)
        peak_r = (pos["peak_price"] - entry) / R
        if peak_r >= cfg["trail_activation_r"] - 1e-9:
            pos["trailing_active"] = 1
            if (not int(pos.get("partial_taken") or 0) and cfg["partial_take_pct"] > 0
                    and peak_r >= cfg["partial_take_r"] - 1e-9):
                self._meme_partial_evt = self._take_partial(pos, entry + cfg["partial_take_r"] * R, cfg["partial_take_pct"] / 100.0)
            pct = cfg["tight_trail_pct"] if peak_r >= cfg["tight_trail_r"] - 1e-9 else cfg["trail_pct"]
            new_stop = max(float(pos["stop_price"]), entry, pos["peak_price"] * (1.0 - pct / 100.0))
            if new_stop > float(pos["stop_price"]):
                pos["stop_price"] = new_stop
        if (float(pos["stop_price"]), pos["peak_price"], pos["trailing_active"]) != old:
            self._persist_trail(pos)
        if lo <= float(pos["stop_price"]):
            return ("TRAILING_STOP" if pos["trailing_active"] else "STOP"), float(pos["stop_price"])
        return None, None

    def _perp_step(self, pos: Dict[str, Any], hi: float, lo: float, open_px: Optional[float] = None,
                   scale_observed: bool = True):
        """Perp stepped runner: +1R stop->BE+offset; +1.4R trail 0.55R; +2R partial & trail 0.45R; +3R trail 0.35R. LONG & SHORT."""
        if pos.get("initial_stop_price") is None:
            pos["initial_stop_price"] = float(pos["stop_price"])
        cfg = self._perp_cfg()
        short = str(pos.get("side") or "LONG").upper() == "SHORT"
        sgn = -1.0 if short else 1.0
        entry = float(pos["entry_price"]); R = self._r_unit(pos); stop = float(pos["stop_price"])
        adverse, favorable = (hi, lo) if short else (lo, hi)
        hit = (adverse >= stop) if short else (adverse <= stop)
        if hit:  # conservative: stop checked first within a bar
            # A bar that opens beyond the stop cannot fill at the stop: use the worse of stop and open.
            fill = stop if not open_px else (max(stop, open_px) if short else min(stop, open_px))
            if int(pos.get("trailing_active") or 0):
                return "TRAILING_STOP", fill, None
            if abs(stop - entry) <= 1e-12 * max(1.0, abs(entry)) or ((stop <= entry) if short else (stop >= entry)):
                return "BREAKEVEN_STOP", fill, None
            return "STOP", fill, None
        if cfg["take_profit_r"] > 0.0:
            tp = entry + sgn * cfg["take_profit_r"] * R
            if (favorable <= tp) if short else (favorable >= tp):
                return "TAKE_PROFIT", tp, None
        better = min if short else max
        before = (stop, pos.get("peak_price"), int(pos.get("trailing_active") or 0), int(pos.get("partial_taken") or 0))
        peak = better(float(pos.get("peak_price") or entry), favorable)
        pos["peak_price"] = peak
        peak_r = (sgn * (peak - entry) / R if R > 0 else 0.0) + 1e-9  # float tolerance at exact tier prices
        partial_evt = None
        new_stop = stop
        if cfg["use_midway_risk_reduction"] and cfg["midway_reduce_r"] > 0 and peak_r >= cfg["midway_reduce_r"] and peak_r < cfg["breakeven_r"]:
            mid_stop = entry + sgn * cfg["midway_stop_r"] * R
            cand_stop = better(new_stop, mid_stop)
            if cand_stop != new_stop:
                new_stop = cand_stop
                self.db.log_event("monitor", "MIDWAY_STOP_TIGHTENED", f"{pos['symbol']} {'SHORT' if short else 'LONG'} +{cfg['midway_reduce_r']}R -> stop to {cfg['midway_stop_r']}R ({mid_stop:.6g})", symbol=pos["symbol"])
        if cfg["use_fee_covered_breakeven"]:
            be_offset = max(
                cfg["fee_covered_breakeven_r"] * R,
                entry * (cfg["fee_covered_breakeven_min_bp"] / 10000.0),
            )
            be_label = f"BE+max({cfg['fee_covered_breakeven_r']}R,{cfg['fee_covered_breakeven_min_bp']:g}bp)"
        else:
            be_offset = cfg["breakeven_offset_r"] * R
            be_label = f"BE+{cfg['breakeven_offset_r']}R"
        be_px = entry + sgn * be_offset
        if cfg["breakeven_r"] > 0 and peak_r >= cfg["breakeven_r"]:
            was_loss_side = (stop > entry) if short else (stop < entry)
            new_stop = better(new_stop, be_px)
            if was_loss_side and new_stop != stop:
                self.db.log_event("monitor", "BREAKEVEN_RATCHET", f"{pos['symbol']} {'SHORT' if short else 'LONG'} +{cfg['breakeven_r']}R -> stop to {be_label} {be_px:.6g}", symbol=pos["symbol"])
        if cfg["scale_out_enabled"] and not cfg["partial_fraction"] > 0:
            scale_r = self._scale_peak_r(pos, favorable if scale_observed else None, entry, R, sgn, better)
            partial_evt = (self._perp_scale_out(pos, cfg, scale_r, entry, R, sgn) or None) if scale_r is not None else None
            if partial_evt:
                pos["peak_price"] = better(float(pos.get("peak_price") or peak), peak)
                peak = pos["peak_price"]
        elif cfg["partial_fraction"] > 0 and peak_r >= cfg["partial_r"] and not int(pos.get("partial_taken") or 0):
            target = entry + sgn * cfg["partial_r"] * R
            partial_evt = self._take_partial(pos, target, cfg["partial_fraction"])
            pos["peak_price"] = better(float(pos.get("peak_price") or peak), peak)
            peak = pos["peak_price"]
        if peak_r >= cfg["trail_activation_r"]:
            pos["trailing_active"] = 1
            if peak_r >= cfg["tight_trail_r"]:
                tr = cfg["tight_trail_distance_r"]
            elif peak_r >= cfg["partial_r"]:
                tr = cfg["runner_trail_r"]
            else:
                tr = cfg["early_trail_r"]
            new_stop = better(new_stop, be_px, peak - sgn * tr * R)
        new_stop = better(new_stop, float(pos["stop_price"]))
        pos["stop_price"] = new_stop
        after = (new_stop, pos.get("peak_price"), int(pos.get("trailing_active") or 0), int(pos.get("partial_taken") or 0))
        if after != before:
            self._persist_trail(pos)
        return None, None, partial_evt

    def _resolve_meme_paper_exit_price(
        self,
        pos: Dict[str, Any],
        fallback_px: float,
        qty_override: Optional[float] = None,
        reason: str = "",
        *,
        source_id: Optional[str] = None,
        mint: Optional[str] = None,
        decimals: Optional[int] = None,
    ) -> tuple[Optional[float], str]:
        """Jupiter decides every PAPER meme sale price. Never throw away a Jupiter quote because DexScreener disagrees.
        No Jupiter quote: allow DexScreener only if <= last good price (and >25% drops confirmed 3x in a row).
        Otherwise refuse the sale (return None, 'no reliable price') so the trade stays open."""
        if (
            pos.get("lane") != "meme"
            or str(self.settings.get("mode", "PAPER")).upper() != "PAPER"
        ):
            return float(fallback_px), "dexscreener_fallback"
        if reason == "POOL_GONE":
            return 0.0, "dexscreener_fallback"
        self._ensure_meme_price_state()
        sid = source_id or str(pos.get("source_position_id") or pos.get("id") or "")
        qty_ui = float(qty_override if qty_override is not None else pos.get("qty") or 0.0)
        jup_px = self._fetch_jupiter_sell_price(pos, mint=mint, decimals=decimals, qty_ui=qty_ui)
        if jup_px is not None and jup_px > 0.0:
            self._meme_drop_streak[sid] = 0
            self._set_meme_price_status(sid, "")
            self._set_meme_last_good(sid, jup_px)
            return float(jup_px), "jupiter_live"

        # No Jupiter quote: DexScreener allowed ONLY if not above last good price.
        # For STOP/TRAILING_STOP triggered by a downward tick, stop_price sits between the new tick (last_good)
        # and the prior confirmed good price (prev_good), so ceiling is max(last_good, prev_good).
        last_good = self._get_meme_last_good(sid, float(pos.get("entry_price") or 0.0))
        prev_good = float(self._meme_prev_good_px.get(sid) or 0.0)
        if reason in ("STOP", "TRAILING_STOP") and prev_good > last_good > 0.0:
            ceiling = prev_good
        else:
            ceiling = last_good
        if fallback_px <= 0.0 or (ceiling > 0.0 and float(fallback_px) > ceiling * (1.0 + 1e-12)):
            self._set_meme_price_status(sid, NO_RELIABLE_PRICE_MSG)
            return None, NO_RELIABLE_PRICE_MSG
        is_rug_tripwire = (
            reason == "LIQUIDITY_PULLED"
            or reason.startswith("DEV_SOLD")
            or reason.startswith("HOLDERS_EXIT")
        )
        if (
            not is_rug_tripwire
            and last_good > 0.0
            and ((last_good - float(fallback_px)) / last_good) > MEME_DEX_JUMP_PCT + 1e-12
        ):
            if self._meme_drop_streak.get(sid, 0) < MEME_DEX_DROP_CONFIRMATIONS:
                streak = self._meme_drop_streak.get(sid, 0) + 1
                self._meme_drop_streak[sid] = streak
                if streak < MEME_DEX_DROP_CONFIRMATIONS:
                    self._set_meme_price_status(sid, NO_RELIABLE_PRICE_MSG)
                    return None, NO_RELIABLE_PRICE_MSG
        self._set_meme_price_status(sid, "")
        return float(fallback_px), "dexscreener_fallback"

    def _scale_leg_done(self, pos_id: str, suffix: str) -> bool:
        with self.db.connect() as conn:
            return conn.execute("SELECT 1 FROM positions WHERE id=?", (f"{pos_id}-{suffix}",)).fetchone() is not None

    def _perp_scale_out(self, pos: Dict[str, Any], cfg: Dict[str, Any], peak_r: float, entry: float, R: float, sgn: float) -> List[Dict[str, Any]]:
        """Perp scale-out: sell scale_out_1_fraction of the ORIGINAL size at +scale_out_1_r, then
        scale_out_2_fraction of the ORIGINAL size at +scale_out_2_r; the rest rides the existing trail.
        Stage is persisted in partial_taken (1 = first leg done, 2 = both done) and each leg has its own
        closed row id, so repeated polls and restarts never sell a leg twice. Does not move the stop or
        switch trailing on: breakeven and trail keep their own R thresholds."""
        legs = [
            (1, cfg["scale_out_1_r"], cfg["scale_out_1_fraction"], "P075"),
            (2, cfg["scale_out_2_r"], cfg["scale_out_2_fraction"], "P150"),
        ]
        stage = int(pos.get("partial_taken") or 0)
        if stage == 1 and not self._scale_leg_done(pos["id"], "P075") and self._scale_leg_done(pos["id"], "P2R"):
            return []  # legacy single partial already sold part of this position
        evts: List[Dict[str, Any]] = []
        for n, lvl_r, frac_orig, suffix in legs:
            if stage >= n or lvl_r <= 0 or frac_orig <= 0 or peak_r < lvl_r:
                continue
            if self._scale_leg_done(pos["id"], suffix):
                stage = n
                pos["partial_taken"] = n
                self._persist_trail(pos)
                continue
            with self.db.connect() as conn:
                sold = conn.execute(
                    "SELECT COALESCE(SUM(qty), 0) FROM positions WHERE status='CLOSED' AND id IN (?, ?, ?)",
                    (f"{pos['id']}-P075", f"{pos['id']}-P150", f"{pos['id']}-P2R"),
                ).fetchone()[0]
            cur = float(pos["qty"])
            orig = cur + float(sold or 0.0)
            sell = min(frac_orig * orig, cur)
            if cur <= 0 or sell <= 0:
                continue
            evt = self._take_partial(
                pos, entry + sgn * lvl_r * R, sell / cur,
                leg_suffix=suffix, reason=f"PARTIAL_{lvl_r:g}R".replace(".", ""),
                protect_stop=False, stage=n,
            )
            stage = n
            if evt:
                evt["fraction"] = frac_orig
                evt["scale_r"] = lvl_r
                evts.append(evt)
        return evts

    def _take_partial(self, pos: Dict[str, Any], px: float, frac: float, *, leg_suffix: str = "P2R",
                      reason: str = "PARTIAL_2R", protect_stop: bool = True,
                      stage: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """Book frac of the position as its own CLOSED row (PARTIAL_2R) and shrink the open row (no double counting)."""
        if frac <= 0.0 or float(pos.get("qty") or 0.0) <= 0.0:
            return None
        short = str(pos.get("side") or "LONG").upper() == "SHORT"
        qty = float(pos["qty"]); pq = qty * frac
        quote_source = "mark"
        if pos.get("lane") == "meme":
            resolved_px, quote_source = self._resolve_meme_paper_exit_price(pos, px, qty_override=pq, reason=reason)
            if resolved_px is None:
                return None
            px = resolved_px
        entry = float(pos["entry_price"])
        perp_fee_rate = float(self.settings.get("hl_taker_fee_bp", 4.5)) / 10000.0
        fee_rate = 0.0025 if pos["lane"] == "meme" else perp_fee_rate
        entry_fee_part = float(pos["fees_usd"]) * frac
        slip_part = float(pos.get("slippage_usd") or 0.0) * frac
        fund_part = float(pos.get("funding_usd") or 0.0) * frac
        gross = round(((entry - px) if short else (px - entry)) * pq, 4)
        total_fees = round(entry_fee_part + px * pq * fee_rate, 4)
        net = round(gross - total_fees - fund_part - slip_part, 4)
        pid = f"{pos['id']}-{leg_suffix}"
        closed_ts = time.time()
        with self.db.connect() as conn:
            conn.execute(
                """INSERT INTO positions (id, ticket_id, opened_at, closed_at, lane, venue, symbol, group_name, side,
                   entry_price, stop_price, target_price, r_unit, qty, notional_usd, risk_usd, risk_pct, bars_held, max_bars,
                   stop_cloid, rule_hash, status, exit_reason, exit_price, gross_pnl_usd, fees_usd, funding_usd, slippage_usd, net_pnl_usd,
                   initial_stop_price, peak_price, trailing_active, partial_taken)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,'CLOSED',?,?,?,?,?,?,?,?,?,0,1)""",
                (pid, pos["ticket_id"], pos["opened_at"], closed_ts, pos["lane"], pos["venue"], pos["symbol"], pos["group_name"], pos["side"],
                 entry, float(pos["stop_price"]), float(pos["target_price"]), float(pos["r_unit"]), pq, float(pos["notional_usd"]) * frac,
                 float(pos["risk_usd"]) * frac, 0.0, int(pos["bars_held"]), int(pos["max_bars"]), None, pos["rule_hash"],
                 reason, px, gross, total_fees, fund_part, slip_part, net, pos.get("initial_stop_price"), px))
        rem = 1.0 - frac
        pos["qty"] = qty * rem
        pos["notional_usd"] = float(pos["notional_usd"]) * rem
        pos["risk_usd"] = float(pos["risk_usd"]) * rem
        pos["fees_usd"] = float(pos["fees_usd"]) - entry_fee_part
        pos["slippage_usd"] = float(pos.get("slippage_usd") or 0.0) - slip_part
        pos["funding_usd"] = float(pos.get("funding_usd") or 0.0) - fund_part
        pos["partial_taken"] = int(stage) if stage is not None else 1
        if protect_stop:
            pos["trailing_active"] = 1
            pos["stop_price"] = min(float(pos["stop_price"]), entry) if short else max(float(pos["stop_price"]), entry)
        self._persist_trail(pos)
        if pos.get("lane") == "meme":
            with self.db.connect() as conn:
                ab_shadow.mirror_a_leg(conn, pos["id"], gross, total_fees, slip_part, net, False, px, reason)
        self.governor.record_daily_pnl(net)
        self.db.log_event("monitor", "PARTIAL_TAKEN", f"{pos['symbol']} {reason} {frac:.0%} @ {px:.6g} net=${net:+.2f} quote_source={quote_source}", symbol=pos["symbol"])
        try:
            tax.record_trade_tax(
                self.db,
                self.settings,
                position_id=pid,
                event_kind="PARTIAL",
                lane=str(pos["lane"]),
                venue=str(pos["venue"]),
                symbol=str(pos["symbol"]),
                side=str(pos.get("side") or "LONG"),
                opened_at=float(pos["opened_at"]),
                closed_at=closed_ts,
                qty=pq,
                entry_price=entry,
                exit_price=px,
                gross_pnl_usd=gross,
                fees_usd=total_fees,
                funding_usd=fund_part,
                slippage_usd=slip_part,
                net_pnl_usd=net,
                note=f"{reason}:{quote_source}",
            )
        except Exception:
            pass
        return {"side": str(pos.get("side") or "LONG").upper(), "position_id": pid, "symbol": pos["symbol"], "exit_reason": reason, "exit_price": px, "net_pnl_usd": net,
                "partial": True, "remaining_qty": pos["qty"], "new_stop": pos["stop_price"],
                "fraction": frac, "lane": pos["lane"], "quote_source": quote_source}

    @_locked
    def attach_wallet_snapshot(self, pos_id: str, snap: Dict[str, Any]) -> None:
        raw = json.dumps(snap)
        with self.db.connect() as conn:
            conn.execute("UPDATE positions SET wallet_snap_json=? WHERE id=?", (raw, pos_id))
            if snap.get("mint"):
                conn.execute("UPDATE ab_shadow_trades SET mint=? WHERE source_position_id=?", (snap["mint"], pos_id))
        if pos_id in self.active_positions:
            self.active_positions[pos_id]["wallet_snap_json"] = raw

    @_locked
    def check_meme_tripwires(
        self,
        pos_id: str,
        current_price: float,
        current_liq_usd: float,
        current_dev_bal: Optional[float] = None,
        current_holders_bal: Optional[Dict[str, float]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Wallets-first, pool-second, price-last rug-front-running tripwires for open Solana meme positions."""
        pos = self.active_positions.get(pos_id)
        if not pos or pos.get("lane") != "meme":
            return None
        snap = json.loads(pos["wallet_snap_json"]) if pos.get("wallet_snap_json") else {}
        reason = self._tripwire_reason(snap, current_price, current_liq_usd, current_dev_bal, current_holders_bal)
        if reason == "POOL_GONE":
            # Empty/zero DexScreener answer: never close at 0 on a single answer.
            jup_px, book_zero = self._meme_empty_answer(pos_id, pos)
            if jup_px is not None:
                # Jupiter has a quote: keep trading; Jupiter price drives stop/trail as usual.
                return self.check_meme_price(pos_id, jup_px, dex_tick=False)
            if not book_zero:
                return None
        elif current_price > 0:
            self._ensure_meme_price_state()
            self._meme_empty_streak[pos_id] = 0
        if not reason:
            self._liq_drop_strikes.pop(pos_id, None)
            return None
        if reason == "LIQUIDITY_PULLED":
            min_liq = float((self.settings.get("scout") or {}).get("meme_liq_min", 20000.0))
            # If pool still reports healthy liquidity (>= meme_liq_min), require 2 consecutive polls
            # so a single transient DexScreener glitch cannot falsely liquidate a healthy position.
            if current_liq_usd >= min_liq:
                strikes = self._liq_drop_strikes.get(pos_id, 0) + 1
                self._liq_drop_strikes[pos_id] = strikes
                if strikes < 2:
                    self.db.log_event(
                        "monitor", "LIQ_DROP_WARN",
                        f"{pos['symbol']} liq=${current_liq_usd:,.0f} vs liq0=${float(snap.get('liq0') or 0):,.0f} (strike {strikes}/2)",
                        level="WARN", symbol=pos["symbol"],
                    )
                    return None
        self._liq_drop_strikes.pop(pos_id, None)
        evt = self._close_position(pos, 0.0 if reason == "POOL_GONE" else current_price, reason, int(pos["bars_held"]))
        if evt.get("no_reliable_price"):
            return None
        self.active_positions.pop(pos_id, None)
        return evt

    def _tripwire_reason(self, snap: Dict[str, Any], current_price: float, current_liq_usd: float,
                         current_dev_bal: Optional[float] = None, current_holders_bal: Optional[Dict[str, float]] = None) -> Optional[str]:
        tw = self.settings.get("meme_tripwires") or {}
        dev_arm_pct = float(tw.get("dev_arm_pct", 0.5))
        dev_sell_pct = float(tw.get("dev_sell_pct", 15.0))
        holders_peel_pct = float(tw.get("holders_peel_pct", 20.0))
        holders_gone_min = int(tw.get("holders_gone", 2))
        liq_drop_pct = float(tw.get("liq_drop_pct", 30.0))
        if current_price <= 0:
            return "POOL_GONE"
        snap = snap or {}
        if float(snap.get("dev0_pct") or 0.0) >= dev_arm_pct and current_dev_bal is not None:
            dev0 = float(snap.get("dev0") or 0.0)
            if dev0 > 0:
                drop = (1.0 - float(current_dev_bal) / dev0) * 100.0
                if drop >= dev_sell_pct:
                    return f"DEV_SOLD(-{drop:.0f}%)"
        holders0 = snap.get("holders0") or {}
        if holders0 and current_holders_bal is not None:
            before = sum(float(v) for v in holders0.values())
            after = sum(float(current_holders_bal.get(a, 0.0)) for a in holders0)
            gone = sum(1 for a, v0 in holders0.items() if float(v0) > 0 and float(current_holders_bal.get(a, 0.0)) <= 0)
            peel = (1.0 - after / before) * 100.0 if before > 0 else 0.0
            if peel >= holders_peel_pct or gone >= holders_gone_min:
                return f"HOLDERS_EXIT(-{peel:.0f}%,{gone}gone)"
        liq0 = float(snap.get("liq0") or 0.0)
        if liq0 > 0 and current_liq_usd < liq0 * (1.0 - liq_drop_pct / 100.0):
            return "LIQUIDITY_PULLED"
        return None

    def mark_unpriced_exit(self, pos_id: str, reason: str) -> None:
        """Page 8: If an exit fails/partially fails, mark remaining exposure UNPRICED and alert."""
        with self.db.connect() as conn:
            conn.execute("UPDATE positions SET status='UNPRICED', exit_reason=? WHERE id=?", (f"UNPRICED:{reason}", pos_id))
        if pos_id in self.active_positions:
            self.active_positions[pos_id]["status"] = "UNPRICED"
        self.db.log_event("monitor", "UNPRICED_EXPOSURE", f"Position {pos_id} marked UNPRICED: {reason}", level="CRITICAL")

    @_locked
    def flatten_all(self, mark_prices: Optional[Dict[str, float]] = None) -> List[Dict[str, Any]]:
        """Close all open paper positions at the live market price and cancel resting tickets.
        A position without a live price stays open: booking it at entry would invent a result."""
        from controls import fetch_manual_exit_price
        mark_prices = mark_prices or {}
        closed: List[Dict[str, Any]] = []
        with self.db.connect() as conn:
            conn.execute("UPDATE tickets SET status='CANCELED', decision_reason='FLATTEN' WHERE status IN ('APPROVED','PENDING')")
        for pos_id, pos in list(self.active_positions.items()):
            px = float(mark_prices.get(pos["symbol"]) or fetch_manual_exit_price(pos)[0] or 0.0)
            if px <= 0.0:
                self.db.log_event("monitor", "FLATTEN_NO_PRICE", f"{pos['symbol']} kept open: no live price", level="CRITICAL", symbol=pos["symbol"])
                continue
            evt = self._close_position(pos, px, "FLATTEN", int(pos["bars_held"]), px_is_fill=True)
            if evt.get("no_reliable_price"):
                self.db.log_event("monitor", "FLATTEN_NO_PRICE", f"{pos['symbol']} kept open: no reliable price", level="CRITICAL", symbol=pos["symbol"])
                continue
            self.active_positions.pop(pos_id, None)
            if not evt.get("already_closed"):
                closed.append(evt)
        self.db.log_event("monitor", "FLATTEN_ALL", f"Flattened {len(closed)} open positions", level="WARN")
        return closed

    def _db_still_open(self, pos_id: str) -> bool:
        with self.db.connect() as conn:
            row = conn.execute("SELECT status FROM positions WHERE id=?", (pos_id,)).fetchone()
        return bool(row) and row["status"] in ("OPEN", "UNPRICED")

    def _close_position(self, pos: Dict[str, Any], exit_px: float, reason: str, bars_held: int, px_is_fill: bool = False, px_is_override: bool = False) -> Dict[str, Any]:
        # Guard: the HUD (server.py) may have manually closed this row in SQLite while we held it in memory.
        if not self._db_still_open(pos["id"]):
            self.active_positions.pop(pos["id"], None)
            return {"position_id": pos["id"], "symbol": pos["symbol"], "already_closed": True}
        qty = float(pos["qty"])
        entry_px = float(pos["entry_price"])
        short = str(pos.get("side") or "LONG").upper() == "SHORT"
        quote_source = "mark"
        if pos.get("lane") == "meme" and not px_is_override:
            resolved_exit_px, quote_source = self._resolve_meme_paper_exit_price(pos, exit_px, qty_override=qty, reason=reason)
            if resolved_exit_px is None:
                self.db.log_event(
                    "monitor", "NO_RELIABLE_PRICE",
                    f"{pos['symbol']} {reason} kept open: {NO_RELIABLE_PRICE_MSG}",
                    level="WARN", symbol=pos["symbol"],
                )
                return {
                    "position_id": pos["id"],
                    "symbol": pos["symbol"],
                    "kept_open": True,
                    "no_reliable_price": True,
                    "quote_source": quote_source,
                }
            exit_px = resolved_exit_px
        raw_exit_px = float(exit_px)
        stop_slip_usd = 0.0
        if (
            not px_is_fill  # a real order book price already contains the slippage
            and pos.get("lane") == "perp"
            and str(self.settings.get("mode", "PAPER")).upper() == "PAPER"
            and reason in ("STOP", "TRAILING_STOP", "BREAKEVEN_STOP")
            and raw_exit_px > 0.0
        ):
            slip_bp = float((self.settings.get("perp_exit") or {}).get("perp_stop_slippage_bp", 4.0))
            if slip_bp > 0.0:
                slip_frac = slip_bp / 10000.0
                exit_px = round(raw_exit_px * (1.0 + slip_frac) if short else raw_exit_px * (1.0 - slip_frac), 8)
                stop_slip_usd = round(abs(exit_px - raw_exit_px) * qty, 4)
        gross = round(((entry_px - raw_exit_px) if short else (raw_exit_px - entry_px)) * qty, 4)
        perp_fee_rate = float(self.settings.get("hl_taker_fee_bp", 4.5)) / 10000.0
        fee_rate = 0.0025 if pos["lane"] == "meme" else perp_fee_rate
        exit_fee = round(exit_px * qty * fee_rate, 4)
        total_fees = round(float(pos["fees_usd"]) + exit_fee, 4)
        funding_usd = float(pos.get("funding_usd", 0.0))
        slippage_usd = round(float(pos.get("slippage_usd", 0.0)) + stop_slip_usd, 4)
        net = round(gross - total_fees - funding_usd - slippage_usd, 4)
        closed_ts = time.time()
        with self.db.connect() as conn:
            cur = conn.execute(
                """
                UPDATE positions
                SET status='CLOSED', stop_price=?, closed_at=?, bars_held=?, exit_reason=?, exit_price=?,
                    gross_pnl_usd=?, fees_usd=?, funding_usd=?, slippage_usd=?, net_pnl_usd=?
                WHERE id=? AND status IN ('OPEN', 'UNPRICED')
                """,
                (float(pos["stop_price"]), closed_ts, bars_held, reason, exit_px, gross, total_fees, funding_usd, slippage_usd, net, pos["id"]),
            )
            if cur.rowcount == 0:
                self.active_positions.pop(pos["id"], None)
                return {"position_id": pos["id"], "symbol": pos["symbol"], "already_closed": True}
            if pos.get("stop_cloid"):
                conn.execute(
                    "UPDATE orders SET status=?, updated_at=? WHERE cloid=?",
                    ("FILLED" if reason in ("STOP", "TRAILING_STOP", "BREAKEVEN_STOP", "TAKE_PROFIT") else "CANCELED", time.time(), pos["stop_cloid"]),
                )
            if pos.get("lane") == "meme":
                ab_shadow.mirror_a_leg(conn, pos["id"], gross, total_fees, slippage_usd, net, True, exit_px, reason, bars_held)
                if reason not in ("STOP", "TRAILING_STOP", "TIME_12"):
                    # rug tripwire / pool gone / flatten hits the shared token for both variants
                    ab_shadow.close_c_for_source(conn, pos["id"], exit_px, reason)
        if pos.get("lane") == "meme" and pos.get("wallet_snap_json"):
            try:
                _snap = json.loads(pos["wallet_snap_json"])
                _buyers = _snap.get("confluence_buyers") or []
                if _buyers:
                    _total_net = round(net + float(pos.get("partial_net_pnl_usd") or 0.0), 4)
                    smart_wallets.record_trade_outcome(
                        self.db, self.settings, _buyers, pos["symbol"],
                        str(_snap.get("mint") or pos["symbol"]), _total_net,
                    )
            except Exception:
                pass
        self.governor.record_daily_pnl(net)
        self.db.log_event("monitor", "POSITION_CLOSED", f"{pos['symbol']} closed via {reason} @ {exit_px:.6g} net=${net:+.2f} quote_source={quote_source}", symbol=pos["symbol"])
        try:
            tax.record_trade_tax(
                self.db,
                self.settings,
                position_id=str(pos["id"]),
                event_kind="CLOSE",
                lane=str(pos["lane"]),
                venue=str(pos["venue"]),
                symbol=str(pos["symbol"]),
                side=str(pos.get("side") or "LONG"),
                opened_at=float(pos["opened_at"]),
                closed_at=closed_ts,
                qty=qty,
                entry_price=entry_px,
                exit_price=exit_px,
                gross_pnl_usd=gross,
                fees_usd=total_fees,
                funding_usd=funding_usd,
                slippage_usd=slippage_usd,
                net_pnl_usd=net,
                note=f"{reason}:{quote_source}",
            )
        except Exception:
            pass
        return {"position_id": pos["id"], "symbol": pos["symbol"], "exit_reason": reason, "exit_price": exit_px, "net_pnl_usd": net, "side": str(pos.get("side") or "LONG").upper(), "quote_source": quote_source}

    def watchdog_check(self, max_age_s: float = 30.0) -> Dict[str, Any]:
        now = time.time()
        stale: List[str] = []
        healthy: List[str] = []
        with self.db.connect() as conn:
            rows = conn.execute("SELECT agent, ts, status FROM heartbeats").fetchall()
        for r in rows:
            ag = r["agent"]
            if (now - float(r["ts"])) > max_age_s:
                stale.append(ag)
                self.missed_beats[ag] = self.missed_beats.get(ag, 0) + 1
            else:
                healthy.append(ag)
                self.missed_beats[ag] = 0
        tripped = [ag for ag, cnt in self.missed_beats.items() if cnt >= 3]
        if tripped:
            self.governor.set_heartbeat_breaker(True, ",".join(tripped))
        return {"healthy": healthy, "stale": stale, "tripped_3x": tripped, "max_age_s": max_age_s}

    def reconcile_live_venues(
        self,
        hl_address: Optional[str] = None,
        sol_address: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read-only reconciliation against real Hyperliquid clearinghouseState and Solana hot wallet balances."""
        hl_addr = hl_address or str(self.settings.get("hl_address") or "").strip()
        sol_addr = sol_address or str(self.settings.get("solana_hot_wallet_address") or "").strip()

        hl_state = hl_clearinghouse_state(hl_addr) if hl_addr else {"account_value_usd": 0.0, "withdrawable_usd": 0.0, "positions": []}
        sol_bal = solana_sol_balance(sol_addr) if sol_addr else 0.0
        sol_usdc = solana_usdc_balance(sol_addr) if sol_addr else 0.0

        live_hl_syms = {p["symbol"]: p["size"] for p in hl_state.get("positions", [])}
        db_hl_syms = {p["symbol"]: float(p["qty"]) for p in self.active_positions.values() if p.get("venue") == "hyperliquid"}
        position_drifts: List[str] = []
        for sym in sorted(set(live_hl_syms) | set(db_hl_syms)):
            l_sz = live_hl_syms.get(sym, 0.0)
            d_sz = db_hl_syms.get(sym, 0.0)
            if abs(l_sz - d_sz) > 1e-4:
                position_drifts.append(f"{sym}:db={d_sz:.6f},live={l_sz:.6f}")

        total_venue_usdc = round(float(hl_state.get("account_value_usd", 0.0)) + float(sol_usdc), 4)
        return {
            "hl_account_value_usd": float(hl_state.get("account_value_usd", 0.0)),
            "hl_withdrawable_usd": float(hl_state.get("withdrawable_usd", 0.0)),
            "hl_live_positions": hl_state.get("positions", []),
            "sol_balance": round(sol_bal, 9),
            "sol_usdc_balance": round(sol_usdc, 6),
            "sol_gas_reserve_ok": sol_bal >= 0.02,
            "total_venue_equity_usd": total_venue_usdc,
            "position_drifts": position_drifts,
        }

    def midnight_reconcile(self, venue_equity_usd: Optional[float] = None) -> Dict[str, Any]:
        ledger_eq = self.governor.get_equity()
        live_detail: Optional[Dict[str, Any]] = None
        if venue_equity_usd is None and self.settings.get("mode") == "LIVE":
            live_detail = self.reconcile_live_venues()
            venue_eq = float(live_detail["total_venue_equity_usd"])
            if live_detail["position_drifts"]:
                self.db.log_event("monitor", "POSITION_DRIFT", f"Live position drift: {live_detail['position_drifts']}", level="CRITICAL")
        else:
            venue_eq = ledger_eq if venue_equity_usd is None else float(venue_equity_usd)
        ok = self.governor.check_balance_reconcile(ledger_eq, venue_eq)
        res: Dict[str, Any] = {
            "ok": ok,
            "ledger_equity_usd": round(ledger_eq, 2),
            "venue_equity_usd": round(venue_eq, 2),
            "diff_usd": round(abs(ledger_eq - venue_eq), 4),
        }
        if live_detail is not None:
            res["live_venues"] = live_detail
        return res
