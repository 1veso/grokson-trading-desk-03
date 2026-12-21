"""Agent 2 — Verifier: 3 profiles, 8 Solana SPL checks + hardened RugCheck door (allowlist T22, insiderNetworks, fail-closed)."""
from __future__ import annotations

import re
import time
from typing import Any, Dict, List, Optional, Set

from db import DeskDB, load_settings, opt_filter
import feeds
from feeds import dexscreener_token, rugcheck_report, solana_get_mint_info

ALLOWED_TOKEN_PROGRAMS = {
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
}
# Allowlist-only Token-2022 extensions: only safe metadata/group extensions are permitted.
ALLOWED_T22_EXTENSIONS = frozenset({
    "metadataPointer",
    "tokenMetadata",
    "groupPointer",
    "groupMemberPointer",
    "tokenGroup",
    "tokenGroupMember",
})
RESTRICTED_T22_EXTENSIONS = {"transferFeeConfig", "permanentDelegate", "transferHook", "defaultAccountState", "confidentialTransferMint"}


def _extract_active_extensions(raw_exts: Any) -> Set[str]:
    """Normalize Token-2022 extensions from RPC list or RugCheck token_extensions dict/list."""
    if not raw_exts:
        return set()
    if isinstance(raw_exts, dict):
        return {str(k) for k, v in raw_exts.items() if v is not None and v is not False}
    if isinstance(raw_exts, (list, tuple, set)):
        out: Set[str] = set()
        for item in raw_exts:
            if isinstance(item, str) and item.strip():
                out.add(item.strip())
            elif isinstance(item, dict) and item.get("extension"):
                out.add(str(item["extension"]))
        return out
    return set()


def sanitize_untrusted_text(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_\-\.\s]", "", str(raw or ""))[:48].strip()
    return cleaned or "UNKNOWN"


