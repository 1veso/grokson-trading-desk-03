# facts.py
# the door. one rugcheck report, one dexscreener read and the mint account per token, validated,
# then plain comparisons. a missing or malformed field is a kill, never a pass.
import time
import settings
from config import ENTRY, TICKET_USD
from util import BASE58, SourceError, HTTPStatusError, get_json, num, raw_int

RC = "https://api.rugcheck.xyz/v1/tokens"
DS = "https://api.dexscreener.com/tokens/v1/solana"


class ReportUnavailable(SourceError):
    """rugcheck answered but could not generate a report for THIS mint (HTTP 400 'unable to generate report').
    the provider is up; the token gets no report, so it fails the door (fail closed) and is retried later.
    observed 2 Nov 2026 for BONK and JUP while USDC returned 200; at 20:25-20:26 CET the same day BONK and JUP returned
    200 (proposals/free_probe.txt), so the refusal is intermittent per token. the CAUSE is not established: rugcheck's body
    says only "unable to generate report"; an earlier note blaming token size was a guess, withdrawn.
    the redacted response body is kept on the exception (.body) and in its message."""
    http_status = 400

    def __init__(self, msg, body=""):
        super().__init__(msg)
        self.body = body


def token(mint: str) -> dict:
    """rugcheck report -> validated facts. unknowns stay None; door() treats None as a fail."""
    try:
        d = get_json(f"{RC}/{mint}/report", "RUGCHECK_TIMEOUT_SEC")
    except HTTPStatusError as e:
        if e.http_status == 400 and "unable to generate report" in (e.body or ""):
            body = " ".join(str(e.body or "").split())[:200]
            raise ReportUnavailable(f"rugcheck: no report for {mint[:8]} (HTTP 400, body: {body})", body=body) from None
        raise
    if not isinstance(d, dict):
        raise SourceError("rugcheck: not an object")
    known = d.get("knownAccounts") if isinstance(d.get("knownAccounts"), dict) else {}
    markets = d.get("markets") if isinstance(d.get("markets"), list) else []
    lockers = d.get("lockers") if isinstance(d.get("lockers"), dict) else {}
    excluded = set()
    for addr, tag in known.items():
        if str((tag or {}).get("type", "")).upper() in ("AMM", "LOCKER"):
            excluded.add(addr)
    for m in markets:
        for k in ("pubkey", "liquidityA", "liquidityB"):
            if isinstance(m.get(k), str):
                excluded.add(m[k])
        for k in ("liquidityAAccount", "liquidityBAccount"):   # pool vaults: exclude their owner
            if isinstance(m.get(k), dict) and isinstance(m[k].get("owner"), str):
                excluded.add(m[k]["owner"])
    for lk, lv in lockers.items():
        excluded.add(lk)
        for k in ("tokenAccount", "owner"):
            if isinstance(lv, dict) and lv.get(k):
                excluded.add(lv[k])

    tok = d.get("token") if isinstance(d.get("token"), dict) else {}
    decimals = tok.get("decimals") if isinstance(tok.get("decimals"), int) else None
    raw_holders = d.get("topHolders")
    holders_ok = isinstance(raw_holders, list) and len(raw_holders) > 0
    owners, insider_flags, malformed = {}, [], 0
    for h in raw_holders if isinstance(raw_holders, list) else []:
        a, o, amt = h.get("address"), h.get("owner"), raw_int(h.get("amount"))
        if not (isinstance(a, str) and isinstance(o, str) and BASE58.match(a) and BASE58.match(o)) \
                or amt is None or h.get("decimals") != decimals:
            malformed += 1
            continue
        if a in excluded or o in excluded:
            continue
        owners[o] = owners.get(o, 0) + amt          # aggregate by owner, same mint
        insider_flags.append(h.get("insider") if isinstance(h.get("insider"), bool) else None)
    risks = d.get("risks") if isinstance(d.get("risks"), list) else None
    tf = d.get("transferFee") if isinstance(d.get("transferFee"), dict) else None
    gid = d.get("graphInsidersDetected")
    return {
        "mint": mint,
        "report_mint": d.get("mint"),
        "symbol": (d.get("tokenMeta") or {}).get("symbol") if isinstance(d.get("tokenMeta"), dict) else None,
        "token_program": d.get("tokenProgram"),
        "creator": d.get("creator") if isinstance(d.get("creator"), str) and BASE58.match(d.get("creator")) else None,
        "rugged": d.get("rugged") if isinstance(d.get("rugged"), bool) else None,
        "risk_score": num(d.get("score_normalised")),
        "danger": [x.get("name") for x in risks if x.get("level") == "danger"] if risks is not None else None,
        "warn": [x.get("name") for x in risks if x.get("level") == "warn"] if risks is not None else None,
        "transfer_fee_pct": num(tf.get("pct")) if tf else None,
        "decimals": decimals,
        "holders_ok": holders_ok and malformed == 0,
        "holders_malformed": malformed,
        "holder_owners": owners,                       # {owner: raw}, pools/lockers removed
        "total_holders": d.get("totalHolders") if isinstance(d.get("totalHolders"), int) else None,
        "insider_flags": insider_flags,
        "graph_insiders": gid if isinstance(gid, int) and not isinstance(gid, bool) else None,
        "markets": {m.get("pubkey"): m for m in markets if isinstance(m, dict) and m.get("pubkey")},
    }


