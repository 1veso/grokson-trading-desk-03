"""Agent 4 — Cost Gate: L2 VWAP ask/bid walk, live Jupiter buy+sell quotes, adverse funding, auto resize-down."""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

from db import DeskDB, load_settings, opt_filter
from feeds import jupiter_implied_buy_price, jupiter_round_trip


def walk_book(levels: List[Tuple[float, float]], target_usd: float) -> Dict[str, Any]:
    remaining = float(target_usd)
    filled_usd = 0.0
    filled_qty = 0.0
    worst_px = 0.0
    for px, sz in levels:
        if remaining <= 0:
            break
        lvl_usd = px * sz
        take_usd = min(remaining, lvl_usd)
        take_qty = take_usd / px if px > 0 else 0.0
        filled_usd += take_usd
        filled_qty += take_qty
        worst_px = px
        remaining -= take_usd
    if filled_qty <= 0 or remaining > 1e-6:
        return {"filled": False, "vwap": 0.0, "worst_px": worst_px, "filled_usd": round(filled_usd, 2)}
    return {"filled": True, "vwap": filled_usd / filled_qty, "worst_px": worst_px, "filled_usd": round(filled_usd, 2)}


class CostGateAgent:
    def __init__(self, db: DeskDB, settings: Optional[Dict[str, Any]] = None):
        self.db = db
        self.settings = settings or load_settings()
        self.cfg = self.settings["cost_gate"]

    def evaluate_perp(
        self,
        symbol: str,
        book: Dict[str, Any],
        size_usd: float,
        reward_bp: float = 200.0,
        taker_fee_bp_one_way: Optional[float] = None,
        funding_rate_hourly: float = 0.0,
        slack_bp: float = 4.0,
        side: str = "LONG",
    ) -> Dict[str, Any]:
        quote_age = time.time() - float(book.get("fetched_at", time.time()))
        if quote_age > float(self.cfg["max_quote_age_s"]):
            return self._record("perp", symbol, size_usd, 0, 0, 999, 999, 0, 0, 9999, False, f"stale_quote:{quote_age:.1f}s")
        mid = float(book.get("mid") or 0.0)
        if mid <= 0:
            return self._record("perp", symbol, size_usd, 0, 0, 999, 999, 0, 0, 9999, False, "empty_book")
        ask_walk = walk_book(book["asks"], size_usd)
        bid_walk = walk_book(book["bids"], size_usd)
        if not ask_walk["filled"] or not bid_walk["filled"]:
            return self._record("perp", symbol, size_usd, 0, 0, book["spread_bp"], 999, 0, 0, 9999, False, "insufficient_l2_depth")

        ask_vwap, bid_vwap = ask_walk["vwap"], bid_walk["vwap"]
        best_ask, best_bid = book["best_ask"], book["best_bid"]
        spread_bp = ((best_ask - best_bid) / mid) * 10000.0
        book_impact_bp = max(0.0, ((ask_vwap - best_ask) / mid) * 10000.0) + max(0.0, ((best_bid - bid_vwap) / mid) * 10000.0)
        round_trip_book_loss_bp = ((ask_vwap - bid_vwap) / mid) * 10000.0
        if taker_fee_bp_one_way is None:
            taker_fee_bp_one_way = float(self.settings.get("hl_taker_fee_bp", 4.5))
        fees_bp = float(taker_fee_bp_one_way) * 2.0
        # Page 5: Count ADVERSE funding over 12 bars (1h) for longs; ignore favorable (negative) funding
        # SHORTs pay when funding is negative
        short = str(side or "LONG").upper() == "SHORT"
        funding_bp = max(0.0, (-funding_rate_hourly if short else funding_rate_hourly) * 10000.0)
        total_cycle_bp = round_trip_book_loss_bp + fees_bp + funding_bp

        cap_bp = float(self.cfg["liquid_full_cycle_bp"])
        max_share = float(self.cfg["max_cost_share_of_reward"])
        cost_share = (total_cycle_bp / reward_bp) if reward_bp > 0 else 1.0

        passed, reason = True, "PASS"
        if total_cycle_bp > cap_bp:
            passed, reason = False, f"cycle_cost:{total_cycle_bp:.2f}bp>{cap_bp:.1f}bp"
        elif cost_share > max_share:
            passed, reason = False, f"cost_share:{cost_share*100:.1f}%>{max_share*100:.0f}%_of_reward"
        elif opt_filter(self.settings, "use_perp_tight_slippage"):
            scout_cfg = self.settings.get("scout") or {}
            tight_spread_bp = float(scout_cfg.get("perp_tight_max_spread_bp", 6.0))
            tight_book_loss_bp = float(scout_cfg.get("perp_tight_max_book_loss_bp", 8.0))
            if spread_bp > tight_spread_bp:
                passed, reason = False, f"tight_spread:{spread_bp:.2f}bp>{tight_spread_bp:.1f}bp"
            elif round_trip_book_loss_bp > tight_book_loss_bp:
                passed, reason = False, f"tight_book_loss:{round_trip_book_loss_bp:.2f}bp>{tight_book_loss_bp:.1f}bp"

        res = self._record("perp", symbol, size_usd, ask_vwap, bid_vwap, spread_bp, book_impact_bp, fees_bp, funding_bp, total_cycle_bp, passed, reason)
        res["round_trip_book_loss_bp"] = round(round_trip_book_loss_bp, 4)
        res["worst_buy_price"] = round(ask_vwap * (1.0 + slack_bp / 10000.0), 8)
        res["worst_sell_price"] = round(bid_vwap * (1.0 - slack_bp / 10000.0), 8)
        res["side"] = "SHORT" if short else "LONG"
        res["entry_vwap"] = bid_vwap if short else ask_vwap
        res["worst_entry_price"] = res["worst_sell_price"] if short else res["worst_buy_price"]
        res["slack_bp"] = slack_bp
        res["cost_share_of_reward"] = round(cost_share, 4)
        return res

    def find_largest_passing_perp_size(
        self, symbol: str, book: Dict[str, Any], desired_usd: float, reward_bp: float, funding_rate_hourly: float = 0.0,
        side: str = "LONG",
    ) -> Dict[str, Any]:
        """Page 5: If desired size fails, log original rejection and step down to find largest passing size."""
        first = self.evaluate_perp(symbol, book, desired_usd, reward_bp=reward_bp, funding_rate_hourly=funding_rate_hourly, side=side)
        if first["passed"]:
            return {**first, "resized": False}
        for frac in (0.75, 0.50, 0.25):
            cand_usd = round(desired_usd * frac, 2)
            if cand_usd < 25.0:
                break
            alt = self.evaluate_perp(symbol, book, cand_usd, reward_bp=reward_bp, funding_rate_hourly=funding_rate_hourly, side=side)
            if alt["passed"]:
                return {**alt, "resized": True, "original_rejected_usd": desired_usd, "original_reason": first["reason"]}
        return {**first, "resized": False}

    def evaluate_meme_live(
        self,
        symbol: str,
        mint: str,
        size_usd: float,
        reward_bp: float = 1200.0,
        network_priority_usd: float = 0.08,
        expected_price_usd: Optional[float] = None,
        decimals: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Page 5: Live Jupiter buy + reverse sell quote check with BLOCK:NO_SELL_QUOTE and entry-price sanity guard."""
        rt = jupiter_round_trip(mint, size_usd)
        if not rt["ok"]:
            return self._record("meme", symbol, size_usd, 0, 0, 999, 999, 0, 0, 9999, False, rt["reason"])
        tokens_out = int(rt.get("tokens_out") or 0)
        implied_buy_px = (
            jupiter_implied_buy_price(size_usd, tokens_out, decimals)
            if decimals is not None and tokens_out > 0
            else rt.get("implied_buy_price")
        )
        net_bp = (network_priority_usd / size_usd) * 10000.0 if size_usd > 0 else 0.0
        total_cycle_bp = rt["round_trip_loss_bp"] + net_bp
        cap_bp = float(self.cfg["meme_full_cycle_bp"])
        max_exit = float(self.cfg["meme_exit_impact_pct"])
        max_share = float(self.cfg.get("meme_max_cost_share_of_reward", self.cfg["max_cost_share_of_reward"]))
        cost_share = (total_cycle_bp / reward_bp) if reward_bp > 0 else 1.0

        passed, reason = True, "PASS"
        if expected_price_usd is not None:
            exp_px = float(expected_price_usd or 0.0)
            if not isinstance(decimals, int) or isinstance(decimals, bool) or not (0 <= decimals <= 12):
                passed, reason = False, "price_decimal_mismatch:unknown_decimals"
            elif exp_px <= 0.0 or implied_buy_px is None or float(implied_buy_px) <= 0.0:
                passed, reason = False, "price_decimal_mismatch:no_implied_buy_price"
            else:
                ratio = exp_px / float(implied_buy_px)
                if ratio < (1.0 / 1.2) or ratio > 1.2:
                    passed, reason = (
                        False,
                        f"price_decimal_mismatch:dex={exp_px:.8g},jup={float(implied_buy_px):.8g},ratio={ratio:.4g}x",
                    )
        if passed and rt["sell_impact_pct"] > max_exit:
            passed, reason = False, f"exit_impact:{rt['sell_impact_pct']:.2f}%>{max_exit:.1f}%"
        elif passed and total_cycle_bp > cap_bp:
            passed, reason = False, f"cycle_cost:{total_cycle_bp:.1f}bp>{cap_bp:.1f}bp"
        elif passed and cost_share > max_share:
            passed, reason = False, f"cost_share:{cost_share*100:.1f}%>{max_share*100:.0f}%"

        res = self._record("meme", symbol, size_usd, 0, 0, 0, rt["round_trip_loss_bp"], net_bp, 0, total_cycle_bp, passed, reason)
        res["sell_impact_pct"] = rt["sell_impact_pct"]
        res["tokens_out"] = tokens_out
        res["implied_buy_price"] = implied_buy_px
        return res

    def find_largest_passing_meme_size(
        self,
        symbol: str,
        mint: str,
        desired_usd: float,
        reward_bp: float = 1200.0,
        expected_price_usd: Optional[float] = None,
        decimals: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Auto resize-down for Solana memes using live Jupiter buy + reverse-sell quotes."""
        first = self.evaluate_meme_live(
            symbol, mint, desired_usd, reward_bp=reward_bp, expected_price_usd=expected_price_usd, decimals=decimals
        )
        first_reason = str(first.get("reason", ""))
        if (
            first["passed"]
            or "NO_SELL_QUOTE" in first_reason
            or "NO_BUY_QUOTE" in first_reason
            or "price_decimal_mismatch" in first_reason
        ):
            return {**first, "resized": False}
        for frac in (0.75, 0.50, 0.25, 0.15, 0.10, 0.05):
            cand_usd = round(desired_usd * frac, 2)
            if cand_usd < 25.0:
                break
            alt = self.evaluate_meme_live(
                symbol, mint, cand_usd, reward_bp=reward_bp, expected_price_usd=expected_price_usd, decimals=decimals
            )
            if alt["passed"]:
                return {**alt, "resized": True, "original_rejected_usd": desired_usd, "original_reason": first["reason"]}
        return {**first, "resized": False}

    def evaluate_meme(
        self,
        symbol: str,
        size_usd: float,
        pool_liquidity_usd: float,
        reward_bp: float = 500.0,
        dex_fee_bp_one_way: float = 25.0,
        network_fee_usd: float = 0.08,
        slack_bp: float = 30.0,
    ) -> Dict[str, Any]:
        if pool_liquidity_usd <= 0 or size_usd <= 0:
            return self._record("meme", symbol, size_usd, 0, 0, 999, 999, 0, 0, 9999, False, "invalid_pool")
        side_liq = pool_liquidity_usd / 2.0
        buy_impact_pct = (size_usd / (side_liq + size_usd)) * 100.0
        sell_impact_pct = (size_usd / (side_liq + size_usd)) * 100.0
        book_impact_bp = (buy_impact_pct + sell_impact_pct) * 100.0
        fees_bp = (dex_fee_bp_one_way * 2.0) + ((network_fee_usd / size_usd) * 10000.0)
        total_cycle_bp = book_impact_bp + fees_bp
        cap_bp = float(self.cfg["meme_full_cycle_bp"])
        max_exit = float(self.cfg["meme_exit_impact_pct"])
        max_share = float(self.cfg.get("meme_max_cost_share_of_reward", self.cfg["max_cost_share_of_reward"]))
        cost_share = (total_cycle_bp / reward_bp) if reward_bp > 0 else 1.0
        passed, reason = True, "PASS"
        if sell_impact_pct > max_exit:
            passed, reason = False, f"exit_impact:{sell_impact_pct:.2f}%>{max_exit:.1f}%"
        elif total_cycle_bp > cap_bp:
            passed, reason = False, f"cycle_cost:{total_cycle_bp:.1f}bp>{cap_bp:.1f}bp"
        elif cost_share > max_share:
            passed, reason = False, f"cost_share:{cost_share*100:.1f}%>{max_share*100:.0f}%"
        res = self._record("meme", symbol, size_usd, 0, 0, 0, book_impact_bp, fees_bp, 0, total_cycle_bp, passed, reason)
        res["sell_impact_pct"] = round(sell_impact_pct, 4)
        res["slack_bp"] = slack_bp
        return res

    def _record(self, lane: str, symbol: str, size_usd: float, ask_vwap: float, bid_vwap: float, spread_bp: float, book_impact_bp: float, fees_bp: float, funding_bp: float, total_cycle_bp: float, passed: bool, reason: str) -> Dict[str, Any]:
        with self.db.connect() as conn:
            conn.execute(
                """
                INSERT INTO costs(ts, lane, symbol, size_usd, ask_vwap, bid_vwap, spread_bp, book_impact_bp, fees_bp, funding_bp, total_cycle_bp, passed, reason)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (time.time(), lane, symbol, float(size_usd), float(ask_vwap), float(bid_vwap), float(spread_bp), float(book_impact_bp), float(fees_bp), float(funding_bp), float(total_cycle_bp), 1 if passed else 0, reason),
            )
        self.db.heartbeat("cost", "OK", f"{symbol} ${size_usd:.0f}: {total_cycle_bp:.2f}bp ({reason})")
        return {"lane": lane, "symbol": symbol, "size_usd": size_usd, "ask_vwap": round(ask_vwap, 8), "bid_vwap": round(bid_vwap, 8), "spread_bp": round(spread_bp, 4), "book_impact_bp": round(book_impact_bp, 4), "fees_bp": round(fees_bp, 4), "funding_bp": round(funding_bp, 4), "total_cycle_bp": round(total_cycle_bp, 4), "passed": passed, "reason": reason}
