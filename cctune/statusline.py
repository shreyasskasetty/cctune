#!/usr/bin/env python3
"""Claude Code status line: shows plan limits and records them for the dashboard.

Claude Code pipes session JSON to this script on each update. For claude.ai
Pro/Max/Ultra subscribers it includes rate_limits.five_hour / seven_day
(used_percentage, resets_at). We append a sample to ~/.cctune/usage.jsonl when
a value changes (or every 5 minutes) and print a one-line summary.

If you already had a status line, its command is kept in config "wrapped_statusline":
it runs first, gets the same input, and its output is printed before ours.
Stdlib only; never raises.
"""

import json
import os
import subprocess
import sys
import time

HOME = os.environ.get("CCTUNE_HOME", os.path.expanduser("~/.cctune"))
SAMPLES = os.path.join(HOME, "usage.jsonl")
LAST = os.path.join(HOME, "usage-last.json")


def _fmt_reset(ts):
    if not ts:
        return ""
    left = ts - time.time()
    if left <= 0:
        return ""
    if left < 3600:
        return f"{int(left // 60)}m"
    if left < 86400:
        return f"{int(left // 3600)}h{int(left % 3600 // 60):02d}m"
    return time.strftime("%a %-I%p", time.localtime(ts)).replace("AM", "am").replace("PM", "pm")


def record(data):
    rl = data.get("rate_limits") or {}
    row = {"t": int(time.time()), "session": data.get("session_id")}
    for k in ("five_hour", "seven_day", "spend_limit"):
        w = rl.get(k)
        if isinstance(w, dict) and w.get("used_percentage") is not None:
            row[k] = {"pct": w.get("used_percentage"), "resets_at": w.get("resets_at")}
            for extra in ("used_usd", "limit_usd", "period"):
                if w.get(extra) is not None:
                    row[k][extra] = w[extra]
    if len(row) <= 2:
        return row
    os.makedirs(HOME, exist_ok=True)
    try:
        with open(LAST) as f:
            last = json.load(f)
    except (OSError, ValueError):
        last = {}
    # Idle sessions keep reporting old numbers. Usage only rises within a window, so a sample is
    # news only if a window rose or reset, or if nothing was logged for a while.
    peaks = last.get("peaks") or {}
    news = row["t"] - last.get("t", 0) >= 300
    for k in ("five_hour", "seven_day", "spend_limit"):
        w, p = row.get(k), peaks.get(k)
        if w and (not p or (w["resets_at"] or 0) > (p["resets_at"] or 0) or
                  (w["resets_at"] == p["resets_at"] and w["pct"] > p["pct"])):
            peaks[k], news = {"pct": w["pct"], "resets_at": w["resets_at"]}, True
    if news:
        with open(SAMPLES, "a") as f:
            f.write(json.dumps(row) + "\n")
        with open(LAST, "w") as f:
            json.dump({"peaks": peaks, "t": row["t"]}, f)
    return row


def render(data, row):
    parts = []
    for k, label in (("five_hour", "5h"), ("seven_day", "7d")):
        w = row.get(k)
        if w:
            r = _fmt_reset(w.get("resets_at"))
            parts.append(f"{label} {w['pct']:.0f}%" + (f" ↻{r}" if r else ""))
    ctx = (data.get("context_window") or {}).get("used_percentage")
    if ctx is not None:
        parts.append(f"ctx {ctx:.0f}%")
    cost = (data.get("cost") or {}).get("total_cost_usd")
    if cost:
        parts.append(f"${cost:.2f} api-eq")
    model = (data.get("model") or {}).get("display_name")
    if model:
        parts.insert(0, model)
    return " · ".join(parts)


def wrapped(raw):
    try:
        with open(os.path.join(HOME, "config.json")) as f:
            cmd = json.load(f).get("wrapped_statusline")
    except (OSError, ValueError):
        cmd = None
    if not cmd:
        return ""
    try:
        r = subprocess.run(cmd, shell=True, input=raw, capture_output=True, text=True, timeout=3)
        return r.stdout.rstrip("\n")
    except Exception:
        return ""


def main():
    raw = sys.stdin.read()
    try:
        data = json.loads(raw)
    except ValueError:
        data = {}
    try:
        row = record(data)
        line = render(data, row)
    except Exception:
        line = ""
    prev = wrapped(raw)
    out = "\n".join(x for x in (prev, line) if x)
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