class VerifierAgent:
    def __init__(self, db: DeskDB, settings: Optional[Dict[str, Any]] = None):
        self.db = db
        self.settings = settings or load_settings()
        self.scout_cfg = self.settings["scout"]
        self.tw_cfg = self.settings.get("meme_tripwires") or {}

    def verify_perp(self, symbol: str, hl_meta_by_coin: Dict[str, Any]) -> Dict[str, Any]:
        clean_sym = sanitize_untrusted_text(symbol).upper().replace("-PERP", "")
        entry = hl_meta_by_coin.get(clean_sym)
        if not entry:
            return self._record("perp", clean_sym, "BLOCK", "symbol_not_in_hl_meta", {"symbol": clean_sym})
        if entry["mark_px"] <= 0:
            return self._record("perp", clean_sym, "HOLD", "invalid_mark_price", entry)
        return self._record(
            "perp", clean_sym, "PASS", None,
            {"asset_index": entry["asset_index"], "sz_decimals": entry["sz_decimals"], "max_leverage": entry["max_leverage"], "mark_px": entry["mark_px"]},
        )

    def verify_spot(self, symbol: str, venue_meta: Dict[str, Any]) -> Dict[str, Any]:
        clean_sym = sanitize_untrusted_text(symbol).upper()
        if clean_sym not in venue_meta:
            return self._record("spot", clean_sym, "BLOCK", "symbol_not_in_spot_meta", {"symbol": clean_sym})
        return self._record("spot", clean_sym, "PASS", None, venue_meta[clean_sym])

    def verify_solana_meme(
        self,
        expected_symbol: str,
        mint: str,
        dex_data: Optional[Dict[str, Any]] = None,
        rpc_data: Optional[Dict[str, Any]] = None,
        rugcheck_data: Optional[Dict[str, Any]] = None,
        require_rugcheck: bool = False,
        prior_liquidity_usd: Optional[float] = None,
        lp_rpc_burned_pct: Any = None,
    ) -> Dict[str, Any]:
        clean_expected = sanitize_untrusted_text(expected_symbol).upper()
        checks: List[Dict[str, Any]] = []
        try:
            dex = dex_data if dex_data is not None else dexscreener_token(mint)
            rpc = rpc_data if rpc_data is not None else solana_get_mint_info(mint)
            rc = rugcheck_data
            if rc is None and require_rugcheck:
                rc = rugcheck_report(mint)
        except Exception as exc:
            return self._record("meme", clean_expected, "UNKNOWN", f"feed_error:{exc}", {"mint": mint})

        pairs = dex.get("pairs") or []
        top_pair = pairs[0] if pairs else None
        base_token = (top_pair or {}).get("baseToken") or {}
        actual_mint = base_token.get("address")
        actual_sym = sanitize_untrusted_text(base_token.get("symbol") or "").upper()
        checks.append({"check": "mint_and_symbol_match", "ok": bool(top_pair and actual_mint == mint and actual_sym == clean_expected)})

        pool_addr = (top_pair or {}).get("pairAddress")
        checks.append({"check": "pool_address", "ok": bool(pool_addr)})

        if not rpc.get("found"):
            return self._record("meme", clean_expected, "UNKNOWN", "rpc_mint_not_found", {"mint": mint, "checks": checks})

        checks.append({"check": "mint_authority_revoked", "ok": rpc.get("mint_authority") is None})
        checks.append({"check": "freeze_authority_revoked", "ok": rpc.get("freeze_authority") is None})
        checks.append({"check": "token_program", "ok": rpc.get("token_program") in ALLOWED_TOKEN_PROGRAMS})

        # Allowlist-only Token-2022 extensions across both RPC mint info and RugCheck report
        rpc_exts = _extract_active_extensions(rpc.get("extensions"))
        rc_exts = _extract_active_extensions(rc.get("token_extensions")) if isinstance(rc, dict) else set()
        disallowed_exts = sorted(e for e in (rpc_exts | rc_exts) if e not in ALLOWED_T22_EXTENSIONS)
        checks.append({"check": "token2022_allowlist_extensions", "ok": len(disallowed_exts) == 0, "found": disallowed_exts})

        decimals = rpc.get("decimals")
        checks.append({"check": "decimals", "ok": isinstance(decimals, int) and 0 <= decimals <= 12})

        liq_usd = float(((top_pair or {}).get("liquidity") or {}).get("usd") or 0.0)
        checks.append({"check": "liquidity_usd", "ok": liq_usd >= float(self.scout_cfg["meme_liq_min"]), "value": round(liq_usd, 2)})

        if prior_liquidity_usd and prior_liquidity_usd > 0:
            drop_pct = ((prior_liquidity_usd - liq_usd) / prior_liquidity_usd) * 100.0
            checks.append({"check": "liquidity_drop_revoked", "ok": drop_pct <= 25.0, "drop_pct": round(drop_pct, 2)})

        created_ms = (top_pair or {}).get("pairCreatedAt")
        age_min = ((time.time() * 1000.0 - float(created_ms)) / 60000.0) if created_ms else 0.0
        checks.append({"check": "pool_age_min", "ok": age_min >= float(self.scout_cfg["meme_pool_age_min"]), "value": round(age_min, 1)})

        liq_obj = (top_pair or {}).get("liquidity") or {}
        checks.append({"check": "pool_vaults_balanced", "ok": float(liq_obj.get("base") or 0) > 0 and float(liq_obj.get("quote") or 0) > 0})

        max_chase_5m = float(self.scout_cfg.get("meme_max_5m_chase_pct", 25.0))
        chg_5m_val = float(((top_pair or {}).get("priceChange") or {}).get("m5") or 0.0)
        checks.append({"check": "max_5m_chase_exceeded", "ok": chg_5m_val <= max_chase_5m, "value": round(chg_5m_val, 2), "max": max_chase_5m})

        # Hardened RugCheck door checks (fail-closed on missing critical fields + insiderNetworks)
        if rc is not None:
            if not rc.get("found"):
                checks.append({"check": "rugcheck_indexed", "ok": False, "detail": "missing_or_404"})
            else:
                checks.append({"check": "rugcheck_not_rugged", "ok": not bool(rc.get("rugged"))})
                dangers = rc.get("danger") or []
                checks.append({"check": "rugcheck_no_danger", "ok": len(dangers) == 0, "danger": dangers})
                max_top10 = float(self.tw_cfg.get("max_top10_pct", 35.0))
                top10 = rc.get("top10_pct")
                checks.append({"check": "rugcheck_top10_pct", "ok": top10 is not None and float(top10) <= max_top10, "value": top10, "max": max_top10})
                max_top1 = float(self.tw_cfg.get("max_top1_pct", 10.0))
                top1 = rc.get("top1_pct")
                checks.append({"check": "rugcheck_top1_pct", "ok": top1 is not None and float(top1) <= max_top1, "value": top1, "max": max_top1})
                max_dev = float(self.tw_cfg.get("max_dev_pct", 5.0))
                dev_pct = rc.get("dev_pct")
                checks.append({"check": "rugcheck_dev_pct", "ok": dev_pct is not None and float(dev_pct) <= max_dev, "value": dev_pct, "max": max_dev})
                max_ins = int(self.tw_cfg.get("max_insiders", 0))
                ins = int(rc.get("insiders") or 0)
                checks.append({"check": "rugcheck_insiders", "ok": ins <= max_ins, "value": ins, "max": max_ins})
                # Insider-network supply-share cap (replaces == 0 starvation bug; fails closed on malformed/missing share)
                max_ins_sup = float(self.tw_cfg.get("max_insider_supply_pct", 15.0))
                raw_ins_nets = rc.get("insider_networks") if rc.get("insider_networks") is not None else rc.get("insiderNetworks")
                if isinstance(raw_ins_nets, (list, tuple, set, dict)):
                    ins_net_cnt = len(raw_ins_nets)
                elif isinstance(raw_ins_nets, (int, float)):
                    ins_net_cnt = int(raw_ins_nets)
                else:
                    ins_net_cnt = 1 if raw_ins_nets else 0
                raw_ins_sup = rc.get("insider_supply_pct")
                ins_sup_pct: Optional[float] = None
                if raw_ins_sup is not None:
                    try:
                        ins_sup_pct = float(raw_ins_sup)
                        if ins_sup_pct != ins_sup_pct or ins_sup_pct < 0.0:
                            ins_sup_pct = None
                    except (TypeError, ValueError):
                        ins_sup_pct = None
                elif ins_net_cnt == 0:
                    ins_sup_pct = 0.0
                checks.append({
                    "check": "rugcheck_insider_networks",
                    "ok": ins_sup_pct is not None and ins_sup_pct <= max_ins_sup,
                    "value": ins_sup_pct,
                    "max": max_ins_sup,
                    "count": ins_net_cnt,
                })
                min_lp = float(self.tw_cfg.get("min_lp_locked_pct", 50.0))
                lp_pct = rc.get("lp_locked_pct")
                _labels = " ".join(str(x).upper() for x in ((top_pair or {}).get("labels") or []))
                _concentrated = str((top_pair or {}).get("dexId") or "").lower() in ("orca", "meteora") or any(k in _labels for k in ("CLMM", "DLMM", "WHIRLPOOL", "DYN"))
                if not _concentrated:
                    effective_lp = lp_pct
                    _share = rc.get("main_market_share_pct")
                    _mkt = rc.get("market_lp_locked_pct")
                    if _mkt is not None and (_share is None or float(_share) >= 50.0):
                        if effective_lp is None or float(_mkt) > float(effective_lp):
                            effective_lp = _mkt
                    lp_check: Dict[str, Any] = {"check": "rugcheck_lp_locked", "min": min_lp, "lp_source": rc.get("lp_locked_source") or "rugcheck"}
                    if (effective_lp is None or float(effective_lp) < min_lp) and rc.get("lp_mint"):
                        try:
                            if callable(lp_rpc_burned_pct):
                                onchain = lp_rpc_burned_pct(rc["lp_mint"])
                            elif lp_rpc_burned_pct is not None:
                                onchain = lp_rpc_burned_pct
                            else:
                                onchain = feeds.check_lp_mint_burned_pct(rc["lp_mint"])
                        except Exception:
                            onchain = None
                        lp_check["rpc_burned_pct"] = onchain
                        if isinstance(onchain, (int, float)) and float(onchain) >= min_lp:
                            effective_lp = float(onchain)
                            lp_check["lp_source"] = "solana_rpc_lp_burn"
                    lp_check["value"] = effective_lp
                    lp_check["ok"] = effective_lp is not None and float(effective_lp) >= min_lp
                    checks.append(lp_check)

        # Optional (post-10-spec) entry checks are bypassed unless their toggle is ON; core safety checks always count.
        optional_map = {
            "rugcheck_insiders": "use_meme_max_insiders_filter",
            "rugcheck_insider_networks": "use_meme_max_insiders_filter",
            "rugcheck_top1_pct": "use_meme_max_top1_filter",
            "pool_age_min": "use_meme_pool_age_filter",
            "max_5m_chase_exceeded": "use_meme_max_chase_filter",
            "rugcheck_no_danger": "use_rugcheck_no_danger",
            "token2022_allowlist_extensions": "use_token2022_extension_filter",
        }
        for c in checks:
            tog = optional_map.get(c["check"])
            if tog and not opt_filter(self.settings, tog):
                c["optional_disabled"] = True
        failed = [c for c in checks if not c["ok"] and not c.get("optional_disabled")]
        if failed:
            return self._record("meme", clean_expected, "BLOCK", failed[0]["check"], {"mint": mint, "checks": checks, "rugcheck": rc})
        return self._record(
            "meme", clean_expected, "PASS", None,
            {"mint": mint, "pool": pool_addr, "decimals": decimals, "liquidity_usd": round(liq_usd, 2), "age_min": round(age_min, 1), "checks": checks, "rugcheck": rc},
        )

    def _record(self, profile: str, symbol: str, decision: str, failed_field: Optional[str], evidence: Dict[str, Any]) -> Dict[str, Any]:
        self.db.log_event("verifier", decision, f"[{profile}] {symbol} -> {decision}" + (f" ({failed_field})" if failed_field else ""), level="INFO" if decision == "PASS" else "WARN", symbol=symbol)
        self.db.heartbeat("verifier", "OK", f"Last: {symbol}={decision}")
        return {"profile": profile, "symbol": symbol, "decision": decision, "failed_field": failed_field, "evidence": evidence}
