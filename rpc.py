# rpc.py
# reads wallets and the mint straight from Solana. raw integer amounts only, explicit commitment,
# every read keeps its context slot so a snapshot can be audited.
import requests
import config, settings
import time
from urllib.parse import urlsplit
import util
from util import SourceError, HTTPStatusError, RateLimited, redact, raw_int, timeout, BASE58

COMMIT = lambda: settings.get("RPC_COMMITMENT")


class StaleRead(SourceError):
    """the node answered from a slot older than one we already used."""


def call(method: str, params: list):
    if (until := util.host_backoff(str(config.RPC_URL))):
        raise RateLimited(f"rpc {method}: rate limited, not calling again before {util.fmt(until)}", until)
    try:
        r = requests.post(config.RPC_URL, timeout=timeout("RPC_TIMEOUT_SEC"),
                          json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
    except requests.RequestException as e:
        raise SourceError(redact(f"rpc {method}: {type(e).__name__}: {e}")) from None
    if r.status_code == 429:
        until = time.time() + util.retry_after_sec(r.headers)
        util._backoff[urlsplit(str(config.RPC_URL)).hostname] = until
        raise RateLimited(f"rpc {method}: HTTP 429; retry after {util.fmt(until)}", until)
    if r.status_code != 200:
        raise HTTPStatusError(redact(f"rpc {method}: HTTP {r.status_code}"), r.status_code)
    try:
        d = r.json()
    except ValueError:
        raise SourceError(f"rpc {method}: non-JSON") from None
    if "error" in d:
        msg = redact((d["error"] or {}).get("message"))
        if "context slot" in str(msg).lower():
            raise StaleRead(f"rpc {method}: {msg}")
        raise SourceError(f"rpc {method}: {msg}")
    if "result" not in d:
        raise SourceError(f"rpc {method}: no result")
    return d["result"]


def _cfg(min_slot=None, **extra):
    c = {"commitment": COMMIT(), **extra}
    if min_slot:
        c["minContextSlot"] = int(min_slot)
    return c


def slot() -> int:
    return int(call("getSlot", [_cfg()]))


def mint_info(mint: str) -> dict:
    """the mint account itself is the authority on program, decimals, supply, authorities, extensions."""
    if not BASE58.match(mint or ""):
        raise ValueError("not a base58 address")
    res = call("getAccountInfo", [mint, _cfg(encoding="jsonParsed")])
    v = res.get("value")
    out = {"slot": res["context"]["slot"], "exists": v is not None}
    if v is None:
        return out
    parsed = (v.get("data") or {}).get("parsed") if isinstance(v.get("data"), dict) else None
    info = (parsed or {}).get("info") or {}
    out.update({
        "program": v.get("owner"),
        "type": (parsed or {}).get("type"),
        "decimals": info.get("decimals") if isinstance(info.get("decimals"), int) else None,
        "supply_raw": raw_int(info.get("supply")),
        "initialized": info.get("isInitialized"),
        "has_mint_authority_field": "mintAuthority" in info,
        "has_freeze_authority_field": "freezeAuthority" in info,
        "mint_authority": info.get("mintAuthority"),
        "freeze_authority": info.get("freezeAuthority"),
        "extensions": [e.get("extension") for e in (info.get("extensions") or [])],
        "extension_state": info.get("extensions") or [],
    })
    return out


def _acct_amount(acc, mint, owner):
    """raw amount in one token account if it is still this owner's account for this mint, else 0."""
    if acc is None:
        return 0  # closed account: nothing in it
    data = acc.get("data")
    if not isinstance(data, dict):
        raise SourceError("account not jsonParsed")
    info = (data.get("parsed") or {}).get("info") or {}
    if info.get("mint") != mint or info.get("owner") != owner:
        return 0  # account re-assigned or not this mint: not this owner's tokens anymore
    amt = raw_int(((info.get("tokenAmount") or {}).get("amount")))
    if amt is None:
        raise SourceError("token account without raw amount")
    return amt


def owner_accounts(owner: str, mint: str, min_slot=None) -> dict:
    """every token account this owner holds for this mint (both token programs), summed in raw units."""
    res = call("getTokenAccountsByOwner", [owner, {"mint": mint}, _cfg(min_slot, encoding="jsonParsed")])
    accts, total = [], 0
    for a in res["value"]:
        amt = _acct_amount(a["account"], mint, owner)
        accts.append(a["pubkey"])
        total += amt
    return {"slot": res["context"]["slot"], "raw": total, "accounts": sorted(accts)}


def multiple(accounts: list[str], min_slot=None) -> dict:
    """one getMultipleAccounts per 100 accounts. returns {slot, values{acct: raw account or None}}."""
    out, slots = {}, []
    for i in range(0, len(accounts), 100):
        chunk = accounts[i:i + 100]
        res = call("getMultipleAccounts", [chunk, _cfg(min_slot, encoding="jsonParsed")])
        slots.append(res["context"]["slot"])
        out.update(dict(zip(chunk, res["value"])))
    return {"slot": min(slots) if slots else None, "max_slot": max(slots) if slots else None, "values": out}


def owner_sum(values: dict, accounts: list[str], mint: str, owner: str) -> int:
    return sum(_acct_amount(values.get(a), mint, owner) for a in accounts)


def snapshot(mint: str, creator: str, owners: list[str], mi: dict) -> dict:
    """the wallets at the moment of entry. separate calls are not atomic, so every read keeps its slot
    and the whole set must fall inside MAX_SLOT_SKEW, at or after the mint read."""
    supply = mi["supply_raw"]
    reads = {"dev": owner_accounts(creator, mint, min_slot=mi["slot"])}
    cohort = {}
    for o in owners:
        r = owner_accounts(o, mint, min_slot=mi["slot"])
        cohort[o] = {"raw0": str(r["raw"]), "accounts": r["accounts"], "slot": r["slot"]}
        reads[o] = r
    slots = [r["slot"] for r in reads.values()] + [mi["slot"]]
    if max(slots) - min(slots) > settings.get("MAX_SLOT_SKEW"):
        raise SourceError(f"snapshot reads span {max(slots) - min(slots)} slots > MAX_SLOT_SKEW")
    dev0 = reads["dev"]["raw"]
    return {"creator": creator, "dev0_raw": dev0, "dev_accounts": reads["dev"]["accounts"],
            "dev0_pct": dev0 * 100 / supply, "cohort": cohort,
            "cohort0_sum": sum(int(v["raw0"]) for v in cohort.values()),
            "supply_raw": supply, "slot_min": min(slots), "slot_max": max(slots), "commitment": COMMIT()}
