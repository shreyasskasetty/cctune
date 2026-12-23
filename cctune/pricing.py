"""API list prices (USD per million tokens), to value subscription usage.

Source: Anthropic's published first-party rates (claude-api skill, cached
2026-11-03). Cache writes: 5-minute TTL = 1.25x input, 1-hour TTL = 2x input.
Override any entry with "prices" in ~/.cctune/config.json, e.g.
  {"prices": {"claude-opus-5-5": {"input": 4, "output": 20, "cache_read": 0.2}}}
"""

from . import config

# model-id prefix -> (input, output, cache_read)
_PRICES = [
    ("claude-fable-5-2", 8.0, 40.0, 0.20),
    ("claude-mythos-5-2", 8.0, 40.0, 0.20),
    ("claude-fable-5-1", 10.0, 50.0, 0.25),
    ("claude-mythos-5-1", 10.0, 50.0, 0.25),
    ("claude-fable-5", 10.0, 50.0, 1.00),
    ("claude-mythos-5", 10.0, 50.0, 1.00),
    ("claude-opus-5-5", 4.0, 20.0, 0.20),
    ("claude-opus-5", 5.0, 25.0, 0.50),
    ("claude-opus-4", 5.0, 25.0, 0.50),
    ("claude-sonnet-5-5", 2.0, 10.0, 0.10),
    ("claude-sonnet-5", 2.0, 10.0, 0.20),
    ("claude-sonnet-4", 3.0, 15.0, 0.30),
    ("claude-haiku-5-5", 0.10, 0.50, 0.01),
    ("claude-haiku-4", 1.0, 5.0, 0.10),
]
FAST_MULT = {"claude-opus-5-5": 2.0, "claude-fable-5-2": 2.0, "claude-mythos-5-2": 2.0, "claude-opus-5": 2.0}
DEFAULT = "claude-opus-5-5"


def rates(model):
    model = (model or "").lower()
    over = config.load().get("prices") or {}
    for k, v in over.items():
        if model.startswith(k):
            return {"input": v["input"], "output": v["output"], "cache_read": v.get("cache_read", v["input"] * 0.1)}, k
    for prefix, i, o, cr in _PRICES:
        if model.startswith(prefix):
            return {"input": i, "output": o, "cache_read": cr}, prefix
    i, o, cr = next((p[1], p[2], p[3]) for p in _PRICES if p[0] == DEFAULT)
    return {"input": i, "output": o, "cache_read": cr}, None  # unknown model: priced as default


def turn_cost(model, usage, speed=None):
    """USD for one API response, split by token kind."""
    r, prefix = rates(model)
    inp = usage.get("input_tokens", 0) or 0
    out = usage.get("output_tokens", 0) or 0
    cr = usage.get("cache_read_input_tokens", 0) or 0
    cw = usage.get("cache_creation_input_tokens", 0) or 0
    cc = usage.get("cache_creation") or {}
    w1h = cc.get("ephemeral_1h_input_tokens") or 0
    w5m = cc.get("ephemeral_5m_input_tokens") or 0
    if w1h + w5m < cw:  # breakdown missing or partial: treat the rest as 5m writes
        w5m += cw - (w1h + w5m)
    ri, ro, rcr = r["input"], r["output"], r["cache_read"]
    if prefix == "claude-haiku-5-5" and inp + cr + cw > 100_000:  # long-prompt tier
        ri, ro, rcr = 0.50, 2.50, 0.05
    m = FAST_MULT.get(prefix, 1.0) if speed == "fast" else 1.0
    return {
        "input": inp * ri * m / 1e6,
        "cache_write": (w5m * 1.25 + w1h * 2.0) * ri * m / 1e6,
        "cache_read": cr * rcr * m / 1e6,
        "output": out * ro * m / 1e6,
    }