def _pair(p: dict, mint: str) -> dict | None:
    """one dexscreener pair, validated. anything malformed is dropped, never zero-filled."""
    if not isinstance(p, dict) or p.get("chainId") != "solana":
        return None
    if (p.get("baseToken") or {}).get("address") != mint:
        return None
    addr = p.get("pairAddress")
    price, liq = num(p.get("priceUsd")), num((p.get("liquidity") or {}).get("usd"))
    if not (isinstance(addr, str) and BASE58.match(addr)) or price is None or price <= 0 or liq is None or liq < 0:
        return None
    h1 = ((p.get("txns") or {}).get("h1")) or {}
    born = p.get("pairCreatedAt")
    return {
        "pair": addr, "dex": p.get("dexId"), "quote": (p.get("quoteToken") or {}).get("address"),
        "symbol": (p.get("baseToken") or {}).get("symbol"), "price": price, "liq_usd": liq,
        "created_ms": born if isinstance(born, int) and not isinstance(born, bool) else None,
        "buys_1h": h1.get("buys") if isinstance(h1.get("buys"), int) else None,
        "sells_1h": h1.get("sells") if isinstance(h1.get("sells"), int) else None,
    }


def pools_batch(mints: list[str]) -> dict:
    """{mint: [valid pairs]} for up to 30 mints per request. raises SourceError on any failure."""
    out = {m: [] for m in mints}
    for i in range(0, len(mints), 30):
        chunk = mints[i:i + 30]
        data = get_json(f"{DS}/{','.join(chunk)}", "DEXSCREENER_TIMEOUT_SEC")
        pairs = data if isinstance(data, list) else (data.get("pairs") if isinstance(data, dict) else None)
        if not isinstance(pairs, list):
            raise SourceError("dexscreener: unexpected shape")
        for p in pairs:
            base = (p.get("baseToken") or {}).get("address") if isinstance(p, dict) else None
            if base in out and (v := _pair(p, base)):
                out[base].append(v)
    return out


def pools(mint: str) -> list[dict]:
    return pools_batch([mint])[mint]


def pool(mint: str) -> dict | None:
    """deepest valid pool, article semantics. used only at entry to choose the pin."""
    ps = pools(mint)
    return pick(ps)


def pick(ps):
    allowed = set(settings.get("ALLOWED_QUOTE_TOKENS"))
    ps = [p for p in ps if p["quote"] in allowed]
    return max(ps, key=lambda p: (p["liq_usd"], p["pair"])) if ps else None


def mint_check(mint: str, mi: dict) -> str | None:
    """is this a supported Solana mint, with valid units, known authorities and known extensions."""
    if not mi.get("exists"):                                         return "not_found_on_chain"
    if mi.get("program") not in (settings.TOKEN_PROGRAM, settings.TOKEN_2022_PROGRAM):
        return "not_a_token_mint"
    if mi.get("type") != "mint":                                     return "not_a_token_mint"
    if mi.get("initialized") is not True:                            return "mint_not_initialized"
    if mi.get("decimals") is None or not 0 <= mi["decimals"] <= 18:  return "invalid_decimals"
    if not mi.get("supply_raw"):                                     return "invalid_supply"
    if not mi.get("has_mint_authority_field"):                       return "mint_authority_unknown"
    if not mi.get("has_freeze_authority_field"):                     return "freeze_authority_unknown"
    if mi["program"] == settings.TOKEN_2022_PROGRAM:
        allowed = set(settings.get("TOKEN2022_ALLOWED_EXTENSIONS"))
        bad = [e for e in mi.get("extensions") or [] if e not in allowed]
        if bad:
            return "unsupported_extension:" + bad[0]
    elif mi.get("extensions"):
        return "unsupported_extension:" + mi["extensions"][0]
    return None


