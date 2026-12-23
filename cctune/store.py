"""Scan all sessions with an mtime-keyed cache so re-scans are cheap."""

import glob
import hashlib
import json
import os
import threading
import time

from . import config
from .analyze import analyze_session
from .parse import parse_session, session_files

CACHE_DIR = os.path.join(config.HOME, "cache")
CACHE_VERSION = 12


def _sig(files, skip):
    parts = [str(CACHE_VERSION), json.dumps(config.load().get("prices") or {}, sort_keys=True), *sorted(skip)]
    for f in files:
        try:
            st = os.stat(f)
            parts.append(f"{f}:{st.st_mtime_ns}:{st.st_size}")
        except OSError:
            pass
    return hashlib.sha1("|".join(parts).encode()).hexdigest()


def load_session(main_path, skip_ids=frozenset()):
    """Analyzed session, from cache if nothing changed. `skip_ids`: responses another session already counts."""
    os.makedirs(CACHE_DIR, exist_ok=True)
    sid = os.path.basename(main_path)[:-6]
    sig = _sig(session_files(main_path), skip_ids)
    cp = os.path.join(CACHE_DIR, sid + (".dedup" if skip_ids else "") + ".json")
    try:
        with open(cp) as f:
            cached = json.load(f)
        if cached.get("sig") == sig:
            return cached["detail"]
    except (OSError, ValueError):
        pass
    sid, agents = parse_session(main_path, skip_ids)
    detail = None
    if any(a["turns"] for a in agents):
        _, detail = analyze_session(sid, agents, os.path.basename(os.path.dirname(main_path)))
    tmp = f"{cp}.{os.getpid()}.{threading.get_ident()}.tmp"
    with open(tmp, "w") as f:
        json.dump({"sig": sig, "detail": detail}, f)
    os.replace(tmp, cp)
    return detail


def scan(root=None, since_days=None):
    """All sessions, newest first. Continued sessions copy earlier responses; each is counted once."""
    root = root or config.PROJECTS_ROOT
    found = []
    for p in glob.glob(os.path.join(glob.escape(root), "*", "*.jsonl")):
        d = load_session(p)
        if d:
            found.append((_created(p), p, d))
    found.sort(key=lambda x: x[:2])
    seen, out = set(), []
    for _, p, d in found:  # oldest file first: it is the original
        ids = {t[0] for t in d["turn_log"]}
        dup = ids & seen
        seen |= ids
        if dup:
            d = load_session(p, frozenset(dup))
            if not d:
                continue
        try:
            newest = max(os.path.getmtime(f) for f in session_files(p) if os.path.exists(f))
        except ValueError:
            continue
        if since_days and newest < time.time() - since_days * 86400:
            continue
        d["summary"]["live"] = time.time() - newest < 300
        out.append(d)
    out.sort(key=lambda d: d["summary"]["start"] or "", reverse=True)
    return out


def _created(p):
    try:
        st = os.stat(p)
    except OSError:
        return 0
    return getattr(st, "st_birthtime", st.st_mtime)


def _read_rows(name, limit):
    rows = []
    try:
        with open(os.path.join(config.HOME, name)) as f:
            for line in f.readlines()[-limit:]:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
    except OSError:
        pass
    return rows


def interventions(limit=500):
    return _read_rows("interventions.jsonl", limit)[::-1]


def usage_samples(limit=20000):
    """Plan-limit samples written by the cctune status line."""
    return _read_rows("usage.jsonl", limit)


def marks():
    """Points in time where the user changed a workflow, oldest first."""
    return sorted(_read_rows("marks.jsonl", 1000), key=lambda m: m.get("t", 0))


def add_mark(note, workflow=None, t=None):
    os.makedirs(config.HOME, exist_ok=True)
    row = {"t": t or time.time(), "workflow": workflow, "note": note}
    with open(os.path.join(config.HOME, "marks.jsonl"), "a") as f:
        f.write(json.dumps(row) + "\n")
    return row
