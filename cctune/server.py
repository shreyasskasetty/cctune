"""Local dashboard: http://127.0.0.1:8765 (binds to localhost only)."""

import json
import os
import threading
import time
from datetime import datetime
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from . import config, limits, store
from .analyze import improve_prompt, workflow_report
from .report import anonymize

STATIC = os.path.join(os.path.dirname(__file__), "static")
_lock = threading.Lock()
_share = False  # `serve --share`: hide everything that could identify the user or their work


def _scan():
    with _lock:
        details = store.scan()
    return anonymize(details) if _share else details


def subscription(all_details, cfg):
    now = time.time()
    samples = [] if _share else store.usage_samples()
    log = limits.spend_log(all_details)
    series = limits.series(samples)
    month = datetime.now().replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    return {
        "series": series, "current": limits.current(series, now),
        "spend_limit": next((r["spend_limit"] for r in reversed(samples) if r.get("spend_limit")), None),
        "sizes": limits.sizes(all_details, samples, now),
        "limit_hits": limits.hits(all_details)[:50], "n_samples": len(samples),
        "api_usd_7d": limits.usd_between(log, now - 7 * 86400, now),
        "api_usd_30d": limits.usd_between(log, now - 30 * 86400, now),
        "api_usd_month": limits.usd_between(log, month, now),
        "plan": None if _share else cfg.get("subscription"),
    }


def build_data(since_days=None):
    all_details = _scan()
    if since_days:
        cut = time.time() - since_days * 86400
        details = [d for d in all_details if (limits.ts(d["summary"]["end"] or "") or 0) >= cut]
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
        "interventions": [] if _share else store.interventions(300),
        "config": {"mode": cfg["mode"], "share": _share, "subscription": None if _share else cfg.get("subscription"),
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
                for d in _scan():
                    if d["summary"]["id"] == sid:
                        return self._json({k: v for k, v in d.items() if k != "turn_log"})
                return self._json({"error": "not found"}, 404)
            if u.path == "/api/workflow":
                name = q.get("name", [""])[0]
                rep = workflow_report(_scan(), name, marks=[] if _share else store.marks())
                rep["prompt"] = improve_prompt(rep)
                return self._json(rep)
        except Exception as e:  # keep the dashboard up
            return self._json({"error": repr(e)}, 500)
        self._json({"error": "not found"}, 404)


def serve(port=8765, share=False):
    global _share
    _share = share
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print(f"cctune dashboard: http://127.0.0.1:{port}  (Ctrl-C to stop)"
          + ("\nSharing view: names, titles, paths, text and plan details are hidden." if share else ""))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
