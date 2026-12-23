"""User config at ~/.cctune/config.json (all keys optional)."""

import json
import os

HOME = os.environ.get("CCTUNE_HOME", os.path.expanduser("~/.cctune"))
CONFIG_PATH = os.path.join(HOME, "config.json")
PROJECTS_ROOT = os.environ.get("CCTUNE_PROJECTS", os.path.expanduser("~/.claude/projects"))

DEFAULTS = {
    # Relative price of each token kind, input = 1.0. Defaults match the usual
    # Anthropic ratios (5m cache write 1.25x, cache read 0.1x, output 5x).
    # Relative weights used only for the waste heuristics (dollars come from pricing.py).
    # Calibrated to Opus 5.5 with Claude Code's 1-hour cache writes.
    "weights": {"input": 1.0, "cache_write": 2.0, "cache_read": 0.05, "output": 5.0},
    # Your plan, for "API value vs what you pay": e.g. {"name": "Max", "usd_per_month": 100}
    "subscription": None,
    # Live hook mode: off | shadow (log only) | advise (inject hints) | enforce (deny once)
    "mode": "shadow",
    "large_read_lines": 400,
    "big_output_chars": 20000,
}


def load():
    cfg = json.loads(json.dumps(DEFAULTS))
    try:
        with open(CONFIG_PATH) as f:
            user = json.load(f)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    except (OSError, ValueError):
        pass
    return cfg


def save(cfg):
    os.makedirs(HOME, exist_ok=True)
    with open(CONFIG_PATH, "w") as f:
        json.dump(cfg, f, indent=2)


def weights():
    return load()["weights"]
