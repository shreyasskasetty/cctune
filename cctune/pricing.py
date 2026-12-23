"""API list prices (USD per million tokens), to value subscription usage.

Source: https://platform.claude.com/docs/en/about-claude/pricing (checked 2026-12-23).
Cache writes: 5-minute TTL = 1.25x input, 1-hour TTL = 2x input.
Override or add models with "prices" in ~/.cctune/config.json, e.g.
  {"prices": {"claude-opus-5-6": {"input": 4, "output": 20, "cache_read": 0.2}}}
"""

import re
from functools import lru_cache

from . import config

# model -> (input, output, cache_read). Newest of each family first: unknown models use that one.
_PRICES = {
    "claude-fable-5-2": (8.0, 40.0, 0.20),
    "claude-fable-5-1": (10.0, 50.0, 0.25),
    "claude-fable-5": (10.0, 50.0, 1.00),
    "claude-mythos-5-2": (8.0, 40.0, 0.20),
    "claude-mythos-5-1": (10.0, 50.0, 0.25),
    "claude-mythos-5": (10.0, 50.0, 1.00),
    "claude-opus-5-6": (4.0, 20.0, 0.20),
    "claude-opus-5-5": (4.0, 20.0, 0.20),
    "claude-opus-5": (5.0, 25.0, 0.50),
    "claude-opus-4-8": (5.0, 25.0, 0.50),
    "claude-opus-4-7": (5.0, 25.0, 0.50),
    "claude-opus-4-6": (5.0, 25.0, 0.50),
    "claude-opus-4-5": (5.0, 25.0, 0.50),
    "claude-opus-4-1": (15.0, 75.0, 1.50),
    "claude-opus-4": (15.0, 75.0, 1.50),
    "claude-sonnet-5-6": (2.0, 10.0, 0.10),
    "claude-sonnet-5-5": (2.0, 10.0, 0.10),
    "claude-sonnet-5": (2.0, 10.0, 0.20),
    "claude-sonnet-4-6": (3.0, 15.0, 0.30),
    "claude-sonnet-4-5": (3.0, 15.0, 0.30),
    "claude-sonnet-4": (3.0, 15.0, 0.30),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
    "claude-haiku-4-5": (1.0, 5.0, 0.10),
}
FAST_MULT = {"claude-opus-5-6": 2.0, "claude-opus-5-5": 2.0, "claude-opus-5": 2.0,
             "claude-fable-5-2": 2.0, "claude-mythos-5-2": 2.0}
WEB_SEARCH_USD = 0.01
_SUFFIX = r"(?:-\d{8}.*|-latest|-v\d.*|[\[@:].*)?"  # date, [1m], @date, provider version


@lru_cache(maxsize=None)
def _match(model, keys):
    model = re.sub(r"^.*?(?=claude-)", "", model or "")  # us.anthropic.claude-... -> claude-...
    for k in keys:
        if re.fullmatch(re.escape(k) + _SUFFIX, model):
            return k
    return None


def rates(model):
    """({input, output, cache_read}, matched id). The id is None when the price is a guess."""
    model = (model or "").lower()
    over = config.load().get("prices") or {}
    k = _match(model, tuple(over))
    if k:
        v = over[k]
        return {"input": v["input"], "output": v["output"], "cache_read": v.get("cache_read", v["input"] * 0.1)}, k
    k = _match(model, tuple(_PRICES))
    guess = k or next((p for p in _PRICES if p.split("-")[1] in model), "claude-opus-5-6")
    i, o, cr = _PRICES[guess]
    return {"input": i, "output": o, "cache_read": cr}, k


def price_turn(model, usage):
    """Price one API response.

    Returns (usd by token kind, usd per cache-written token, usd per cache-read token).
    Web searches are counted under "input".
    """
    r, known = rates(model)
    n = lambda k: usage.get(k) or 0
    inp, out, cr, cw = (n("input_tokens"), n("output_tokens"), n("cache_read_input_tokens"),
                        n("cache_creation_input_tokens"))
    cc = usage.get("cache_creation") or {}
    w1h = min(cw, cc.get("ephemeral_1h_input_tokens") or 0)
    w5m = cw - w1h  # no breakdown: treat as 5-minute writes
    ri, ro, rcr = r["input"], r["output"], r["cache_read"]
    if known == "claude-haiku-5-5" and inp + cr + cw > 100_000:  # long-prompt tier
        ri, ro, rcr = 0.50, 2.50, 0.05
    m = FAST_MULT.get(known, 1.0) if usage.get("speed") == "fast" else 1.0
    if usage.get("inference_geo") == "us":
        m *= 1.1
    if usage.get("service_tier") == "batch":
        m *= 0.5
    m /= 1e6
    write = (w5m * 1.25 + w1h * 2.0) * ri * m
    searches = (usage.get("server_tool_use") or {}).get("web_search_requests") or 0
    return ({"input": inp * ri * m + searches * WEB_SEARCH_USD, "cache_write": write,
             "cache_read": cr * rcr * m, "output": out * ro * m},
            write / cw if cw else ri * m, rcr * m)
