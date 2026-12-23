"""Plan limits (Pro, Max...): how big they seem, how much of them a workflow uses, and whether a run fits.

Anthropic doesn't publish how tokens count toward a limit, so sizes are estimated in API dollars and
given as a range. There are two sources:
  - a request that was blocked: the work since that window began used up the whole limit;
  - a status line reading: the work since that window began, divided by the percentage used.
Both see only this machine. Use on claude.ai or another computer makes a limit look smaller than it is.
"""

import time
from collections import defaultdict
from datetime import datetime
from statistics import median

LENGTH = {"five_hour": 5 * 3600, "seven_day": 7 * 86400}
NAMES = {"five_hour": "5-hour", "seven_day": "weekly"}
KEPT_FOR = 28 * 86400  # Claude Code deletes transcripts after 30 days by default; older windows may be incomplete


def ts(iso):
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def spend_log(details):
    return sorted((t, u) for d in details for _, t, u in d["turn_log"] if t)


def usd_between(log, t0, t1):
    return sum(u for t, u in log if t0 < t <= t1)


def series(samples):
    """Usage percentages per limit. Idle sessions report old, lower numbers and usage only rises
    within a window, so keep a running maximum per window (same resets_at)."""
    out = {k: [] for k in LENGTH}
    for k in out:
        pts = sorted(({"t": r["t"], "pct": r[k]["pct"], "resets_at": r[k].get("resets_at")} for r in samples if r.get(k)),
                     key=lambda p: p["t"])
        peak = {}
        for p in pts:
            if p["pct"] >= peak.get(p["resets_at"], -1):
                peak[p["resets_at"]] = p["pct"]
                out[k].append(p)
    return out


def current(ser, now=None):
    now = now or time.time()
    out = {}
    for k, pts in ser.items():
        live = [p for p in pts if (p["resets_at"] or 0) > now]
        if live:
            out[k] = max(live, key=lambda p: p["t"])
    return out


def from_samples(ser, log):
    """Full size of a limit, from each window's last reading: work since the window began / percentage used."""
    out = {k: [] for k in ser}
    for k, pts in ser.items():
        last = {}
        for p in pts:  # the moment the highest percentage was first seen
            if p["resets_at"] and p["pct"] > last.get(p["resets_at"], {"pct": -1})["pct"]:
                last[p["resets_at"]] = p
        for resets_at, p in last.items():
            u = usd_between(log, resets_at - LENGTH[k], p["t"])
            if p["pct"] >= 10 and u > 0:  # percentages are whole numbers: below 10 the rounding error is too large
                out[k].append(100 * u / p["pct"])
    return out


def hits(details):
    """Windows in which requests were blocked, newest first."""
    out = {}
    for d in details:
        for h in d["summary"].get("limit_hits", []):
            key = (h.get("type") or "unknown", h.get("resets_at"))
            e = out.setdefault(key, {"type": key[0], "resets_at": key[1], "first": h["ts"], "blocked": 0,
                                     "sessions": set(), "overage": h.get("overage")})
            e["blocked"] += 1
            e["first"] = min(e["first"], h["ts"])
            e["sessions"].add(d["summary"]["title"] or d["summary"]["id"][:8])
    return sorted(({**e, "sessions": sorted(e["sessions"])} for e in out.values()), key=lambda e: e["first"], reverse=True)


def sizes(details, samples, now=None):
    """{limit: {"low", "high", "n"}} in API dollars, for limits with at least one measurement."""
    now = now or time.time()
    log = spend_log(details)
    found = from_samples(series([r for r in samples if r["t"] > now - KEPT_FOR]), log)
    for h in hits(details):
        k, end = h["type"], ts(h["first"])
        if k in LENGTH and h["resets_at"] and end:
            start = h["resets_at"] - LENGTH[k]
            u = usd_between(log, start, end)
            if u > 0 and start < end and start > now - KEPT_FOR:
                found[k].append(u)
    return {k: {"low": min(v), "high": max(v), "n": len(v)} for k, v in found.items() if v}


def busiest(turn_log, seconds):
    """The most a run spent within any stretch of this length."""
    log = sorted((t, u) for _, t, u in turn_log if t)
    best = total = 0.0
    i = 0
    for t, u in log:
        total += u
        while log[i][0] <= t - seconds:
            total -= log[i][1]
            i += 1
        best = max(best, total)
    return best


def needs(runs):
    """What one run of a workflow uses: {limit: {"typical", "most"}} in API dollars."""
    out = {}
    for k, sec in LENGTH.items():
        v = [busiest(d["turn_log"], sec) for d in runs]
        if v:
            out[k] = {"typical": median(v), "most": max(v)}
    return out


def fits(need, size, used_pct):
    """yes / no only when every estimate agrees; otherwise maybe."""
    left = max(0.0, 1 - used_pct / 100)
    if need["most"] <= size["low"] * left:
        return "yes"
    return "no" if need["typical"] > size["high"] * left else "maybe"


def share(usd, size):
    """"about 13%" or "40-90%" of a limit."""
    lo, hi = 100 * usd / size["high"], 100 * usd / size["low"]
    if hi < 1:
        return "under 1%"
    return f"about {hi:.0f}%" if hi - lo < 1.5 else f"{lo:.0f}-{hi:.0f}%"


def plan(details, samples, now=None):
    """Everything the report needs about limits, or None if there is no sign of a plan with limits."""
    h, s = hits(details), series(samples)
    if not h and not any(s.values()):
        return None
    return {"hits": h, "sizes": sizes(details, samples, now), "current": current(s, now)}


def check(runs, details, samples, now=None):
    """Can another run of this workflow start now? One row per limit."""
    now = now or time.time()
    size, need, ser = sizes(details, samples, now), needs(runs), series(samples)
    cur = current(ser, now)
    rows = []
    for k in LENGTH:
        row = {"limit": k, "size": size.get(k), "need": need.get(k), "used": None, "resets_at": None, "answer": "unknown",
               "sampled": max((p["t"] for p in ser[k]), default=None)}
        if k in cur:
            row.update(used=cur[k]["pct"], resets_at=cur[k]["resets_at"])
        elif ser[k]:  # the last window we saw has ended
            row["used"] = 0
        if row["size"] and row["need"] and row["used"] is not None:
            row["answer"] = fits(row["need"], row["size"], row["used"])
        rows.append(row)
    return rows
