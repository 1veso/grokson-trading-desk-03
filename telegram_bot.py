"""Telegram alert & command handler (/start, /status, /pause, /resume, /kill, /flatten, /positions, /report). Never logs token."""
from __future__ import annotations

import os
import time
from typing import Any, Dict, Optional

import requests

from db import DeskDB
from governor import RiskGovernor
from agents.monitor import MonitorAgent
from agents.reporter import ReporterAgent


class TelegramController:
    def __init__(self, db: DeskDB, governor: RiskGovernor, monitor: MonitorAgent, reporter: ReporterAgent):
        self.db = db
        self.governor = governor
        self.monitor = monitor
        self.reporter = reporter
        self._token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self._session = requests.Session()
        self._pending_flatten_ts: float = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self._token)

    def _api(self, method: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 8.0) -> Optional[Dict[str, Any]]:
        if not self._token:
            return None
        try:
            url = f"https://api.telegram.org/bot{self._token}/{method}"
            ft = max(0.5, float(timeout))
            resp = self._session.post(url, json=payload or {}, timeout=(min(3.0, ft), ft))
            if resp.status_code == 200:
                return resp.json()
        except Exception:
            return None
        return None

    def get_chat_id(self) -> Optional[str]:
        return self.db.get_meta("telegram_chat_id") or os.environ.get("TELEGRAM_CHAT_ID") or None

    def send_message(self, text: str, chat_id: Optional[str] = None) -> bool:
        cid = chat_id or self.get_chat_id()
        if not cid or not self._token:
            return False
        res = self._api("sendMessage", {"chat_id": cid, "text": text})
        return bool(res and res.get("ok"))

    def poll_commands(self) -> int:
        if not self._token:
            return 0
        offset = int(self.db.get_meta("telegram_update_offset", "0") or 0)
        res = self._api("getUpdates", {"offset": offset, "timeout": 0, "limit": 20})
        if not res or not res.get("ok"):
            return 0
        handled = 0
        for upd in res.get("result") or []:
            uid = int(upd["update_id"])
            self.db.set_meta("telegram_update_offset", str(uid + 1))
            msg = upd.get("message") or {}
            chat_id = str((msg.get("chat") or {}).get("id") or "")
            text = (msg.get("text") or "").strip()
            if not chat_id or not text:
                continue
            saved_cid = self.get_chat_id()
            if not saved_cid and text.startswith("/start"):
                self.db.set_meta("telegram_chat_id", chat_id)
                self.send_message("GROKSON DESK // NODE-03 linked in PAPER mode. Commands: /status /positions /report /pause /resume /kill /flatten", chat_id)
                handled += 1
                continue
            if saved_cid and chat_id != saved_cid:
                continue
            self._handle_command(text, chat_id)
            handled += 1
        return handled

    def _handle_command(self, text: str, chat_id: str) -> None:
        cmd = text.split()[0].split("@")[0].lower()
        if cmd == "/status":
            gov = self.governor.status_snapshot()
            by_lane = gov.get("by_lane") or {}
            lane_parts = [
                f"{ln.upper()}: {by_lane[ln]['open_positions']}/{by_lane[ln]['max_positions']} ({by_lane[ln]['open_risk_pct']:.2f}%/{by_lane[ln]['risk_cap_pct']:.2f}%)"
                for ln in ("perp", "meme") if ln in by_lane
            ]
            lane_str = (" | " + " | ".join(lane_parts)) if lane_parts else ""
            eq_now = float(gov.get("paper_equity_usd") or 0.0)
            tot_notional = sum(float(p.get("notional_usd") or 0.0) for p in self.monitor.active_positions.values())
            tot_lev = (tot_notional / eq_now) if eq_now > 0 else 0.0
            copy_line = ""
            try:
                import copy_signals
                with self.db.connect() as conn:
                    cs = copy_signals.get_copy_signals_state(conn, limit=5)
                lp = float(cs.get("last_poll_ts") or 0.0)
                age_txt = f"{int(max(0, time.time() - lp))}s ago" if lp > 0 else "never"
                copy_line = (
                    f"\nCopy Signals: {cs.get('watched_wallets', 0)} wallets | "
                    f"Active: {cs.get('active_mints', 0)} | Total: {cs.get('total_detections', 0)} | Last poll: {age_txt}"
                )
            except Exception:
                copy_line = ""
            self.send_message(
                f"MODE: {gov['mode']} | Equity: ${eq_now:,.2f} | Open: {gov['open_positions']}/{gov['open_positions_max']} | "
                f"Risk: {gov['open_risk_pct']:.2f}%/{gov['total_open_risk_cap_pct']:.2f}% | Lev: {tot_lev:.2f}x{lane_str} | Breakers: {gov['active_breakers'] or 'CLEAR'}{copy_line}",
                chat_id,
            )
        elif cmd == "/pause":
            for lane in ("perp", "spot", "meme"):
                self.db.set_meta(f"lane_paused_{lane}", "1")
            self.db.log_event("telegram", "LANES_PAUSED", "All lanes paused via /pause (stops preserved)", level="WARN")
            self.send_message("ALL LANES PAUSED (perp, spot, meme). New entries blocked; existing stops preserved. Send /resume to re-enable.", chat_id)
        elif cmd == "/resume":
            if self.governor.is_killed():
                self.send_message("Cannot /resume while KILL SWITCH is active. Clear kill switch explicitly on desk.", chat_id)
                return
            for lane in ("perp", "spot", "meme"):
                self.db.set_meta(f"lane_paused_{lane}", "0")
            self.db.log_event("telegram", "LANES_RESUMED", "All lanes resumed via /resume")
            self.send_message("ALL LANES RESUMED (perp, spot, meme).", chat_id)
        elif cmd == "/kill":
            r = self.governor.engage_kill("telegram_kill")
            self.send_message(f"KILL SWITCH ENGAGED. Canceled {r['canceled_tickets']} tickets / {r['canceled_orders']} entries. Stops preserved.", chat_id)
        elif cmd == "/flatten":
            if "confirm" in text.lower() and (time.time() - self._pending_flatten_ts) < 60.0:
                closed = self.monitor.flatten_all()
                self._pending_flatten_ts = 0.0
                self.send_message(f"FLATTEN EXECUTED: Closed {len(closed)} positions.", chat_id)
            else:
                self._pending_flatten_ts = time.time()
                self.send_message("Confirm flatten within 60s by sending: /flatten confirm", chat_id)
        elif cmd == "/positions":
            pos = list(self.monitor.active_positions.values())
            if not pos:
                self.send_message("No open positions.", chat_id)
            else:
                from server import compute_position_leverage
                _eq = self.governor.get_equity()
                _plev = float(self.governor.settings.get("perp_leverage", 20))
                lines = []
                for p in pos:
                    _lv = compute_position_leverage(p.get("lane", "perp"), float(p.get("notional_usd") or 0.0), _eq, _plev)
                    _lstr = f"Lev: {_lv['applied_leverage']:.2f}x (1x spot)" if p.get("lane") == "meme" else f"Lev: {_lv['applied_leverage']:.2f}x acct ({int(_lv['margin_leverage'])}x margin, ${_lv['margin_usd']:,.0f} used)"
                    lines.append(f"{p['symbol']} {p.get('side','LONG')} qty={p['qty']} entry={p['entry_price']} stop={p['stop_price']} target={p['target_price']} | {_lstr} | bars={p['bars_held']}/{p['max_bars']}")
                self.send_message("\n".join(lines), chat_id)
        elif cmd == "/report":
            self.send_message(self.reporter.format_telegram_daily(), chat_id)
        elif cmd == "/profit":
            self.send_message(self._format_profit_report(), chat_id)

    def _format_profit_report(self) -> str:
        from datetime import datetime
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("Europe/Berlin")
        with self.db.connect() as conn:
            rows = conn.execute(
                "SELECT id, symbol, side, lane, status, entry_price, exit_price, qty, notional_usd, risk_usd, gross_pnl_usd, fees_usd, slippage_usd, net_pnl_usd, exit_reason, opened_at, closed_at, stop_price, target_price, bars_held, max_bars "
                "FROM positions ORDER BY opened_at ASC"
            ).fetchall()
        from agents.reporter import group_closed_positions
        closed = group_closed_positions([r for r in rows if r["status"] == "CLOSED"])  # one position = one trade
        opened = [r for r in rows if r["status"] == "OPEN"]
        eq = self.governor.get_equity()
        mode = self.governor.settings.get("mode", "PAPER")
        total_net = sum(float(r["net_pnl_usd"] or 0.0) for r in closed)
        total_fees = sum(float(r["fees_usd"] or 0.0) + float(r["slippage_usd"] or 0.0) for r in closed)
        wins = sum(1 for r in closed if float(r["net_pnl_usd"] or 0.0) > 0)
        losses = len(closed) - wins
        wr = (wins / len(closed) * 100.0) if closed else 0.0
        from server import compute_promotion_check, compute_position_leverage
        promo = compute_promotion_check(closed)
        promo_note = "" if promo["meaningful"] else " (<4 trades)"
        lines = [
            f"[GROKSON {mode} // ALL TRADES PROFIT REPORT]",
            f"Equity: ${eq:,.2f} | Closed Net: ${total_net:+.2f} | Fees+Slip: ${total_fees:.2f}",
            f"Closed: {len(closed)} ({wins}W / {losses}L, {wr:.0f}% win) | Open: {len(opened)}",
            f"Promo Check: Drop-Best-3 ${promo['drop_best_3_net_usd']:+.2f} | 2x-Slip ${promo['stress_2x_slippage_net_usd']:+.2f}{promo_note}",
        ]
        if closed:
            lines.append("")
            lines.append("CLOSED TRADES:")
            show = closed[-40:]
            if len(closed) > 40:
                lines.append(f"(showing latest 40 of {len(closed)})")
            for idx, r in enumerate(show, 1):
                ts = float(r["closed_at"] or r["opened_at"] or 0)
                tstr = datetime.fromtimestamp(ts, tz=tz).strftime("%m-%d %H:%M") if ts else "--"
                ep = float(r["entry_price"] or 0)
                xp = float(r["exit_price"] or 0)
                net = float(r["net_pnl_usd"] or 0)
                reason = r["exit_reason"] or "CLOSED"
                lines.append(f"{idx}. {tstr} {r['symbol']} ({reason}): {ep:.6g} -> {xp:.6g} | ${net:+.2f}")
        else:
            lines.append("")
            lines.append("No closed trades yet.")
        if opened:
            lines.append("")
            lines.append("OPEN POSITIONS:")
            perp_lev_cfg = float(self.governor.settings.get("perp_leverage", 20))
            for r in opened:
                ep = float(r["entry_price"] or 0)
                sp = float(r["stop_price"] or 0)
                tp = float(r["target_price"] or 0)
                lv = compute_position_leverage(r["lane"], float(r["notional_usd"] or 0.0), eq, perp_lev_cfg)
                if r["lane"] == "meme":
                    lines.append(f"- {r['symbol']} {r['side']} @ {ep:.6g} | Stop {sp:.6g} | Lev: {lv['applied_leverage']:.2f}x (1x spot) | 40% @2R + trail -12% (-10% >4R) | {r['bars_held']}/{r['max_bars']} bars")
                else:
                    lines.append(f"- {r['symbol']} {r['side']} @ {ep:.6g} | Stop {sp:.6g} | Lev: {lv['applied_leverage']:.2f}x acct ({int(lv['margin_leverage'])}x margin, ${lv['margin_usd']:,.0f} used) | 2R {tp:.6g} (50% partial + 1R trail) | {r['bars_held']}/{r['max_bars']} bars")
        try:
            import smart_wallets
            with self.db.connect() as conn:
                sw = smart_wallets.get_stats(conn, recent_limit=0)
            if sw.get("checks_total", 0) > 0:
                lines.append("")
                lines.append(
                    f"Confluence(15m): {sw['checks_passed']}/{sw['checks_total']} passed | "
                    f"Tracked wallets: {sw['tracked_count']} ({sw['qualified_count']} qualified) | "
                    f"Smart hits: {sw['smart_hit_checks']}"
                )
        except Exception:
            pass
        try:
            import ab_shadow
            with self.db.connect() as conn:
                ab_card = ab_shadow.format_scorecard(ab_shadow.summary(conn))
        except Exception:
            ab_card = ""
        body = "\n".join(lines)
        if ab_card:
            # keep the scorecard intact under Telegram's 4096 limit
            body = body[: 3990 - len(ab_card)] + "\n\n" + ab_card
        return body[:4000]
