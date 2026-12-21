# probe_free.py
# bounded, one-shot sample of the FREE screening adapters (rugcheck, dexscreener, rpc, jupiter quote) on a few
# real mints: USDC (control), BONK, JUP and up to 3 recently profiled Solana tokens from Dexscreener's public
# token-profiles feed. it runs the SAME adapter path a candidate uses (enter._fetch -> facts.door), records
# token-scope rows in source_checks, and keeps token coverage SEPARATE from provider health.
# no xAI, no wallet, no swap, no entry: the shared entry path is NOT called (book.guard / ask are never reached).
# rate-limit care: one request at a time, a pause between requests, stops on any 429. not a hunt for passing tokens.
import sys, time
import settings, srchealth, facts, rpc, quote, enter
from config import TICKET_USD
from util import get_json, redact, SourceError, RateLimited, BASE58

BONK = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
JUP = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"   # per jup.ag docs
FIXED = [("USDC", settings.USDC), ("BONK", BONK), ("JUP", JUP)]
PAUSE = 1.5
CTX = "probe_free"


def new_tokens(n=3):
    d = get_json("https://api.dexscreener.com/token-profiles/latest/v1", "DEXSCREENER_TIMEOUT_SEC")
    out = []
    for x in d if isinstance(d, list) else []:
        a = x.get("tokenAddress") if isinstance(x, dict) else None
        if x.get("chainId") == "solana" and isinstance(a, str) and a not in {m for _, m in FIXED} | {m for _, m in out}:
            out.append(("new", a))
        if len(out) >= n:
            break
    return out


def one(label, mint, L):
    row = {"label": label, "mint": mint}
    if not BASE58.match(mint):                 # same input check as enter.check: never sent to a provider
        row["door"] = "REJECTED: not_a_base58_address"
        L.append(row)
        return
    vals = {}
    for provider, fn in (("rugcheck", facts.token), ("dexscreener", facts.pools), ("rpc", rpc.mint_info)):
        v, why = enter._fetch(provider, fn, mint, CTX)
        row[provider] = "ok" if not why else why
        vals[provider] = v
        time.sleep(PAUSE)
        if why and "429" in why:
            raise RateLimited(why, time.time() + 60)
    try:
        q = quote.buy(mint, TICKET_USD) if mint != settings.USDC else quote._get(settings.USDC, settings.WSOL, 1_000_000)
        row["jupiter"] = "ok"
        srchealth.record("jupiter", True, scope="token", context=CTX, mint=mint)
    except SourceError as e:
        row["jupiter"] = redact(str(e))[:160]
        srchealth.record("jupiter", False, error=e, http_status=getattr(e, "http_status", None), scope="token",
                         context=CTX, mint=mint)
    time.sleep(PAUSE)
    t, ps, mi = vals["rugcheck"], vals["dexscreener"], vals["rpc"]
    if t is None or ps is None or mi is None:
        missing = [p for p in ("rugcheck", "dexscreener", "rpc") if vals[p] is None]
        row["door"] = f"REJECTED (fail closed): no usable {', '.join(missing)} data"
    else:
        k, ev = facts.door(t, ps, mi, None)      # dev balance not fetched in the probe: None -> door fails closed
        row["door"] = f"REJECTED: {k}" if k else "passed door (probe only; would still need the xAI research step)"
        row["symbol"] = (ev.get("pool") or {}).get("symbol") or t.get("symbol")
    L.append(row)


def main():
    t0 = time.time()
    L = []
    try:
        only = [a for a in sys.argv[1:]]
        toks = [x for x in FIXED if x[0] in only] if only else FIXED + new_tokens(3)
        time.sleep(PAUSE)
        for label, mint in toks:
            one(label, mint, L)
    except RateLimited as e:
        L.append({"label": "STOPPED", "mint": "-", "door": f"rate limited, sample stopped: {redact(e)}"})
    except SourceError as e:
        L.append({"label": "STOPPED", "mint": "-", "door": f"source error, sample stopped: {redact(e)}"})
    out = [f"free-adapter probe {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(t0))} "
           f"({len(L)} mints, {time.time() - t0:.0f}s, no xAI, read-only)"]
    for r in L:
        out.append(f"- {r['label']:5} {r['mint']}  {r.get('symbol') or ''}")
        for p in ("rugcheck", "dexscreener", "rpc", "jupiter"):
            if p in r:
                out.append(f"    {p:11} {r[p]}")
        out.append(f"    door        {r['door']}")
    st = srchealth.all_states()
    out.append("provider health after the probe (provider scope; a token-scope refusal is NOT an outage):")
    out += [f"    {p:11} {st[p]['label'] if 'label' in st[p] else st[p].get('state')}" for p in ("rpc", "rugcheck", "dexscreener", "jupiter")]
    print("\n".join(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
