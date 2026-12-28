"""Agent 1 — Scout: 5m closed-bar breakout detector, BASIS ticket detection, LATE alert labeling, near-miss log."""
from __future__ import annotations

import json
import re
import statistics
import time
from typing import Any, Dict, List, Optional

from db import DeskDB, load_settings, opt_filter


def compute_ema_series(vals: List[float], period: int = 20) -> List[float]:
    if period < 1 or len(vals) < period:
        return []
    k = 2.0 / (period + 1.0)
    e = sum(vals[:period]) / period
    out = [e]
    for v in vals[period:]:
        e = v * k + e * (1.0 - k)
        out.append(e)
    return out


def compute_adx(bars: List[Dict[str, Any]], period: int = 14) -> Optional[float]:
    """Pure-Python Wilder's ADX(period). Returns None if < 2*period + 1 bars or zero TR."""
    if period < 1 or len(bars) < (2 * period + 1):
        return None
    trs: List[float] = []
    plus_dms: List[float] = []
    minus_dms: List[float] = []
    for prev, cur in zip(bars[:-1], bars[1:]):
        hi, lo, pc = float(cur["h"]), float(cur["l"]), float(prev["c"])
        phi, plo = float(prev["h"]), float(prev["l"])
        tr = max(hi - lo, abs(hi - pc), abs(lo - pc))
        up_move = hi - phi
        down_move = plo - lo
        plus_dm = up_move if (up_move > down_move and up_move > 0.0) else 0.0
        minus_dm = down_move if (down_move > up_move and down_move > 0.0) else 0.0
        trs.append(tr)
        plus_dms.append(plus_dm)
        minus_dms.append(minus_dm)

    sm_tr = sum(trs[:period])
    sm_plus = sum(plus_dms[:period])
    sm_minus = sum(minus_dms[:period])

    def _dx(tr_v: float, p_v: float, m_v: float) -> Optional[float]:
        if tr_v <= 0.0:
            return None
        p_di = 100.0 * (p_v / tr_v)
        m_di = 100.0 * (m_v / tr_v)
        denom = p_di + m_di
        return (100.0 * abs(p_di - m_di) / denom) if denom > 0.0 else 0.0

    dx0 = _dx(sm_tr, sm_plus, sm_minus)
    if dx0 is None:
        return None
    dxs: List[float] = [dx0]

    for i in range(period, len(trs)):
        sm_tr = sm_tr - (sm_tr / period) + trs[i]
        sm_plus = sm_plus - (sm_plus / period) + plus_dms[i]
        sm_minus = sm_minus - (sm_minus / period) + minus_dms[i]
        dx_i = _dx(sm_tr, sm_plus, sm_minus)
        if dx_i is None:
            return None
        dxs.append(dx_i)

    if len(dxs) < period:
        return None
    adx = sum(dxs[:period]) / period
    for dx_i in dxs[period:]:
        adx = ((adx * (period - 1)) + dx_i) / period
    return adx


