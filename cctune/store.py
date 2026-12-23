"""Scan all sessions with an mtime-keyed cache so re-scans are cheap."""

import hashlib
import json
import os
import time

from . import config
from .analyze import analyze_session
from .parse import parse_session, session_files

CACHE_DIR = os.path.join(config.HOME, "cache")
CACHE_VERSION = 5


def _sig(files):
    parts = [str(CACHE_VERSION), json.dumps(config.weights(), sort_keys=True)]
    for f in files:
        try:
            st = os.stat(f)
            parts.append(f"{f}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            pass
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


def load_session(main_path):
    os.makedirs(CACHE_DIR, exist_ok=True)
    sid = os.path.basename(main_path)[:-6]
    sig = _sig(session_files(main_path))
    cp = os.path.join(CACHE_DIR, sid + ".json")
    try:
        with open(cp) as f:
            cached = json.load(f)
        if cached.get("sig") == sig:
            return cached["detail"]
    except (OSError, ValueError):
        pass
    sid, agents = parse_session(main_path)
    if not any(a["turns"] for a in agents):
        detail = None
    else:
        _, detail = analyze_session(sid, agents, os.path.basename(os.path.dirname(main_path)))
    tmp = cp + ".tmp"
    with open(tmp, "w") as f:
        json.dump({"sig": sig, "detail": detail}, f)
    os.replace(tmp, cp)
    return detail


def scan(root=None, since_days=None):
    root = root or config.PROJECTS_ROOT
    out = []
    cutoff = time.time() - since_days * 86400 if since_days else 0
    if not os.path.isdir(root):
        return out
    for proj in sorted(os.listdir(root)):
        pdir = os.path.join(root, proj)
        if not os.path.isdir(pdir):
            continue
        for fn in os.listdir(pdir):
            if not fn.endswith(".jsonl"):
                continue
            p = os.path.join(pdir, fn)
            try:
                mtime = os.path.getmtime(p)
            except OSError:
                continue
            if mtime < cutoff:
                continue
            d = load_session(p)
            if d:
                d["summary"]["live"] = time.time() - max(os.path.getmtime(f) for f in session_files(p)
                                                         if os.path.exists(f)) < 300
                out.append(d)
    out.sort(key=lambda d: d["summary"]["start"] or "", reverse=True)
    return out


def interventions(limit=500):
    p = os.path.join(config.HOME, "interventions.jsonl")
    rows = []
    try:
        with open(p) as f:
            lines = f.readlines()[-limit:]
        for line in lines:
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    return rows[::-1]


def usage_samples(limit=20000):
    """Plan-limit samples written by the cctune status line."""
    p = os.path.join(config.HOME, "usage.jsonl")
    rows = []
    try:
        with open(p) as f:
            lines = f.readlines()[-limit:]
        for line in lines:
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    return rows
