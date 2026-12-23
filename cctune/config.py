"""User config at ~/.cctune/config.json (all keys optional)."""

import json
import os

HOME = os.environ.get("CCTUNE_HOME", os.path.expanduser("~/.cctune"))
CONFIG_PATH = os.path.join(HOME, "config.json")
PROJECTS_ROOT = os.environ.get("CCTUNE_PROJECTS", os.path.expanduser("~/.claude/projects"))

DEFAULTS = {
    # Your plan, for "API value vs what you pay": e.g. {"name": "Max", "usd_per_month": 100}
    "subscription": None,
    # Live hook mode: off | shadow (log only) | advise (hints; denies stale_resume once) | enforce (deny once)
    "mode": "shadow",
    "large_read_tokens": 6000,   # a whole-file read above this is flagged
    "big_output_tokens": 8000,   # same for other command output
    "resume_idle_minutes": 5,    # subagent caches expire after 5 minutes
    "resume_min_tokens": 80000,  # waking an idle subagent with less context than this is fine
}


_cached = (None, None)


def load():
    """Current config. Re-read only when the file changes: pricing calls this per API response."""
    global _cached
    try:
        st = os.stat(CONFIG_PATH)
        key = (CONFIG_PATH, st.st_mtime_ns, st.st_size)
    except OSError:
        key = (CONFIG_PATH, None, None)
    if _cached[0] != key:
        _cached = (key, _read())
    return json.loads(json.dumps(_cached[1]))


def _read():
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