class ScoutAgent:
    def __init__(self, db: DeskDB, settings: Optional[Dict[str, Any]] = None):
        self.db = db
        self.settings = settings or load_settings()
        self.cfg = self.settings["scout"]

    @staticmethod
    def _breakout_margin_bp(side: str, close_px: float, h20: float, l20: float) -> float:
        if side == "SHORT":
            return ((l20 - close_px) / l20 * 10000.0) if l20 > 0 else 0.0
        return ((close_px - h20) / h20 * 10000.0) if h20 > 0 else 0.0

    @staticmethod
    def _candle_close_strength(side: str, bar: Dict[str, Any]) -> float:
        hi = float(bar.get("h") or 0.0)
        lo = float(bar.get("l") or 0.0)
        cl = float(bar.get("c") or 0.0)
        rng = hi - lo
        if rng <= 0:
            return 1.0
        return ((hi - cl) / rng) if side == "SHORT" else ((cl - lo) / rng)

    @staticmethod
    def _candle_body_ratio(bar: Dict[str, Any]) -> float:
        hi = float(bar.get("h") or 0.0)
        lo = float(bar.get("l") or 0.0)
        op = float(bar.get("o") or 0.0)
        cl = float(bar.get("c") or 0.0)
        rng = hi - lo
        if rng <= 0:
            return 1.0
        return abs(cl - op) / rng

    @staticmethod
    def _rejection_wick_ratio(side: str, bar: Dict[str, Any]) -> float:
        hi = float(bar.get("h") or 0.0)
        lo = float(bar.get("l") or 0.0)
        cl = float(bar.get("c") or 0.0)
        rng = hi - lo
        if rng <= 0.0:
            return 0.0
        if side == "SHORT":
            return max(0.0, (cl - lo) / rng)
        return max(0.0, (hi - cl) / rng)

    def evaluate_bars(
        self,
        symbol: str,
        bars: List[Dict[str, Any]],
        lane: str = "perp",
        spread_bp: float = 0.0,
        vol_24h_usd: float = 0.0,
        depth_ratio: float = 1.0,
        quote_age_s: float = 0.0,
        meme_liq_usd: float = 0.0,
        meme_pool_age_min: float = 0.0,
        perp_premium_bp: float = 0.0,
        mint: Optional[str] = None,
        funding_rate_hourly: Optional[float] = None,
        htf: Optional[Dict[str, Any]] = None,
        btc_htf_trend: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Evaluate most recent CLOSED bar vs prior N closed bars (G1 hybrid: LONG breakout + SHORT EMA20 pullback)."""
        n = int(self.cfg["preceding_bars"])
        now_ms = int(time.time() * 1000)
        closed = [b for b in bars if b.get("T", 0) <= now_ms]
        if len(closed) < n + 1:
            closed = bars
        if len(closed) < n + 1:
            return {
                "symbol": symbol,
                "lane": lane,
                "passed": False,
                "ticket_kind": "BREAKOUT",
                "alert_tag": None,
                "first_fail": f"insufficient_bars:{len(closed)}<{n+1}",
                "rank_score": 0.0,
            }

        signal_bar = closed[-1]
        prior = closed[-(n + 1) : -1]
        breakout_high = max(b["h"] for b in prior)
        breakdown_low = min(b["l"] for b in prior)
        median_vol = statistics.median(b["v"] for b in prior)
        rel_vol = (signal_bar["v"] / median_vol) if median_vol > 0 else 0.0
        close_px = float(signal_bar["c"])

        bar_age_s = max(0.0, (now_ms - int(signal_bar.get("T", now_ms))) / 1000.0)
        prev_bar = prior[-1]
        two_way = lane == "perp"
        allow_shorts = bool(self.cfg.get("perp_allow_shorts", True))
        use_short_pullback = two_way and opt_filter(self.settings, "use_short_pullback_ema")

        ema20_seq = compute_ema_series([float(b["c"]) for b in closed], 20) if two_way else []
        ema20_now = ema20_seq[-1] if ema20_seq else None
        ema20_prev = ema20_seq[-2] if len(ema20_seq) >= 2 else ema20_now

        is_long_breakout = close_px > breakout_high
        is_short_pullback = False
        if use_short_pullback and ema20_now is not None:
            touched_ema = (float(signal_bar["h"]) >= ema20_now) or (
                ema20_prev is not None and float(prev_bar["h"]) >= ema20_prev and close_px < ema20_now
            )
            bearish_reject = (
                close_px < float(signal_bar["o"])
                and close_px < ema20_now
                and close_px < float(prev_bar["l"])
            )
            is_short_pullback = touched_ema and bearish_reject
        is_short_breakdown = (not use_short_pullback) and two_way and (close_px < breakdown_low)

        entry_setup: Optional[str] = None
        if is_long_breakout:
            side = "LONG"
            entry_setup = "LONG_BREAKOUT"
            has_entry_trigger = True
        elif is_short_pullback:
            side = "SHORT"
            entry_setup = "SHORT_EMA20_PULLBACK"
            has_entry_trigger = True
        elif is_short_breakdown:
            side = "SHORT"
            entry_setup = "SHORT_BREAKDOWN"
            has_entry_trigger = True
        else:
            side = "LONG"
            has_entry_trigger = False

        if entry_setup == "SHORT_EMA20_PULLBACK":
            alert_tag = "LATE" if bar_age_s > 60.0 else None
        elif side == "SHORT":
            alert_tag = "LATE" if (bar_age_s > 60.0 or prev_bar["c"] < breakdown_low) else None
        else:
            alert_tag = "LATE" if (bar_age_s > 60.0 or prev_bar["c"] > breakout_high) else None

        atr14 = self.atr(closed, 14)
        stop_dist_pct = self.atr_stop_pct(atr14, close_px)
        adx_period = int(self.cfg.get("perp_adx_period", 14))
        adx = compute_adx(closed, adx_period) if lane == "perp" else None
        rejection_wick_ratio = self._rejection_wick_ratio(side, signal_bar)

        # BASIS ticket detection: perp premium >= 15 bp while volume is flat (< 1.2x)
        ticket_kind = "BREAKOUT"
        if lane == "perp" and perp_premium_bp >= 15.0 and rel_vol < 1.2:
            ticket_kind = "BASIS"

        first_fail: Optional[str] = None
        if quote_age_s > float(self.cfg["max_quote_age_s"]):
            first_fail = f"stale_quote:{quote_age_s:.1f}s>{self.cfg['max_quote_age_s']}s"
        elif lane in ("perp", "spot") and vol_24h_usd < float(self.cfg["spot_perp_vol_24h_min"]):
            first_fail = f"low_24h_vol:{vol_24h_usd:.0f}<{self.cfg['spot_perp_vol_24h_min']}"
        elif lane in ("perp", "spot") and spread_bp > float(self.cfg["max_spread_bp"]):
            first_fail = f"wide_spread:{spread_bp:.2f}bp>{self.cfg['max_spread_bp']}bp"
        elif lane == "perp" and opt_filter(self.settings, "use_perp_tight_slippage") and spread_bp > float(self.cfg.get("perp_tight_max_spread_bp", 6.0)):
            first_fail = f"tight_spread:{spread_bp:.2f}bp>{float(self.cfg.get('perp_tight_max_spread_bp', 6.0)):.1f}bp"
        elif lane == "meme" and meme_liq_usd < float(self.cfg["meme_liq_min"]):
            first_fail = f"low_meme_liq:{meme_liq_usd:.0f}<{self.cfg['meme_liq_min']}"
        elif lane == "meme" and opt_filter(self.settings, "use_meme_pool_age_filter") and meme_pool_age_min < float(self.cfg["meme_pool_age_min"]):
            first_fail = f"young_pool:{meme_pool_age_min:.1f}m<{self.cfg['meme_pool_age_min']}m"
        elif ticket_kind == "BASIS" and not (side == "SHORT" and has_entry_trigger):
            # A perp premium with flat volume is not a breakout: log it, never buy it.
            first_fail = f"basis_not_tradeable:premium={perp_premium_bp:.1f}bp"
        elif ticket_kind == "BREAKOUT" and not has_entry_trigger:
            gap_bp = ((breakout_high - close_px) / breakout_high * 10000.0) if breakout_high > 0 else 0.0
            if use_short_pullback:
                first_fail = f"no_breakout:close={close_px:.6g}<=H20={breakout_high:.6g}(-{gap_bp:.1f}bp),no_ema20_pullback"
            elif two_way:
                gap_lo = ((close_px - breakdown_low) / breakdown_low * 10000.0) if breakdown_low > 0 else 0.0
                first_fail = f"no_breakout:close={close_px:.6g} in [L20={breakdown_low:.6g}(+{gap_lo:.1f}bp),H20={breakout_high:.6g}(-{gap_bp:.1f}bp)]"
            else:
                first_fail = f"no_breakout:close={close_px:.6g}<=H20={breakout_high:.6g}(-{gap_bp:.1f}bp)"
        elif lane == "perp" and side == "SHORT" and not allow_shorts:
            first_fail = "shorts_disabled"
        elif ticket_kind == "BREAKOUT" and entry_setup != "SHORT_EMA20_PULLBACK" and rel_vol < float(self.cfg["rel_vol_min"]):
            first_fail = f"low_rel_vol:{rel_vol:.2f}x<{self.cfg['rel_vol_min']}x"
        elif ticket_kind == "BREAKOUT" and opt_filter(self.settings, "reject_late_breakouts") and alert_tag == "LATE":
            first_fail = f"late_breakout:age={bar_age_s:.0f}s"
        elif lane == "perp" and opt_filter(self.settings, "use_perp_fresh_signal_only") and bar_age_s > float(self.cfg.get("perp_max_signal_age_s", 180.0)):
            # 5m scan loop re-reads the same closed 15m bar at +5m and +10m: only the first read is the backtested entry
            first_fail = f"stale_signal_bar:age={bar_age_s:.0f}s>{float(self.cfg.get('perp_max_signal_age_s', 180.0)):.0f}s"
        elif lane == "perp" and ticket_kind == "BREAKOUT" and entry_setup != "SHORT_EMA20_PULLBACK" and opt_filter(self.settings, "use_perp_min_breakout_bp") and self._breakout_margin_bp(side, close_px, breakout_high, breakdown_low) < float(self.cfg.get("perp_min_breakout_bp", 10.0)):
            mbp = self._breakout_margin_bp(side, close_px, breakout_high, breakdown_low)
            first_fail = f"weak_breakout_margin:{mbp:.1f}bp<{float(self.cfg.get('perp_min_breakout_bp', 10.0)):.1f}bp"
        elif lane == "perp" and ticket_kind == "BREAKOUT" and opt_filter(self.settings, "use_perp_min_close_strength") and self._candle_close_strength(side, signal_bar) < float(self.cfg.get("perp_min_close_strength", 0.70)):
            cs = self._candle_close_strength(side, signal_bar)
            first_fail = f"weak_close_strength:{cs:.2f}<{float(self.cfg.get('perp_min_close_strength', 0.70)):.2f}"
        elif lane == "perp" and ticket_kind == "BREAKOUT" and opt_filter(self.settings, "use_perp_min_body_ratio") and self._candle_body_ratio(signal_bar) < float(self.cfg.get("perp_min_body_ratio", 0.45)):
            br = self._candle_body_ratio(signal_bar)
            first_fail = f"weak_candle_body:{br:.2f}<{float(self.cfg.get('perp_min_body_ratio', 0.45)):.2f}"
        elif lane == "perp" and opt_filter(self.settings, "perp_htf_trend_filter") and not htf:
            first_fail = "htf_trend_unavailable"
        elif lane == "perp" and opt_filter(self.settings, "perp_htf_trend_filter") and not self.htf_aligned(side, htf):
            first_fail = (f"htf_counter_trend:{side} trend={htf.get('trend')} c1h={htf.get('close', 0):.6g} ema20={htf.get('ema20', 0):.6g}")
        elif lane == "perp" and opt_filter(self.settings, "use_btc_htf_trend_gate") and (not btc_htf_trend or not self.htf_aligned(side, btc_htf_trend)):
            btc_t = (btc_htf_trend or {}).get("trend", "MISSING")
            first_fail = f"btc_htf_mismatch:{side} btc_1h={btc_t}"
        elif lane == "perp" and ticket_kind == "BREAKOUT" and opt_filter(self.settings, "use_perp_adx_chop_filter") and adx is not None and adx < float(self.cfg.get("perp_min_adx", 18.0)):
            first_fail = f"chop_low_adx:{adx:.1f}<{float(self.cfg.get('perp_min_adx', 18.0)):.1f}"
        elif lane == "perp" and ticket_kind == "BREAKOUT" and opt_filter(self.settings, "use_perp_anti_wick_filter") and rejection_wick_ratio > float(self.cfg.get("perp_max_breakout_wick_ratio", 0.45)):
            first_fail = f"rejection_wick:{rejection_wick_ratio:.2f}>{float(self.cfg.get('perp_max_breakout_wick_ratio', 0.45)):.2f}"
        elif lane == "perp" and opt_filter(self.settings, "use_perp_max_adverse_funding") and funding_rate_hourly is not None and self.funding_crowded(side, funding_rate_hourly):
            first_fail = f"crowded_funding:{side} {funding_rate_hourly*1e4:+.3f}bp/h>{float(self.cfg.get('perp_max_adverse_funding_bp', 1.5)):.2f}bp"

        passed = first_fail is None
        rank_score = round(max(1.0 if entry_setup == "SHORT_EMA20_PULLBACK" else 0.0, rel_vol) * depth_ratio, 4) if passed else 0.0

        result = {
            "symbol": symbol,
            "lane": lane,
            "mint": mint,
            "ticket_kind": ticket_kind,
            "entry_setup": entry_setup,
            "alert_tag": alert_tag,
            "bar_ts": int(signal_bar["t"]),
            "close_price": close_px,
            "signal_low": signal_bar["l"],
            "signal_high": signal_bar["h"],
            "breakout_high": breakout_high,
            "breakdown_low": breakdown_low,
            "ema20": round(ema20_now, 8) if ema20_now is not None else None,
            "side": side,
            "atr14": atr14,
            "stop_dist_pct": stop_dist_pct,
            "adx": round(adx, 2) if adx is not None else None,
            "rejection_wick_ratio": round(rejection_wick_ratio, 3),
            "funding_rate_hourly": funding_rate_hourly,
            "htf": htf,
            "btc_htf": btc_htf_trend,
            "rel_vol": round(rel_vol, 3),
            "spread_bp": round(spread_bp, 3),
            "depth_ratio": round(depth_ratio, 3),
            "perp_premium_bp": round(perp_premium_bp, 3),
            "rank_score": rank_score,
            "passed": passed,
            "first_fail": first_fail,
        }
        self._persist_signal(result)
        return result

    def evaluate_meme_pool(
        self,
        symbol: str,
        mint: str,
        pair: Dict[str, Any],
        quote_age_s: float = 0.0,
        chg_1m: Optional[float] = None,
        copy_signal: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Evaluate a Solana meme pool snapshot from DexScreener against all strict Scout meme thresholds.

        Supports both rolling 1-minute velocity breakouts ([1M_FAST]) and 5-minute breakouts ([5M]),
        enforces the max-chase cap (meme_max_5m_chase_pct), 1h volume floor, liquidity floor,
        relative volume, and buyer flow ratio.
        """
        raw_sym = symbol or ((pair.get("baseToken") or {}).get("symbol") or "UNKNOWN")
        symbol = re.sub(r"[^A-Za-z0-9_\-]", "", str(raw_sym))[:24].upper() or "UNKNOWN"
        liq_usd = float((pair.get("liquidity") or {}).get("usd") or 0.0)
        created_ms = pair.get("pairCreatedAt")
        age_min = ((time.time() * 1000.0 - float(created_ms)) / 60000.0) if created_ms else 0.0
        px = float(pair.get("priceUsd") or 0.0)
        chg_5m = float((pair.get("priceChange") or {}).get("m5") or 0.0)
        vol_5m = float((pair.get("volume") or {}).get("m5") or 0.0)
        vol_1h = float((pair.get("volume") or {}).get("h1") or 0.0)
        avg_5m_vol = (vol_1h / 12.0) if vol_1h > 0 else 0.0
        rel_vol = (vol_5m / avg_5m_vol) if avg_5m_vol > 0 else 0.0
        txns_m5 = (pair.get("txns") or {}).get("m5") or {}
        buys_5m = int(txns_m5.get("buys") or 0)
        sells_5m = int(txns_m5.get("sells") or 0)

        min_m5 = float(self.settings["scout"].get("meme_breakout_5m_min_pct", 1.5))
        min_m1 = float(self.settings["scout"].get("meme_1m_breakout_pct", 1.5))
        max_chase_5m = float(self.settings["scout"].get("meme_max_5m_chase_pct", 25.0))
        min_vol_1h = float(self.settings["scout"].get("meme_vol_1h_min", 10000.0))

        is_1m_fast = chg_1m is not None and float(chg_1m) >= min_m1
        is_5m_breakout = chg_5m >= min_m5
        trigger_tag: Optional[str] = "[1M_FAST]" if is_1m_fast else ("[5M]" if is_5m_breakout else None)

        cs_mode = str((copy_signal or {}).get("entry_mode") or "")
        cs_wallets = int((copy_signal or {}).get("wallet_count") or 0)
        cs_labels = list((copy_signal or {}).get("labels") or [])
        is_multi_copy = (cs_mode == "multi_wallet" and cs_wallets >= 2)
        is_single_copy = (cs_mode == "single_wallet_breakout" and cs_wallets >= 1)

        first_fail: Optional[str] = None
        if quote_age_s > float(self.cfg["max_quote_age_s"]):
            first_fail = f"stale_quote:{quote_age_s:.1f}s>{self.cfg['max_quote_age_s']}s"
        elif liq_usd < float(self.cfg["meme_liq_min"]):
            first_fail = f"low_meme_liq:{liq_usd:.0f}<{self.cfg['meme_liq_min']}"
        elif opt_filter(self.settings, "use_meme_vol_1h_filter") and vol_1h < min_vol_1h:
            first_fail = f"low_meme_vol_1h:{vol_1h:.0f}<{min_vol_1h:.0f}"
        elif opt_filter(self.settings, "use_meme_pool_age_filter") and age_min < float(self.cfg["meme_pool_age_min"]):
            first_fail = f"young_pool:{age_min:.1f}m<{self.cfg['meme_pool_age_min']}m"
        elif opt_filter(self.settings, "use_meme_max_chase_filter") and chg_5m > max_chase_5m:
            first_fail = f"max_5m_chase_exceeded:m5={chg_5m:.2f}%>{max_chase_5m:.1f}%"
        elif not is_multi_copy:
            if not (is_1m_fast or is_5m_breakout):
                if chg_1m is not None:
                    first_fail = f"no_breakout:m1={float(chg_1m):.2f}%<{min_m1:.1f}%,m5={chg_5m:.2f}%<{min_m5:.1f}%"
                else:
                    first_fail = f"no_5m_breakout:m5={chg_5m:.2f}%<{min_m5:.1f}%"
            elif rel_vol < (float(self.cfg.get("copy_signal_min_rel_vol", 0.8)) if is_single_copy else float(self.cfg["rel_vol_min"])):
                req_rv = float(self.cfg.get("copy_signal_min_rel_vol", 0.8)) if is_single_copy else float(self.cfg["rel_vol_min"])
                first_fail = f"low_rel_vol:{rel_vol:.2f}x<{req_rv}x"
            elif opt_filter(self.settings, "use_meme_buy_ratio_filter") and txns_m5 and (buys_5m < int(self.cfg.get("meme_min_buys_5m", 5)) or (buys_5m / max(buys_5m + sells_5m, 1)) < float(self.cfg.get('meme_min_buy_ratio', 0.58))):
                first_fail = f"weak_buyer_flow:buys={buys_5m},sells={sells_5m}"

        passed = first_fail is None
        depth_ratio = round(min(10.0, liq_usd / 100000.0), 3)
        cs_cfg = self.settings.get("copy_signals") or {}
        copy_tag: Optional[str] = None
        base_rank = rel_vol * depth_ratio
        if passed and is_multi_copy:
            copy_tag = f"[COPY_SIGNAL x{cs_wallets}]"
            trigger_tag = f"{trigger_tag} {copy_tag}" if trigger_tag else copy_tag
            boost = float((copy_signal or {}).get("rank_boost") or cs_cfg.get("rank_boost_multi", 1.60))
            rank_score = round(max(1.0, base_rank) * boost, 4)
        elif passed and is_single_copy:
            copy_tag = f"[COPY_SIGNAL x{cs_wallets}]"
            trigger_tag = f"{trigger_tag} {copy_tag}" if trigger_tag else copy_tag
            boost = float((copy_signal or {}).get("rank_boost") or cs_cfg.get("rank_boost_single", 1.25))
            rank_score = round(base_rank * boost, 4)
        else:
            rank_score = round(base_rank, 4) if passed else 0.0

        res = {
            "symbol": symbol,
            "lane": "meme",
            "mint": mint,
            "ticket_kind": "COPY_MULTI" if (passed and is_multi_copy) else ("BREAKOUT_1M" if is_1m_fast else "BREAKOUT"),
            "trigger_tag": trigger_tag,
            "alert_tag": trigger_tag,
            "copy_tag": copy_tag,
            "copy_signal_wallets": cs_wallets if (is_multi_copy or is_single_copy) else 0,
            "copy_signal_mode": cs_mode if (is_multi_copy or is_single_copy) else None,
            "copy_signal_labels": cs_labels if (is_multi_copy or is_single_copy) else [],
            "chg_1m": round(float(chg_1m), 4) if chg_1m is not None else None,
            "chg_5m": round(chg_5m, 4),
            "vol_1h": round(vol_1h, 2),
            "bar_ts": int(time.time() * 1000),
            "close_price": px,
            "signal_low": round(px * (1.0 - float(self.cfg.get("meme_stop_pct", 0.06))), 10),
            "breakout_high": round(px * 0.99, 10),
            "rel_vol": round(rel_vol, 3),
            "spread_bp": 0.0,
            "depth_ratio": depth_ratio,
            "liquidity_usd": round(liq_usd, 2),
            "age_min": round(age_min, 1),
            "rank_score": rank_score,
            "passed": passed,
            "first_fail": first_fail,
        }
        self._persist_signal(res)
        return res

    def replay_history(
        self,
        symbol: str,
        bars: List[Dict[str, Any]],
        lane: str = "perp",
        spread_bp: float = 1.5,
        vol_24h_usd: float = 50_000_000.0,
        depth_ratio: float = 1.2,
    ) -> Dict[str, Any]:
        n = int(self.cfg["preceding_bars"])
        signals: List[Dict[str, Any]] = []
        near_misses: List[Dict[str, Any]] = []
        for idx in range(n, len(bars)):
            sig_bar = bars[idx]
            prior = bars[idx - n : idx]
            h20 = max(b["h"] for b in prior)
            v_med = statistics.median(b["v"] for b in prior)
            rel_vol = (sig_bar["v"] / v_med) if v_med > 0 else 0.0
            close_px = sig_bar["c"]
            if close_px > h20 and rel_vol >= float(self.cfg["rel_vol_min"]) and spread_bp <= float(self.cfg["max_spread_bp"]):
                signals.append({"symbol": symbol, "bar_ts": sig_bar["t"], "close": close_px, "signal_low": sig_bar["l"], "h20": h20, "rel_vol": round(rel_vol, 3), "rank": round(rel_vol * depth_ratio, 3)})
            elif close_px > h20 or (h20 > 0 and (h20 - close_px) / h20 <= 0.0025):
                if close_px <= h20:
                    first_fail = f"no_breakout:close={close_px:.6g}<=H20={h20:.6g}"
                elif rel_vol < float(self.cfg["rel_vol_min"]):
                    first_fail = f"low_rel_vol:{rel_vol:.2f}x<{self.cfg['rel_vol_min']}x"
                else:
                    first_fail = f"wide_spread:{spread_bp:.2f}bp>{self.cfg['max_spread_bp']}bp"
                near_misses.append({"symbol": symbol, "bar_ts": sig_bar["t"], "close": close_px, "h20": h20, "rel_vol": round(rel_vol, 3), "first_fail": first_fail})
        self.db.heartbeat("scout", "OK", f"Replayed {symbol}: {len(signals)} signals, {len(near_misses)} near-misses")
        return {"symbol": symbol, "bars_scanned": max(0, len(bars) - n), "signals": signals, "near_misses": near_misses}

    @staticmethod
    def atr(bars: List[Dict[str, Any]], n: int = 14) -> float:
        if len(bars) < 2:
            return 0.0
        trs = []
        for prev, b in zip(bars[:-1], bars[1:]):
            trs.append(max(b["h"] - b["l"], abs(b["h"] - prev["c"]), abs(b["l"] - prev["c"])))
        trs = trs[-n:]
        return sum(trs) / len(trs) if trs else 0.0

    def atr_stop_pct(self, atr14: float, entry_price: float) -> float:
        lo = float(self.cfg.get("perp_stop_min_pct", 0.010)); hi = float(self.cfg.get("perp_stop_max_pct", 0.030))
        mult = float(self.cfg.get("perp_atr_stop_mult", 1.5))
        raw = (mult * atr14 / entry_price) if entry_price > 0 else lo
        return round(min(hi, max(lo, raw)), 6)

    @staticmethod
    def htf_aligned(side: str, htf: Dict[str, Any]) -> bool:
        trend = htf.get("trend")
        if trend is not None:
            return str(trend).upper() == ("DOWN" if side == "SHORT" else "UP")
        c, e20, e50 = float(htf["close"]), float(htf["ema20"]), float(htf["ema50"])
        if side == "SHORT":
            return c <= e20 and e20 <= e50
        return c >= e20 and e20 >= e50

    def funding_crowded(self, side: str, funding_rate_hourly: float) -> bool:
        lim = float(self.cfg.get("perp_max_adverse_funding_bp", 1.5)) / 10000.0
        return funding_rate_hourly > lim if side == "LONG" else funding_rate_hourly < -lim

    def select_top_candidates(self, candidates: List[Dict[str, Any]], top_k: int = 3) -> List[Dict[str, Any]]:
        passed = [c for c in candidates if c.get("passed")]
        passed.sort(key=lambda x: x["rank_score"], reverse=True)
        return passed[:top_k]

    def _persist_signal(self, res: Dict[str, Any]) -> None:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO signals(
                    ts, lane, symbol, mint, bar_ts, close_price, breakout_high,
                    rel_vol, spread_bp, depth_ratio, rank_score, status, first_fail, payload_json
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    time.time(), res["lane"], res["symbol"], res.get("mint"), int(res.get("bar_ts", 0)),
                    float(res.get("close_price", 0.0)), float(res.get("breakout_high", 0.0)),
                    float(res.get("rel_vol", 0.0)), float(res.get("spread_bp", 0.0)),
                    float(res.get("depth_ratio", 0.0)), float(res.get("rank_score", 0.0)),
                    "PASS" if res["passed"] else "NEAR_MISS", res.get("first_fail"), json.dumps(res),
                ),
            )
