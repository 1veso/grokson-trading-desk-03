# quote.py
# paper execution model. a read-only Jupiter quote GET for the exact size, fetched AFTER the decision.
# the quote already includes AMM fees, spread across the route and price impact, so those are NOT
# added again. on top of it, once: an execution-delay haircut (PAPER_DELAY_HAIRCUT_BPS) and a flat
# network fee (PAPER_NETWORK_FEE_USD). USDC is the numeraire: a SOL-paired token pays the SOL->USDC leg too,
# which is conservative. no swap endpoint, no transaction, no wallet is ever touched here.
import time
import settings
from util import SourceError, get_json, raw_int

USDC_DECIMALS = 6


def _get(input_mint, output_mint, amount_raw: int) -> dict:
    t0 = time.time()
    d = get_json(settings.get("QUOTE_URL"), "QUOTE_TIMEOUT_SEC", params={
        "inputMint": input_mint, "outputMint": output_mint, "amount": str(int(amount_raw)),
        "slippageBps": settings.get("QUOTE_SLIPPAGE_BPS"), "swapMode": "ExactIn"})
    if not isinstance(d, dict) or d.get("error"):
        raise SourceError(f"quote: {str((d or {}).get('error'))[:160]}")
    if d.get("inputMint") != input_mint or d.get("outputMint") != output_mint:
        raise SourceError("quote: mint mismatch")
    if raw_int(d.get("inAmount")) != int(amount_raw):
        raise SourceError("quote: inAmount mismatch")
    out = raw_int(d.get("outAmount"))
    if not out:
        raise SourceError("quote: no outAmount")
    return {"in_raw": int(amount_raw), "out_raw": out, "fetched_at": t0, "slot": d.get("contextSlot"),
            "price_impact_pct": d.get("priceImpactPct"),
            "route": [((r.get("swapInfo") or {}).get("label"), (r.get("swapInfo") or {}).get("ammKey"))
                      for r in d.get("routePlan") or []]}


def assumptions():
    return {"method": "jupiter_quote_v1+delay_haircut+network_fee",
            "quote_includes": ["amm_fees", "route_spread", "price_impact"],
            "delay_haircut_bps": settings.get("PAPER_DELAY_HAIRCUT_BPS"),
            "network_fee_usd": settings.get("PAPER_NETWORK_FEE_USD"),
            "slippage_bps_param": settings.get("QUOTE_SLIPPAGE_BPS"), "numeraire": "USDC"}


def buy(mint: str, usd: float) -> dict:
    """USDC -> token for the ticket. qty is reduced by the delay haircut; the fee adds to cost."""
    qt = _get(settings.USDC, mint, round(usd * 10 ** USDC_DECIMALS))
    hair = settings.get("PAPER_DELAY_HAIRCUT_BPS") / 1e4
    qty = int(qt["out_raw"] * (1 - hair))
    if qty <= 0:
        raise SourceError("quote: zero qty after haircut")
    return {"qty_raw": qty, "cost_usd": usd + settings.get("PAPER_NETWORK_FEE_USD"), "quote": qt,
            "assumptions": assumptions()}


def sell(mint: str, qty_raw: int) -> dict:
    """token -> USDC for the exact qty. proceeds after haircut and fee; may be <= 0 for dust."""
    qt = _get(mint, settings.USDC, qty_raw)
    hair = settings.get("PAPER_DELAY_HAIRCUT_BPS") / 1e4
    usd = qt["out_raw"] / 10 ** USDC_DECIMALS * (1 - hair) - settings.get("PAPER_NETWORK_FEE_USD")
    return {"usd": max(usd, 0.0), "quote": qt, "assumptions": assumptions()}


def fresh(qt: dict, decided_at: float) -> str | None:
    """a quote is usable only if fetched after the decision and still young."""
    if qt["fetched_at"] < decided_at:
        return "quote predates decision"
    if time.time() - qt["fetched_at"] > settings.get("QUOTE_MAX_AGE_SEC"):
        return "quote too old"
    return None
