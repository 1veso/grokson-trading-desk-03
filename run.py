"""Always-on 8-Agent PAPER Trading Daemon (/workspace/desk/run.py).
Rebuilds state on startup, runs 5m closed-bar + 3s settle Scout->Verifier->Cost->Planner->Governor->Executor cycles,
30s Monitor heartbeat watchdog, midnight reconcile, and Telegram polling.
"""
from __future__ import annotations

import json
import logging
import signal
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

DESK_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DESK_DIR))

from db import DATA_DIR, DeskDB, apply_strategy_overrides, load_settings, opt_filter
from feeds import (
    check_clock_drift_s,
    dexscreener_discover_solana_mints,
    dexscreener_token,
    dexscreener_tokens_batch,
    get_rpc_health,
    hl_candles,
    hl_all_mids,
    hl_l2_book,
    hl_meta_and_ctxs,
    hl_perp_universe,
    fetch_btc_macro_regime,
    macro_regime_size_mult,
    hl_htf_trend,
    rugcheck_report,
    solana_get_mint_info,
    solana_multi_balances,
    solana_wallet_balance,
    solana_wallet_snapshot,
)
from governor import RiskGovernor
from agents.scout import ScoutAgent
from agents.verifier import VerifierAgent
from agents.lab import StrategyLabAgent
from agents.cost import CostGateAgent
from agents.planner import PlannerAgent
from agents.executor import ExecutorAgent, PaperVenueLedger
from agents.monitor import MonitorAgent
from agents.reporter import ReporterAgent
from telegram_bot import TelegramController
import smart_wallets
import copy_signals
from velocity_tracker import VelocityTracker

LOG_DIR = DESK_DIR / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler(LOG_DIR / "desk.log"),
        logging.StreamHandler(sys.stdout),
    ],
)
log = logging.getLogger("desk")

CORE_PERPS = ["HYPE", "SOL", "ETH", "ARB", "BTC", "SUI", "DOGE"]
WATCH_MEMES = [
    ("BONK", "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"),
    ("JUP", "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"),
    ("POPCAT", "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"),
    ("WIF", "EKpQGSJtjMFqKZ9KQanSqYXRcF8fBopzLHYxdM65zcjm"),
]

_RUNNING = True


def record_monitor_tick(db: DeskDB, gap_s: float, duration_s: float, now_ts: Optional[float] = None) -> Dict[str, Any]:
    """Persist 20s monitor loop tick telemetry and count stalls (>25s gap or >5s tick duration)."""
    ts = float(now_ts if now_ts is not None else time.time())
    try:
        raw = db.get_meta("monitor_telemetry_json")
        cur = json.loads(raw) if raw else {}
    except Exception:
        cur = {}
    stalled = (float(gap_s) > 25.0) or (float(duration_s) > 5.0)
    stall_count = int(cur.get("stall_count") or 0) + (1 if stalled else 0)
    longest_gap = max(float(cur.get("longest_gap_s") or 0.0), float(gap_s))
    telemetry = {
        "stall_count": stall_count,
        "longest_gap_s": round(longest_gap, 3),
        "last_tick_ts": round(ts, 3),
        "last_tick_duration_s": round(float(duration_s), 3),
    }
    db.set_meta("monitor_telemetry_json", json.dumps(telemetry))
    if stalled:
        db.log_event(
            "monitor", "MONITOR_STALL",
            f"Monitor tick stall detected: gap={gap_s:.2f}s dur={duration_s:.2f}s total_stalls={stall_count}",
            level="WARN",
        )
    return telemetry



def refresh_perp_book(sym: str, books: Dict[str, Any]):
    """Fetch a fresh Hyperliquid L2 book for sym; fall back to the cached snapshot on error."""
    try:
        book = hl_l2_book(sym)
        books[sym] = book
        return book
    except Exception as exc:
        log.warning("Perp book refresh failed for %s, using cached snapshot: %s", sym, exc)
        return books.get(sym)


class _Obj(dict):
    """dict with attribute access (OPEN alert formatting)."""
    __getattr__ = dict.get


def _stop_handler(signum, frame):
    global _RUNNING
    log.info("Received signal %s -> shutting down cleanly", signum)
    _RUNNING = False


signal.signal(signal.SIGTERM, _stop_handler)
signal.signal(signal.SIGINT, _stop_handler)


