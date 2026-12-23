"""Local dashboard: http://127.0.0.1:8765 (binds to localhost only)."""

import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import config, store
from .analyze import improve_prompt, workflow_report

STATIC = os.path.join(os.path.dirname(__file__), "static")
_lock = threading.Lock()


def _ts(iso):
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def subscription(all_details, cfg):
    now = time.time()
    samples = store.usage_samples()
    series = {"five_hour": [], "seven_day": []}
    for r in samples:
        for k in series:
            if r.get(k):
                series[k].append({"t": r["t"], "pct": r[k]["pct"], "resets_at": r[k].get("resets_at")})
    # Idle sessions report stale (lower) numbers; usage only rises within a window,
    # so keep a running max per window (same resets_at).
    for k, pts in series.items():
        pts.sort(key=lambda p: p["t"])
        peak = {}
        clean = []
        for p in pts:
            w = p.get("resets_at")
            if p["pct"] >= peak.get(w, -1):
                peak[w] = p["pct"]
                clean.append(p)
        series[k] = clean
    current = {}
    for k, pts in series.items():
        live = [p for p in pts if (p.get("resets_at") or 0) > now]
        if live:
            current[k] = max(live, key=lambda p: p["t"])
    spend = next((r["spend_limit"] for r in reversed(samples) if r.get("spend_limit")), None)

    hourly = Counter()
    for d in all_details:
        hourly.update(d["summary"].get("hourly_usd", {}))

    def usd_between(t0, t1):
        tot = 0.0
        for h, v in hourly.items():
            ht = _ts(h + ":30:00Z")
            if ht is not None and t0 <= ht <= t1:
                tot += v
        return tot

    # API dollars per 1% of a window: spend inside a window / % it rose
    per_pct = {}
    for k, pts in series.items():
        by_window = {}
        for p in pts:
            by_window.setdefault(p.get("resets_at"), []).append(p)
        best = None
        for w, ps in by_window.items():
            ps.sort(key=lambda p: p["t"])
            dp = ps[-1]["pct"] - ps[0]["pct"]
            if dp >= 3:
                u = usd_between(ps[0]["t"], ps[-1]["t"])
                if u > 0 and (best is None or dp > best["pct_delta"]):
                    best = {"usd_per_pct": u / dp, "pct_delta": dp, "usd": u, "window_resets_at": w}
        if best:
            per_pct[k] = best

    hits = {}
    for d in all_details:
        for h in d["summary"].get("limit_hits", []):
            key = (h.get("type") or "unknown", h.get("resets_at"))
            e = hits.setdefault(key, {"type": key[0], "resets_at": key[1], "first": h["ts"], "blocked": 0,
                                      "sessions": set(), "overage": h.get("overage")})
            e["blocked"] += 1
            e["first"] = min(e["first"], h["ts"])
            e["sessions"].add(d["summary"]["title"] or d["summary"]["id"][:8])
    hit_rows = sorted(({**e, "sessions": sorted(e["sessions"])} for e in hits.values()),
                      key=lambda e: e["first"], reverse=True)

    def spent_since(days):
        cut = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H")
        return sum(v for h, v in hourly.items() if h >= cut)

    month_start = datetime.now().astimezone().replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_cut = month_start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H")
    return {
        "series": series, "current": current, "spend_limit": spend, "per_pct": per_pct,
        "limit_hits": hit_rows[:50], "n_samples": len(samples),
        "api_usd_7d": spent_since(7), "api_usd_30d": spent_since(30),
        "api_usd_month": sum(v for h, v in hourly.items() if h >= month_cut),
        "plan": cfg.get("subscription"),
    }


def build_data(since_days=None):
    with _lock:
        all_details = store.scan()
    if since_days:
        cut = time.time() - since_days * 86400
        details = [d for d in all_details if (_ts(d["summary"]["end"] or "") or 0) >= cut]
    else:
        details = all_details
    daily = defaultdict(Counter)
    daily_usd = defaultdict(Counter)
    for d in details:
        for day, v in d["summary"]["daily"].items():
            daily[day].update(v)
        for day, v in d["summary"].get("daily_usd", {}).items():
            daily_usd[day].update(v)
    workflows = Counter(d["summary"]["workflow"] for d in details)
    cfg = config.load()
    return details, {
        "sessions": [d["summary"] for d in details],
        "daily": [{"day": k, **v} for k, v in sorted(daily.items())],
        "daily_usd": [{"day": k, **v} for k, v in sorted(daily_usd.items())],
        "subscription": subscription(all_details, cfg),
        "workflows": [{"name": k, "runs": v} for k, v in workflows.most_common()],
        "interventions": store.interventions(300),
        "config": {"weights": cfg["weights"], "mode": cfg["mode"], "subscription": cfg.get("subscription"),
                   "statusline": _statusline_installed()},
    }


def _statusline_installed():
    try:
        with open(os.path.expanduser("~/.claude/settings.json")) as f:
            return "cctune/statusline.py" in json.load(f).get("statusLine", {}).get("command", "")
    except (OSError, ValueError, AttributeError):
        return False


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            if u.path == "/api/data":
                days = int(q["days"][0]) if q.get("days") and q["days"][0] != "all" else None
                _, data = build_data(days)
                return self._json(data)
            if u.path == "/api/session":
                sid = q.get("id", [""])[0]
                details = store.scan()
                for d in details:
                    if d["summary"]["id"] == sid:
                        return self._json(d)
                return self._json({"error": "not found"}, 404)
            if u.path == "/api/workflow":
                name = q.get("name", [""])[0]
                rep = workflow_report(store.scan(), name)
                rep["prompt"] = improve_prompt(rep)
                return self._json(rep)
        except Exception as e:  # keep the dashboard up
            return self._json({"error": repr(e)}, 500)
        self._json({"error": "not found"}, 404)


def serve(port=8765):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"cctune dashboard: http://127.0.0.1:{port}  (Ctrl-C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