def top10(t: dict, supply_raw: int):
    owners = sorted(t["holder_owners"].items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    return owners, (sum(v for _, v in owners) * 100 / supply_raw if supply_raw else None)


def door(t: dict, ps: list[dict], mi: dict, dev_raw: int | None, now_ms=None) -> tuple[str | None, dict]:
    """first failure wins and gets logged. returns (reason, evidence). evidence includes the pinned pool."""
    ev = {}
    if t.get("report_mint") != t["mint"]:                          return "report_mint_mismatch", ev
    if (k := mint_check(t["mint"], mi)):                           return k, ev
    if t.get("token_program") != mi["program"]:                    return "token_program_mismatch", ev
    if t.get("decimals") != mi["decimals"]:                        return "decimals_mismatch", ev
    if t["risk_score"] is None:                                    return "no_report", ev
    if t["rugged"] is None:                                        return "rugged_unknown", ev
    if t["rugged"]:                                                return "already_rugged", ev
    if mi["mint_authority"]:                                       return "mint_open", ev
    if mi["freeze_authority"]:                                     return "freeze_open", ev
    if t["transfer_fee_pct"] is None and mi["program"] == settings.TOKEN_PROGRAM:
        pass  # classic SPL tokens cannot carry a transfer fee
    elif t["transfer_fee_pct"] is None or t["transfer_fee_pct"] > 0:
        return "transfer_fee", ev
    if t["danger"] is None:                                        return "risks_unknown", ev
    if t["danger"]:                                                return "danger:" + str(t["danger"][0]), ev
    if t["risk_score"] > ENTRY["max_risk_score"]:                  return "risk_score", ev
    pin = pick(ps)
    if not pin:                                                    return "no_pool", ev
    ev["pool"] = pin
    mk = t["markets"].get(pin["pair"])
    if not mk:                                                     return "lp_evidence_unmatched", ev
    lp_pct = num((mk.get("lp") or {}).get("lpLockedPct"))
    ev["lp_locked_pct"] = lp_pct
    if lp_pct is None:                                             return "lp_lock_unknown", ev
    if lp_pct < ENTRY["min_lp_locked_pct"]:                        return "lp_unlocked", ev
    if not t["holders_ok"]:                                        return "holders_unknown", ev
    owners, pct = top10(t, mi["supply_raw"])
    complete = t["total_holders"] is not None and t["total_holders"] <= len(t["holder_owners"])
    if len(owners) < settings.get("MIN_COHORT_OWNERS") and not complete:
        return "holder_coverage_insufficient", ev
    ev["top10_owners"], ev["top10_pct"] = [o for o, _ in owners], pct
    if pct is None or pct > ENTRY["max_top10_pct"]:                return "top10_heavy", ev
    if not t["creator"]:                                           return "no_creator", ev
    if dev_raw is None:                                            return "dev_balance_unknown", ev
    ev["dev_pct"] = dev_raw * 100 / mi["supply_raw"]
    if ev["dev_pct"] > ENTRY["max_dev_pct"]:                       return "dev_holds", ev
    if t["graph_insiders"] is None or any(f is None for f in t["insider_flags"]):
        return "insiders_unknown", ev
    ins = sum(1 for f in t["insider_flags"] if f) + t["graph_insiders"]
    ev["insiders"] = ins
    if ins > ENTRY["max_insiders"]:                                return "insiders", ev
    if pin["liq_usd"] < ENTRY["min_liquidity_usd"]:                return "thin_pool", ev
    if TICKET_USD / pin["liq_usd"] > ENTRY["max_ticket_share"]:    return "ticket_too_big", ev
    now_ms = now_ms or time.time() * 1000
    if pin["created_ms"] is None:                                  return "age_unknown", ev
    age_min = (now_ms - pin["created_ms"]) / 60000
    ev["age_min"] = age_min
    if age_min < ENTRY["min_age_min"]:                             return "too_fresh", ev
    if age_min > ENTRY["max_age_hours"] * 60:                      return "too_old", ev
    if pin["buys_1h"] is None or pin["sells_1h"] is None:          return "txns_unknown", ev
    if pin["buys_1h"] >= 20 and pin["sells_1h"] == 0:              return "nobody_can_sell", ev
    return None, ev