class TradingDeskDaemon:
    def __init__(self):
        self.settings = load_settings()
        if self.settings.get("mode", "PAPER") != "PAPER":
            raise RuntimeError("Refusing to start non-PAPER mode without STEP 15 sign-off.")
        self.db = DeskDB()
        apply_strategy_overrides(self.settings, self.db)
        self.gov = RiskGovernor(self.db, self.settings)
        self.scout = ScoutAgent(self.db, self.settings)
        self.verifier = VerifierAgent(self.db, self.settings)
        self.lab = StrategyLabAgent(self.db, self.settings)
        self.cost_gate = CostGateAgent(self.db, self.settings)
        self.planner = PlannerAgent(self.db, self.gov, self.settings)
        self.venue = PaperVenueLedger()
        self.executor = ExecutorAgent(self.db, self.gov, self.planner, self.venue, self.settings)
        self.monitor = MonitorAgent(self.db, self.gov, self.settings)
        self.reporter = ReporterAgent(self.db, self.gov, self.settings)
        self.tg = TelegramController(self.db, self.gov, self.monitor, self.reporter)
        self.rule_hash = self.lab.rule_hash()
        self._last_reconcile_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self._cycle_count = 0
        self.velocity = VelocityTracker()
        self._tracked_memes: List[Dict[str, Any]] = [
            {"symbol": s, "mint": m, "source": "anchor"} for s, m in WATCH_MEMES
        ]
        self._fast_eval_cooldown: Dict[str, float] = {}
        self._fast_eval_cooldown_s: float = 90.0
        self._last_copy_poll_ts: float = 0.0
        self._meme_marks: Dict[str, Dict[str, float]] = {}
        self._last_kolscan_check_ts: float = 0.0

    def startup_rebuild(self) -> None:
        log.info("=== GROKSON DESK // NODE-03 STARTING (MODE=%s, HASH=%s) ===", self.settings["mode"], self.rule_hash)
        with self.db.connect() as conn:
            smart_wallets.ensure_schema(conn)
            copy_signals.ensure_schema(conn)
        self._refresh_macro_regime(force=True)
        rebuilt = self.monitor.rebuild_state()
        drift = check_clock_drift_s()
        self.gov.check_clock_drift(drift)
        self.db.set_meta("daemon_started_at", str(int(time.time())))
        self.db.set_meta("daemon_status", "RUNNING")
        for ag in ("scout", "verifier", "lab", "cost", "planner", "executor", "monitor", "reporter"):
            self.db.heartbeat(ag, "OK", "Daemon online")
        log.info("Startup rebuild complete: %d open positions, clock_drift=%.3fs", len(rebuilt), drift)

    def _refresh_macro_regime(self, force: bool = False) -> Dict[str, Any]:
        mcfg = self.settings.get("macro_regime") or {}
        sma_days = int(mcfg.get("btc_sma_days", 20))
        info = fetch_btc_macro_regime(sma_days=sma_days, cache_ttl_s=900.0, force=force)
        try:
            self.db.set_meta("macro_regime_json", json.dumps(info))
        except Exception:
            pass
        return info

    def _poll_copy_signals(self) -> Dict[str, Any]:
        """Fail-soft poll of watched human Solana wallets for fresh meme buys."""
        try:
            with self.db.connect() as conn:
                res = copy_signals.poll_watched_wallets(conn, self.settings, timeout=2.5, wall_timeout=8.0)
            if res.get("new_buys", 0) > 0:
                log.info(
                    "Copy watcher: polled=%d swaps=%d new_buys=%d active_mints=%d (%dms)",
                    res.get("watched_wallets", 0), res.get("swaps_scanned", 0),
                    res.get("new_buys", 0), res.get("active_mints", 0), res.get("poll_duration_ms", 0),
                )
            return res
        except Exception as exc:
            log.warning("Copy watcher poll error (non-fatal): %s", exc)
            return {"error": str(exc)}

    def _refresh_kolscan_if_due(self) -> None:
        """Fail-soft daily KOLscan leaderboard refresh (enforces <= max_tx_per_day)."""
        try:
            with self.db.connect() as conn:
                res = copy_signals.refresh_kolscan_wallets(conn, self.settings, force=False)
            if not res.get("skipped"):
                log.info(
                    "KOLscan refresh: checked=%d added=%d rejected_bots=%d err=%s",
                    res.get("checked", 0), res.get("added", 0), res.get("rejected_bots", 0), res.get("error"),
                )
        except Exception as exc:
            log.warning("KOLscan refresh error (non-fatal): %s", exc)

    def _record_meme_entry_outcome(self, cand: Dict[str, Any], status: str, reason: str) -> None:
        """Attach the real post-scout outcome (opened / skipped / blocked + reason) to the latest PASS
        signal row of this meme, so the tape can show why a PASS did not become a trade."""
        try:
            mint = cand.get("mint")
            sym = cand.get("symbol")
            with self.db.connect() as conn:
                if mint:
                    row = conn.execute(
                        "SELECT id, payload_json FROM signals WHERE lane='meme' AND status='PASS' AND mint=? ORDER BY id DESC LIMIT 1",
                        (mint,),
                    ).fetchone()
                else:
                    row = conn.execute(
                        "SELECT id, payload_json FROM signals WHERE lane='meme' AND status='PASS' AND symbol=? ORDER BY id DESC LIMIT 1",
                        (sym,),
                    ).fetchone()
                if not row:
                    return
                try:
                    payload = json.loads(row["payload_json"] or "{}")
                except Exception:
                    payload = {}
                if not isinstance(payload, dict):
                    payload = {}
                payload["entry_outcome"] = {"status": status, "reason": str(reason), "ts": time.time()}
                conn.execute("UPDATE signals SET payload_json=? WHERE id=?", (json.dumps(payload, default=str), row["id"]))
        except Exception as exc:
            log.warning("Meme entry outcome record skipped for %s: %s", cand.get("symbol"), exc)

    def _record_copy_outcome(self, cand: Dict[str, Any], status: str, reason: str) -> None:
        if cand.get("lane", "meme") == "meme":
            self._record_meme_entry_outcome(cand, status, reason)
        if not (cand.get("copy_signal") or int(cand.get("copy_signal_wallets") or 0) > 0):
            return
        mint = cand.get("mint")
        if not mint:
            return
        try:
            with self.db.connect() as conn:
                copy_signals.update_signal_outcome(conn, mint, status, reason, symbol=cand.get("symbol"))
        except Exception as exc:
            log.warning("Copy outcome update skipped for %s: %s", mint[:8], exc)

    def _refresh_strategy_overrides(self) -> None:
        """Reload live HUD strategy overrides from desk.db in-place before each cycle."""
        try:
            base = load_settings()
            with self.monitor._lock:  # overrides reset to YAML for a moment; the exit thread must not see that
                apply_strategy_overrides(self.settings, self.db, base_settings=base)
            self.rule_hash = self.lab.rule_hash()
        except Exception as exc:
            log.warning("Strategy override refresh skipped: %s", exc)

    def run_5m_cycle(self) -> Dict[str, Any]:
        self._cycle_count += 1
        t0 = time.time()
        self._refresh_strategy_overrides()
        log.info("--- Starting 5m PAPER scan cycle #%d ---", self._cycle_count)
        macro_info = self._refresh_macro_regime()

        # Check clock drift breaker (#6)
        drift = check_clock_drift_s()
        self.gov.check_clock_drift(drift)

        candidates: List[Dict[str, Any]] = []
        hl_meta = hl_meta_and_ctxs()
        by_coin = hl_meta["by_coin"]
        books: Dict[str, Dict[str, Any]] = {}

        # 1. Scan Hyperliquid Perp Lane (dynamic top-N liquid universe) + update Monitor exits on latest closed bar
        scfg = self.settings["scout"]
        universe = hl_perp_universe(by_coin, int(scfg.get("perp_universe_size", 30)), float(scfg.get("perp_min_24h_vol_usd", 5_000_000)),
                                     float(scfg.get("spot_perp_vol_24h_min", 5_000_000)))
        for p in self.monitor.active_positions.values():
            if p.get("lane") == "perp" and p["symbol"] not in universe:
                universe.append(p["symbol"])
        self._perp_universe = list(universe)
        perp_tf = str(scfg.get("perp_timeframe", "15m"))
        perp_lookback_h = {"15m": 16, "5m": 8}.get(perp_tf, 24)  # 5m: 96 bars (ADX/EMA warm-up)
        btc_htf = hl_htf_trend("BTC") if opt_filter(self.settings, "use_btc_htf_trend_gate") else None
        perp_fail_counts: Dict[str, int] = {}
        for coin in universe:
            if coin not in by_coin:
                continue
            try:
                meta = by_coin[coin]
                book = hl_l2_book(coin)
                books[coin] = book
                bars = hl_candles(coin, perp_tf, perp_lookback_h)
                if not bars:
                    continue
                # Monitor exits for open perp positions on this coin:
                #  1) STOP PASS on the closed 5m sub-bar(s) since last cycle (no gap, no overlap, no false trail stops)
                #  2) CLOCK PASS on the latest CLOSED strategy bar so time_bars counts real 15m bars, not 5m cycles
                closed_evts: List[Dict[str, Any]] = []
                if any(p.get("lane") == "perp" and p["symbol"] == coin for p in self.monitor.active_positions.values()):
                    now_ms = int(time.time() * 1000)
                    try:
                        sub_bars = [b for b in hl_candles(coin, "5m", 1) if int(b.get("T", 0)) <= now_ms][-3:]
                    except Exception as exc:
                        log.warning("5m sub-bar fetch failed for %s, stop pass retried next cycle (last 3 sub-bars): %s", coin, exc)
                        sub_bars = []
                    for i, sb in enumerate(sub_bars):
                        closed_evts += self.monitor.check_bar(
                            coin, sb, funding_rate_hourly=meta["funding"], bar_clock=True, count_bar=False,
                            accrue_funding=(i == len(sub_bars) - 1),
                        ) or []
                    closed_strategy = [b for b in bars if int(b.get("T", 0)) <= now_ms]
                    if closed_strategy:
                        closed_evts += self.monitor.check_bar(
                            coin, closed_strategy[-1], funding_rate_hourly=meta["funding"], bar_clock=True, count_bar=True,
                            accrue_funding=False,
                        ) or []
                for ce in closed_evts:
                    self._notify_perp_evt(ce)

                top5 = min(sum(px * sz for px, sz in book["asks"][:5]), sum(px * sz for px, sz in book["bids"][:5]))
                depth_ratio = round(min(10.0, top5 / 1000.0), 3)
                htf = hl_htf_trend(coin) if opt_filter(self.settings, "perp_htf_trend_filter") else None
                sig = self.scout.evaluate_bars(
                    symbol=coin, bars=bars, lane="perp",
                    spread_bp=book["spread_bp"], vol_24h_usd=meta["day_ntl_vlm"],
                    depth_ratio=depth_ratio, quote_age_s=time.time() - book["fetched_at"],
                    perp_premium_bp=meta["premium_bp"],
                    funding_rate_hourly=meta["funding"], htf=htf, btc_htf_trend=btc_htf,
                )
                fk = str(sig.get("first_fail") or "PASS").split(":")[0]
                perp_fail_counts[fk] = perp_fail_counts.get(fk, 0) + 1
                if sig["passed"]:
                    candidates.append(sig)
            except Exception as exc:
                log.warning("Perp scan error (%s): %s", coin, exc)
        log.info("Perp lane: scanned %d/%d liquid perps in %.1fs | gates=%s", sum(perp_fail_counts.values()), len(universe), time.time() - t0, perp_fail_counts)

        # Fill perps now. Waiting for the meme scan only made the entry price older.
        executed = self._execute_candidates([c for c in candidates if c["lane"] == "perp"], by_coin, books, macro_info)

        # 2. Scan Solana Meme Lane (Dynamic DexScreener Discovery + Core Anchors)
        # Live 5m mark for open Solana meme positions (stop/target/time exits)
        for p in [p for p in list(self.monitor.active_positions.values()) if p.get("lane") == "meme"]:
            try:
                snap = json.loads(p["wallet_snap_json"]) if p.get("wallet_snap_json") else {}
                mint = snap.get("mint")
                if not mint:
                    continue
                pair = (dexscreener_token(mint).get("pairs") or [None])[0]
                px = float(pair.get("priceUsd") or 0.0) if pair else 0.0
                if px > 0:
                    for evt in self.monitor.check_bar(p["symbol"], {"h": px, "l": px, "c": px}) or []:
                        self._notify_meme_evt(evt)
            except Exception as exc:
                log.warning("Meme 5m mark skipped for %s: %s", p.get("symbol"), exc)
        # A/B shadow: 5m bar tick for Strategy C rows whose Strategy A position already closed
        self.poll_ab_orphans(bar=True)
        discovered = dexscreener_discover_solana_mints(WATCH_MEMES, max_mints=30, min_liq_usd=float(self.settings["scout"]["meme_liq_min"]))
        try:
            with self.db.connect() as conn:
                active_copy = copy_signals.get_active_copy_signals(conn, self.settings)
        except Exception:
            active_copy = {}
        seen_mints = {d["mint"] for d in discovered}
        for cmint, cs in active_copy.items():
            if cmint not in seen_mints:
                discovered.append({"symbol": cs.get("symbol") or "", "mint": cmint, "source": "copy_signal"})
                seen_mints.add(cmint)
        if discovered:
            self._tracked_memes = list(discovered)
        dex_batch = dexscreener_tokens_batch([d["mint"] for d in discovered])
        chg_1m_map = self.velocity.record_batch(dex_batch)
        self._persist_velocity_meta()
        meme_scanned = 0
        meme_passed = 0
        meme_fail_counts: Dict[str, int] = {}
        for item in discovered:
            mint = item["mint"]
            cs_item = active_copy.get(mint)
            try:
                dex = dex_batch.get(mint) or {"mint": mint, "pairs": [], "fetched_at": time.time()}
                if not dex["pairs"]:
                    meme_fail_counts["no_solana_pair"] = meme_fail_counts.get("no_solana_pair", 0) + 1
                    if cs_item:
                        with self.db.connect() as conn:
                            copy_signals.update_signal_outcome(conn, mint, "BLOCKED", "no_solana_pair")
                    continue
                meme_scanned += 1
                top_pair = dex["pairs"][0]
                sym = item["symbol"] or ((top_pair.get("baseToken") or {}).get("symbol") or mint[:6])
                sig = self.scout.evaluate_meme_pool(
                    sym, mint, top_pair,
                    quote_age_s=time.time() - float(dex.get("fetched_at", time.time())),
                    chg_1m=chg_1m_map.get(mint),
                    copy_signal=cs_item,
                )
                if sig["passed"]:
                    meme_passed += 1
                    sig["dex_data"] = dex
                    sig["discovery_source"] = item["source"]
                    if cs_item:
                        sig["copy_signal"] = cs_item
                    candidates.append(sig)
                elif sig.get("first_fail"):
                    fkey = str(sig["first_fail"]).split(":")[0]
                    meme_fail_counts[fkey] = meme_fail_counts.get(fkey, 0) + 1
                    if cs_item:
                        wait_only = (
                            cs_item.get("entry_mode") == "single_wallet_breakout"
                            and fkey in ("no_breakout", "no_5m_breakout", "low_rel_vol", "weak_buyer_flow")
                        )
                        with self.db.connect() as conn:
                            copy_signals.update_signal_outcome(
                                conn, mint, "WATCHING" if wait_only else "BLOCKED", str(sig["first_fail"]), symbol=sym
                            )
            except Exception as exc:
                log.warning("Meme scan error (%s): %s", mint[:8], exc)

        # Check RPC health breaker (#8)
        # Meme-lane only (never pauses perps). HUD reset clears the cumulative counters.
        if self.db.get_meta("rpc_reset_requested", "0") == "1":
            from feeds import reset_rpc_stats
            reset_rpc_stats()
            self.db.set_meta("rpc_reset_requested", "0")
        from feeds import probe_rpc_recovery
        probe_rpc_recovery()
        self.gov.set_rpc_breaker(get_rpc_health()["high_error_rate"])

        # Memes use their own top 3, so neither lane can push the other out.
        executed += self._execute_candidates([c for c in candidates if c["lane"] == "meme"], by_coin, books, macro_info)

        # Midnight UTC reconcile & paper nights increment
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if today != self._last_reconcile_day:
            self.monitor.midnight_reconcile()
            nights = int(self.db.get_meta("paper_nights_completed", "0") or 0) + 1
            self.db.set_meta("paper_nights_completed", str(nights))
            self._last_reconcile_day = today

        elapsed = round(time.time() - t0, 2)
        self.db.set_meta("last_scan_ts", str(int(time.time())))
        self.db.set_meta("scan_cycles_completed", str(self._cycle_count))
        self.db.heartbeat("scout", "OK", f"Cycle #{self._cycle_count}: {len(candidates)} pass, {executed} filled ({elapsed}s)")
        self.db.heartbeat("monitor", "OK", f"Open positions: {len(self.monitor.active_positions)}")
        self.db.heartbeat("reporter", "OK", f"Equity=${self.gov.get_equity():.2f}")
        top_fails = ", ".join(f"{k}={v}" for k, v in sorted(meme_fail_counts.items(), key=lambda kv: -kv[1])[:4]) or "none"
        log.info("Cycle #%d done in %.2fs | perp=%d meme_discovered=%d(scanned=%d,pass=%d,fails:[%s]) | candidates=%d | executed=%d | open=%d",
                 self._cycle_count, elapsed, len(books), len(discovered), meme_scanned, meme_passed, top_fails, len(candidates), executed, len(self.monitor.active_positions))
        return {"cycle": self._cycle_count, "candidates": len(candidates), "executed": executed, "elapsed_s": elapsed}

    def _notify_perp_evt(self, ce: Dict[str, Any]) -> None:
        eq_now = self.gov.get_equity()
        mode_lbl = self.settings.get("mode", "PAPER")
        if ce.get("partial"):
            self.tg.send_message(
                f"[{mode_lbl}] PARTIAL {float(ce.get('fraction') or 0)*100:.0f}% {ce.get('side', 'LONG')} {ce['symbol']} | Exit ${ce['exit_price']:.6g} | "
                f"Realized ${ce['net_pnl_usd']:+.2f} | Stop ${ce['new_stop']:.6g} | Equity ${eq_now:,.2f}"
            )
            return
        self.tg.send_message(
            f"[{mode_lbl}] CLOSE {ce.get('side', 'LONG')} {ce['symbol']} ({ce['exit_reason']}) | "
            f"Exit ${ce['exit_price']:.6g} | Net ${ce['net_pnl_usd']:+.2f} | Equity ${eq_now:,.2f}"
        )

    def poll_perp_exits(self) -> int:
        """One live check of every open perp stop and take profit."""
        if not any(p.get("lane") == "perp" for p in list(self.monitor.active_positions.values())):
            self.monitor.mark_live_coverage()
            return 0
        mids = hl_all_mids(timeout=3.0)
        evts = self.monitor.check_perp_live(mids, book_fn=lambda c: hl_l2_book(c, timeout=3.0))
        for ce in evts:
            log.info("LIVE PERP EXIT: %s", ce)
            self._notify_perp_evt(ce)
        return len(evts)

    def _perp_exit_loop(self) -> None:
        """Own thread, so a slow scan or meme check can never delay a stop."""
        while _RUNNING:
            try:
                self.poll_perp_exits()
            except Exception as exc:
                log.warning("Live perp exit check failed, retrying: %s", exc)
            time.sleep(max(1.0, float((self.settings.get("perp_exit") or {}).get("live_poll_s", 2.0))))

    def _rpc_recover_loop(self) -> None:
        """Own thread for the Solana recovery probe, so a slow RPC call never delays a perp stop check."""
        while _RUNNING:
            try:
                self._rpc_recover_tick()
            except Exception as exc:
                log.warning("Solana RPC recovery probe skipped: %s", exc)
            time.sleep(max(1.0, float((self.settings.get("perp_exit") or {}).get("live_poll_s", 2.0))))

    def _rpc_recover_tick(self) -> None:
        """Auto-recover the Solana RPC indicator: handle a HUD reset request and, while unhealthy,
        probe with getSlot (throttled). Runs after the stop check so it never delays a stop."""
        from feeds import probe_rpc_recovery, reset_rpc_stats
        if self.db.get_meta("rpc_reset_requested", "0") == "1":
            reset_rpc_stats()
            self.db.set_meta("rpc_reset_requested", "0")
        if self.db.get_meta("lane_paused_meme_rpc", "0") == "1":
            probe_rpc_recovery(timeout=2.0)
            self.gov.set_rpc_breaker(get_rpc_health()["high_error_rate"])

    def _execute_candidates(self, cands: List[Dict[str, Any]], by_coin: Dict[str, Any], books: Dict[str, Any], macro_info: Dict[str, Any]) -> int:
        """Run the best 3 candidates of one lane through the gates. Returns the number of positions opened."""
        top3 = self.scout.select_top_candidates(cands, top_k=3)
        _picked = {id(c) for c in top3}
        for c in cands:
            if c.get("lane") == "meme" and c.get("passed") and id(c) not in _picked:
                self._record_meme_entry_outcome(c, "SKIPPED", "not_in_top_3_this_cycle")
        executed = 0
        for cand in top3:
            sym = cand["symbol"]
            lane = cand["lane"]
            # Limits first: a blocked entry never touches Verifier/RugCheck/Jupiter/RPC
            pre_block = self.gov.can_open_symbol(sym, lane, cand.get("side") if lane == "perp" else None, mint=cand.get("mint") if lane == "meme" else None)
            if pre_block:
                log.info("Pre-network guard skipped %s (%s): %s", sym, lane, pre_block)
                if lane == "meme":
                    self._record_meme_entry_outcome(cand, "SKIPPED", str(pre_block))
                continue
            if lane == "perp":
                ver = self.verifier.verify_perp(sym, by_coin)
                if ver["decision"] != "PASS":
                    continue
                # Refresh L2 right before Cost Gate: the top-of-cycle snapshot is ~20-25s old after scanning
                book = refresh_perp_book(sym, books)
                if book is None:
                    continue
                side = cand.get("side", "LONG")
                if side == "SHORT":
                    entry_est = book["best_bid"] or cand["close_price"]
                else:
                    entry_est = book["best_ask"] or cand["close_price"]
                stop_dist = float(cand.get("stop_dist_pct") or self.scout.atr_stop_pct(0.0, entry_est))
                stop_px = entry_est * (1.0 + stop_dist) if side == "SHORT" else entry_est * (1.0 - stop_dist)
                r_bp = stop_dist * 10000.0
                reward_bp = max(50.0, 2.0 * r_bp)
                sizing = self.gov.size_for_trade("perp", entry_est, stop_px)
                macro_mult = macro_regime_size_mult(self.settings, "perp", side, macro_info)
                eff_notional = round(float(sizing["notional_usd"]) * macro_mult, 4)
                if eff_notional < 25.0:
                    continue
                cg = self.cost_gate.find_largest_passing_perp_size(
                    sym, book, eff_notional, reward_bp=reward_bp, funding_rate_hourly=by_coin[sym]["funding"], side=side
                )
                if not cg["passed"]:
                    continue
                capped_notional = min(float(cg["size_usd"]), eff_notional)
                tkt = self.planner.build_ticket(
                    sym, "perp", cand["close_price"], cg["worst_entry_price"], stop_px,
                    cand["bar_ts"], cg["total_cycle_bp"], self.rule_hash,
                    breakout_level=(cand["breakdown_low"] if side == "SHORT" else cand["breakout_high"]), side=side,
                    max_notional_usd=capped_notional,
                )
                tkt["macro_regime"] = macro_info.get("regime")
                tkt["macro_mult"] = macro_mult
                dec = self.gov.reserve_ticket(tkt, data_age_s=time.time() - book["fetched_at"])
                if dec.approved:
                    res = self.executor.execute_ticket(tkt, fill_price_override=cg["entry_vwap"])
                    if res.get("status") == "OPENED":
                        executed += 1
                        self.monitor.rebuild_state()
                        tkt = _Obj({**tkt, **(self.monitor.active_positions.get(res.get("position_id")) or {})})
                        mode_lbl = self.settings.get("mode", "PAPER")
                        _pe = self.settings.get("perp_exit") or {}
                        from server import compute_position_leverage
                        _lev = compute_position_leverage("perp", float(tkt.notional_usd), self.gov.get_equity(), float(self.settings.get("perp_leverage", 20)))
                        self.tg.send_message(
                            f"[{mode_lbl}] OPEN {side} {sym} (perp) @ ${tkt.entry_price:.6g} | "
                            f"Stop ${tkt.stop_price:.6g} (-{float(_pe.get('stop_loss_r', 1.0)):g}R) | "
                            + (f"Take profit ${tkt.target_price:.6g} (+{float(_pe['take_profit_r']):g}R) | " if float(_pe.get("take_profit_r", 0.0)) > 0
                               else f"Trail from +{float(_pe.get('trail_activation_r', 1.5)):g}R, no fixed target | ") +
                            f"Notional ${tkt.notional_usd:,.2f} | Risk ${tkt.risk_usd:.2f} | "
                            f"Lev: {_lev['applied_leverage']:.2f}x acct ({int(_lev['margin_leverage'])}x margin, ${_lev['margin_usd']:,.0f} used)"
                        )
            elif lane == "meme":
                if self._execute_meme_candidate(cand):
                    executed += 1
        return executed

    def _persist_velocity_meta(self) -> None:
        st = self.velocity.status()
        self.db.set_meta("velocity_tracked_pools", str(st["tracked_pools"]))
        self.db.set_meta("velocity_ready_pools", str(st["ready_pools"]))
        self.db.set_meta("velocity_last_sample_ts", str(st["last_sample_ts"]))

    def _execute_meme_candidate(self, cand: Dict[str, Any]) -> bool:
        """Run full post-scout pipeline for a Solana meme candidate: Verifier -> Confluence -> Snapshot -> Cost -> Execute."""
        sym = cand["symbol"]
        mint = cand["mint"]
        trig_tag = cand.get("trigger_tag") or "[5M]"
        pre_block = self.gov.can_open_symbol(sym, "meme", mint=mint)
        if pre_block:
            log.info("Pre-network guard skipped %s %s (meme): %s", sym, trig_tag, pre_block)
            self._record_copy_outcome(cand, "SKIPPED", str(pre_block))
            return False
        ver = self.verifier.verify_solana_meme(sym, mint, dex_data=cand.get("dex_data"), require_rugcheck=True)
        if ver["decision"] != "PASS":
            self._record_copy_outcome(cand, "BLOCKED", f"verifier:{ver.get('failed_field') or ver.get('reason') or 'blocked'}")
            return False
        ver_ev = ver.get("evidence") or {}
        rc = ver_ev.get("rugcheck") or {}
        pair_addr = ver_ev.get("pool") or (((cand.get("dex_data") or {}).get("pairs") or [{}])[0].get("pairAddress"))
        conf = smart_wallets.check_confluence(self.db, self.settings, sym, mint, pair_address=pair_addr)
        if not conf["passed"] and opt_filter(self.settings, "use_meme_confluence_filter"):
            log.info(
                "Meme confluence skip %s %s (%s): confluence_fail:buyers=%d<%d note=%s",
                sym, trig_tag, mint[:8], conf["distinct_buyers"], conf["min_distinct_buyers"], conf["note"],
            )
            self.db.log_event(
                "scout", "CONFLUENCE_SKIP",
                f"{sym} {trig_tag} confluence_fail:buyers={conf['distinct_buyers']}<{conf['min_distinct_buyers']} ({conf['note']})",
                level="INFO", symbol=sym,
            )
            self._record_copy_outcome(cand, "BLOCKED", f"confluence_fail:buyers={conf['distinct_buyers']}<{conf['min_distinct_buyers']}")
            return False
        if conf["smart_hits"] > 0:
            cand["rank_score"] = round(float(cand.get("rank_score") or 1.0) * float(conf["boost_mult"]), 4)
            cand["confluence_tag"] = conf["tag"]
        # Rule: no wallet snapshot, no meme trade
        try:
            snap = solana_wallet_snapshot(mint, rc.get("creator"), rc.get("top10_accounts") or [], cand.get("liquidity_usd", 0.0))
        except Exception as exc:
            log.warning("Meme snapshot failed for %s (%s) -> skipping entry", sym, exc)
            self._record_copy_outcome(cand, "BLOCKED", "snapshot_failed")
            return False
        snap["trigger_tag"] = trig_tag
        snap["chg_1m"] = cand.get("chg_1m")
        snap["chg_5m"] = cand.get("chg_5m")
        snap["confluence_buyers"] = conf["buyers"]
        snap["confluence_distinct_buyers"] = conf["distinct_buyers"]
        snap["confluence_smart_hits"] = conf["smart_hits"]
        snap["confluence_tag"] = conf["tag"]
        if cand.get("copy_tag"):
            snap["copy_tag"] = cand.get("copy_tag")
            snap["copy_signal_wallets"] = int(cand.get("copy_signal_wallets") or 0)
            snap["copy_signal_labels"] = list(cand.get("copy_signal_labels") or [])
        raw_decimals = ver_ev.get("decimals")
        if not isinstance(raw_decimals, int) or isinstance(raw_decimals, bool) or not (0 <= raw_decimals <= 12):
            log.warning("Meme entry blocked %s (%s): price_decimal_mismatch:unknown_decimals=%r", sym, mint[:8], raw_decimals)
            self.db.log_event("cost_gate", "PRICE_DECIMAL_MISMATCH", f"{sym} blocked: unknown on-chain decimals={raw_decimals!r}", level="WARN", symbol=sym)
            self._record_copy_outcome(cand, "BLOCKED", "price_decimal_mismatch:unknown_decimals")
            return False
        mint_decimals = int(raw_decimals)
        snap["decimals"] = mint_decimals
        if pair_addr:
            snap["pool"] = pair_addr
        macro_info = self._refresh_macro_regime()
        macro_mult = macro_regime_size_mult(self.settings, "meme", "LONG", macro_info)
        meme_cap = float(self.settings["size_caps"]["meme"])
        try:
            planned = self.gov.size_for_trade("meme", cand["close_price"] * 1.003, cand["signal_low"])
            desired_usd = (min(meme_cap, float(planned.get("notional_usd") or 0.0)) or meme_cap) * macro_mult
        except Exception:
            desired_usd = meme_cap * macro_mult
        close_px = float(cand.get("close_price") or 0.0)
        sig_low = float(cand.get("signal_low") or 0.0)
        r_bp = (abs(close_px - sig_low) / close_px * 10000.0) if (close_px > 0 and sig_low > 0) else 400.0
        meme_reward_bp = max(1200.0, 2.0 * r_bp)
        cg = self.cost_gate.find_largest_passing_meme_size(
            sym, mint, desired_usd, reward_bp=meme_reward_bp, expected_price_usd=close_px, decimals=mint_decimals
        )
        if not cg["passed"]:
            if "price_decimal_mismatch" in str(cg.get("reason") or ""):
                log.warning("Meme entry blocked %s (%s): %s", sym, mint[:8], cg.get("reason"))
                self.db.log_event("cost_gate", "PRICE_DECIMAL_MISMATCH", f"{sym} blocked: {cg.get('reason')}", level="WARN", symbol=sym)
            self._record_copy_outcome(cand, "BLOCKED", f"cost_gate:{cg.get('reason') or 'failed'}")
            return False
        jup_buy_px = cg.get("implied_buy_price")
        if not jup_buy_px or float(jup_buy_px) <= 0.0 or close_px <= 0.0 or not ((1.0 / 1.2) <= (close_px / float(jup_buy_px)) <= 1.2):
            ratio_str = f"{(close_px / float(jup_buy_px)):.4g}x" if (jup_buy_px and float(jup_buy_px) > 0.0) else "n/a"
            reason = f"price_decimal_mismatch:dex={close_px:.8g},jup={jup_buy_px},ratio={ratio_str}"
            log.warning("Meme entry blocked %s (%s): %s", sym, mint[:8], reason)
            self.db.log_event("cost_gate", "PRICE_DECIMAL_MISMATCH", f"{sym} blocked: {reason}", level="WARN", symbol=sym)
            self._record_copy_outcome(cand, "BLOCKED", reason)
            return False
        snap["entry_dex_price"] = close_px
        snap["entry_jup_price"] = float(jup_buy_px)
        # Jupiter decides the meme entry price (never DexScreener).
        entry_fill_px = float(jup_buy_px)
        meme_stop_pct = float((self.settings.get("scout") or {}).get("meme_stop_pct", 0.06))
        sig_low_eff = min(float(cand["signal_low"]), entry_fill_px * (1.0 - meme_stop_pct))
        tkt = self.planner.build_ticket(
            sym, "meme", entry_fill_px, entry_fill_px * 1.003, sig_low_eff,
            cand["bar_ts"], cg["total_cycle_bp"], self.rule_hash, breakout_level=cand["breakout_high"]
        )
        tkt["mint"] = mint
        if macro_mult != 1.0:
            for k in ("qty", "notional_usd", "risk_usd", "risk_pct"):
                if k in tkt and tkt[k] is not None:
                    tkt[k] = round(float(tkt[k]) * macro_mult, 8)
        tkt["macro_regime"] = macro_info.get("regime")
        tkt["macro_mult"] = macro_mult
        # Clamp ticket to the largest size the CostGate actually passed (exit-impact / cycle-cost safe)
        cg_size = float(cg.get("size_usd") or 0.0)
        if cg_size > 0 and float(tkt.get("notional_usd") or 0.0) > cg_size:
            f = cg_size / float(tkt["notional_usd"])
            for k in ("qty", "notional_usd", "risk_usd", "risk_pct"):
                if k in tkt and tkt[k] is not None:
                    tkt[k] = round(float(tkt[k]) * f, 8)
            tkt["cost_gate_clamped"] = True
        tkt["trigger_tag"] = trig_tag
        tkt["confluence"] = {
            "distinct_buyers": conf["distinct_buyers"],
            "smart_hits": conf["smart_hits"],
            "tag": conf["tag"],
            "boost_mult": conf["boost_mult"],
        }
        dec = self.gov.reserve_ticket(tkt, data_age_s=1.0)
        if not dec.approved:
            self._record_copy_outcome(cand, "BLOCKED", f"governor:{getattr(dec, 'reason', 'rejected')}")
            return False
        res = self.executor.execute_ticket(tkt, fill_price_override=entry_fill_px)
        if res.get("status") == "OPENED":
            self._record_copy_outcome(cand, "EXECUTED", f"opened:{res.get('position_id')}")
            self.monitor.rebuild_state()
            self.monitor.attach_wallet_snapshot(res["position_id"], snap)
            tkt = _Obj({**tkt, **(self.monitor.active_positions.get(res.get("position_id")) or {})})
            mode_lbl = self.settings.get("mode", "PAPER")
            smart_tag = f" {conf['tag']}" if conf.get("tag") else ""
            cs_labels = list(cand.get("copy_signal_labels") or [])
            cs_info = ""
            if cand.get("copy_tag"):
                lbl_str = ", ".join(str(x).split(" (")[0][:18] for x in cs_labels[:3])
                cs_info = f" | Copy: {cand['copy_tag']}" + (f" ({lbl_str})" if lbl_str else "")
            self.db.log_event(
                "executor", "MEME_OPEN",
                f"{sym} {trig_tag}{smart_tag} entry=${tkt.entry_price:.6g} chg_1m={cand.get('chg_1m')} chg_5m={cand.get('chg_5m')}",
                level="INFO", symbol=sym,
            )
            from server import compute_position_leverage
            _lev = compute_position_leverage("meme", float(tkt.notional_usd), self.gov.get_equity(), float(self.settings.get("perp_leverage", 20)))
            _mcfg = self.settings.get("meme_exit") or {}
            _mpct = float(_mcfg.get("partial_take_pct", 25.0))
            _mr = float(_mcfg.get("partial_take_r", 2.5))
            _mt = float(_mcfg.get("trail_pct", 18.0))
            _mtt = float(_mcfg.get("tight_trail_pct", 14.0))
            _mtr = float(_mcfg.get("tight_trail_r", 4.0))
            self.tg.send_message(
                f"[{mode_lbl}] OPEN LONG {sym} {trig_tag}{smart_tag} (meme) @ ${tkt.entry_price:.6g} | "
                f"Stop ${tkt.stop_price:.6g} | {_mpct:.0f}% @{_mr:g}R + trail -{_mt:.0f}% (-{_mtt:.0f}% >{_mtr:g}R) | "
                f"Buyers(15m): {conf['distinct_buyers']} | Smart hits: {conf['smart_hits']}{cs_info} | "
                f"Notional ${tkt.notional_usd:,.2f} | Risk ${tkt.risk_usd:.2f} | "
                f"Lev: {_lev['applied_leverage']:.2f}x (1x spot)"
            )
            return True
        self._record_copy_outcome(cand, "SKIPPED", f"executor:{res.get('status') or 'not_opened'}")
        return False

    def poll_meme_velocity(self) -> int:
        """Fast 20s Solana meme velocity sampler: updates rolling 1m buffer and triggers [1M_FAST] breakouts."""
        if not self._tracked_memes:
            return 0
        try:
            with self.db.connect() as conn:
                active_copy = copy_signals.get_active_copy_signals(conn, self.settings)
        except Exception:
            active_copy = {}
        tracked_items = list(self._tracked_memes[:30])
        tracked_set = {d.get("mint") for d in tracked_items if d.get("mint")}
        for cmint, cs in active_copy.items():
            if cmint not in tracked_set:
                tracked_items.append({"symbol": cs.get("symbol") or "", "mint": cmint, "source": "copy_signal"})
                tracked_set.add(cmint)
        mints = [d["mint"] for d in tracked_items if d.get("mint")]
        if not mints:
            return 0
        dex_batch = dexscreener_tokens_batch(mints)
        chg_1m_map = self.velocity.record_batch(dex_batch)
        self._persist_velocity_meta()

        if self.gov.is_killed():
            return 0
        if self.db.get_meta("lane_paused_meme", "0") == "1":
            return 0

        now = time.time()
        # Prune expired per-mint cooldowns
        self._fast_eval_cooldown = {
            m: ts for m, ts in self._fast_eval_cooldown.items() if now - ts < self._fast_eval_cooldown_s
        }
        min_m1 = float(self.settings["scout"].get("meme_1m_breakout_pct", 1.5))
        fast_candidates: List[Dict[str, Any]] = []
        for item in tracked_items:
            mint = item.get("mint")
            if not mint:
                continue
            cs_item = active_copy.get(mint)
            is_multi_copy = bool(cs_item and cs_item.get("entry_mode") == "multi_wallet")
            chg_1m = chg_1m_map.get(mint)
            if not is_multi_copy and (chg_1m is None or chg_1m < min_m1):
                continue
            if now - self._fast_eval_cooldown.get(mint, 0.0) < self._fast_eval_cooldown_s:
                continue
            dex = dex_batch.get(mint)
            if not dex or not dex.get("pairs"):
                continue
            top_pair = dex["pairs"][0]
            sym = item.get("symbol") or ((top_pair.get("baseToken") or {}).get("symbol") or mint[:6])
            if self.gov.can_open_symbol(sym, "meme", mint=mint):
                continue
            self._fast_eval_cooldown[mint] = now
            sig = self.scout.evaluate_meme_pool(
                sym, mint, top_pair,
                quote_age_s=max(0.0, now - float(dex.get("fetched_at", now))),
                chg_1m=chg_1m,
                copy_signal=cs_item,
            )
            if sig["passed"]:
                sig["dex_data"] = dex
                sig["discovery_source"] = item.get("source", "velocity_fast")
                if cs_item:
                    sig["copy_signal"] = cs_item
                fast_candidates.append(sig)
                log.info(
                    "Fast 1m breakout candidate %s [1M_FAST]: chg_1m=%.2f%% chg_5m=%.2f%% liq=$%.0f",
                    sig["symbol"], chg_1m, float(sig.get("chg_5m") or 0.0), float(sig.get("liquidity_usd") or 0.0),
                )

        executed = 0
        if fast_candidates:
            fast_top = self.scout.select_top_candidates(fast_candidates, top_k=2)
            _fpicked = {id(c) for c in fast_top}
            for c in fast_candidates:
                if id(c) not in _fpicked:
                    self._record_meme_entry_outcome(c, "SKIPPED", "not_in_top_2_fast_poll")
            for cand in fast_top:
                if self._execute_meme_candidate(cand):
                    executed += 1
        return executed

    def poll_meme_tripwires(self) -> None:
        """Poll open Solana meme positions (default every 10s via meme_exit.monitor_interval_s): dev wallet -> top-10 holders -> pool liquidity."""
        meme_positions = [p for p in self.monitor.active_positions.values() if p.get("lane") == "meme"]
        for p in meme_positions:
            snap = json.loads(p["wallet_snap_json"]) if p.get("wallet_snap_json") else {}
            mint = snap.get("mint")
            if not mint:
                continue
            try:
                dex = dexscreener_token(mint)
                pairs = dex.get("pairs") or []
                pinned_pool = snap.get("pool")
                pair = next((pr for pr in pairs if pinned_pool and pr.get("pairAddress") == pinned_pool), None) or (pairs[0] if pairs else None)
                px = float(pair.get("priceUsd") or 0.0) if pair else 0.0
                liq = float((pair.get("liquidity") or {}).get("usd") or 0.0) if pair else 0.0
                dev_bal = solana_wallet_balance(snap["creator"], mint) if snap.get("creator") else None
                h0 = snap.get("holders0") or {}
                h_now = solana_multi_balances(list(h0.keys())) if h0 else None
                evt = self.monitor.check_meme_tripwires(p["id"], px, liq, dev_bal, h_now)
                if evt:
                    log.warning("MEME TRIPWIRE FIRED: %s", evt)
                    self.tg.send_message(f"TRIPWIRE EXIT: {evt['symbol']} {evt['exit_reason']} net=${evt['net_pnl_usd']:+.2f}")
                elif px > 0:
                    evt = self.monitor.check_meme_price(p["id"], px)
                    if evt:
                        log.info("MEME EXIT: %s", evt)
                        self._notify_meme_evt(evt)
                mark_info = self.monitor.get_meme_mark(p["id"])
                if mark_info:
                    self._meme_marks[p["id"]] = mark_info
            except Exception as exc:
                log.warning("Meme tripwire poll skipped for %s: %s", p["symbol"], exc)
        self._meme_marks = {k: v for k, v in self._meme_marks.items() if k in self.monitor.active_positions}
        self.db.set_meta("meme_marks_json", json.dumps(self._meme_marks))
        self.poll_ab_orphans(bar=False)

    def _notify_meme_evt(self, evt: Dict[str, Any]) -> None:
        mode_lbl = self.settings.get("mode", "PAPER")
        for e in ([evt["partial_evt"]] if evt.get("partial_evt") else []) + [evt]:
            if e.get("partial"):
                cfg = self.settings.get("meme_exit") or {}
                frac = float(e.get("fraction") or (float(cfg.get("partial_take_pct", 25.0)) / 100.0))
                self.tg.send_message(
                    f"[{mode_lbl}] PARTIAL {frac:.0%} @ {float(cfg.get('partial_take_r', 2.5)):g}R {e['symbol']} (meme) | Exit ${e['exit_price']:.6g} | Realized ${e['net_pnl_usd']:+.2f} | "
                    f"Remaining {1 - frac:.0%} trailing {float(cfg.get('trail_pct', 18)):.0f}% (-{float(cfg.get('tight_trail_pct', 14)):.0f}% >{float(cfg.get('tight_trail_r', 4)):g}R), stop ${e['new_stop']:.6g} | Equity ${self.gov.get_equity():,.2f}")
            else:
                self.tg.send_message(f"[{mode_lbl}] CLOSE {e['symbol']} (meme) {e['exit_reason']} @ ${e['exit_price']:.6g} | net=${e['net_pnl_usd']:+.2f}")

    def poll_ab_orphans(self, bar: bool = False) -> None:
        """Keep polling live prices for Strategy C shadow rows after Strategy A already closed (no equity impact)."""
        try:
            orphans = self.monitor.ab_open_orphans()
        except Exception as exc:
            log.warning("A/B orphan lookup failed: %s", exc)
            return
        for r in orphans:
            mint = r.get("mint")
            if not mint:
                continue
            try:
                dex = dexscreener_token(mint)
                pair = (dex.get("pairs") or [None])[0]
                px = float(pair.get("priceUsd") or 0.0) if pair else 0.0
                liq = float((pair.get("liquidity") or {}).get("usd") or 0.0) if pair else 0.0
                snap = {}
                with self.db.connect() as conn:
                    row = conn.execute("SELECT wallet_snap_json FROM positions WHERE id=?", (r["source_position_id"],)).fetchone()
                if row and row["wallet_snap_json"]:
                    snap = json.loads(row["wallet_snap_json"])
                dev_bal = solana_wallet_balance(snap["creator"], mint) if (snap.get("creator") and not bar) else None
                h0 = snap.get("holders0") or {}
                h_now = solana_multi_balances(list(h0.keys())) if (h0 and not bar) else None
                evts = self.monitor.ab_tripwire(r["source_position_id"], snap, px, liq, dev_bal, h_now)
                if not evts and px > 0:
                    evts = self.monitor.ab_tick(r["source_position_id"], px, px, px, bar=bar)
                for ev in evts:
                    log.info("A/B SHADOW C CLOSED: %s", ev)
            except Exception as exc:
                log.warning("A/B shadow poll skipped for %s: %s", r.get("symbol"), exc)

    def run_forever(self) -> None:
        self.startup_rebuild()
        threading.Thread(target=self._perp_exit_loop, name="perp-exits", daemon=True).start()
        threading.Thread(target=self._rpc_recover_loop, name="rpc-recovery", daemon=True).start()
        # Run first scan immediately so live telemetry populates right away
        try:
            self.run_5m_cycle()
        except Exception as exc:
            log.exception("Initial scan cycle error: %s", exc)

        # Initial copy-signal poll on startup (fail-soft)
        self._poll_copy_signals()
        self._last_copy_poll_ts = time.time()

        last_hb = time.time()
        last_meme_poll = time.time()
        last_vel_poll = time.time()
        last_bar_slot = int(time.time() // 300)
        copy_poll_interval = float((self.settings.get("copy_signals") or {}).get("poll_interval_s", 60.0))
        meme_poll_interval = max(2.0, float((self.settings.get("meme_exit") or {}).get("monitor_interval_s", 10.0)))
        while _RUNNING:
            now = time.time()
            # Refresh monitor heartbeat immediately if >=20s elapsed (including right after VM resume)
            if now - last_hb >= 20.0:
                self.db.heartbeat("monitor", "OK", f"Watchdog alive; open={len(self.monitor.active_positions)}")
                last_hb = now
            if not _RUNNING:
                break
            # Throttled copy-signal wallet watcher poll (default 60s)
            if now - self._last_copy_poll_ts >= copy_poll_interval:
                self._poll_copy_signals()
                self._last_copy_poll_ts = time.time()
            if not _RUNNING:
                break
            # Throttled KOLscan daily refresh check (checked every 3600s; module enforces 24h interval)
            if now - self._last_kolscan_check_ts >= 3600.0:
                self._refresh_kolscan_if_due()
                self._last_kolscan_check_ts = time.time()
            if not _RUNNING:
                break
            # Fast Solana meme stop & rug-tripwire poll (default 10s via meme_exit.monitor_interval_s) + stall telemetry
            if now - last_meme_poll >= meme_poll_interval:
                _gap_s = now - last_meme_poll
                _t0 = time.time()
                if any(p.get("lane") == "meme" for p in self.monitor.active_positions.values()):
                    self.poll_meme_tripwires()
                else:
                    self.poll_ab_orphans(bar=False)
                if _RUNNING and (now - last_vel_poll >= 20.0):
                    try:
                        self.poll_meme_velocity()
                    except Exception as exc:
                        log.warning("Fast 1m velocity poll error: %s", exc)
                    last_vel_poll = time.time()
                _dur_s = time.time() - _t0
                record_monitor_tick(self.db, _gap_s, _dur_s, now_ts=time.time())
                last_meme_poll = time.time()
                self.db.heartbeat("monitor", "OK", f"Watchdog alive; open={len(self.monitor.active_positions)}")
                last_hb = last_meme_poll
            if not _RUNNING:
                break
            # Fast 2s Telegram command poll so /profit, /status, /positions reply right away
            self.tg.poll_commands()
            if not _RUNNING:
                break
            # 5m closed bar + 3s settle trigger
            slot = int(now // 300)
            sec_in_slot = now % 300
            if slot > last_bar_slot and sec_in_slot >= 3.0:
                last_bar_slot = slot
                try:
                    self.run_5m_cycle()
                except Exception as exc:
                    log.exception("5m cycle error: %s", exc)
                self.db.heartbeat("monitor", "OK", f"Post-5m cycle alive; open={len(self.monitor.active_positions)}")
                last_hb = time.time()
            # Interruptible 2s sleep so SIGTERM exits in <=0.5s
            for _ in range(4):
                if not _RUNNING:
                    break
                time.sleep(0.5)

        self.db.set_meta("daemon_status", "STOPPED")
        log.info("Daemon stopped cleanly.")


if __name__ == "__main__":
    TradingDeskDaemon().run_forever()
