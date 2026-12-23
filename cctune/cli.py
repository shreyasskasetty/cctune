"""cctune command line."""

import argparse
import json
import os
import shutil
import sys
import time

from . import config, store
from .analyze import improve_prompt, workflow_report

HOOK_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "hook.py")
MARK = "cctune/hook.py"
STATUS_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "statusline.py")
STATUS_MARK = "cctune/statusline.py"


def _fmt(n):
    n = float(n)
    for unit, div in (("M", 1e6), ("k", 1e3)):
        if abs(n) >= div:
            return f"{n / div:.1f}{unit}"
    return f"{n:.0f}"


def cmd_scan(a):
    details = store.scan(since_days=a.days)
    print(f"{'id':9} {'start':16} {'project':16} {'workflow':18} {'agents':>6} {'turns':>6} {'api $':>8} "
          f"{'avoid%':>6} {'peak':>6}  title")
    for d in details[: a.limit]:
        s = d["summary"]
        sid = s['id'][:8] + ("*" if s.get("live") else " ")
        print(f"{sid:9} {(s['start'] or '')[:16]:16} {s['project'][:16]:16} {s['workflow'][:18]:18} {s['n_agents']:>6} "
              f"{s['turns']:>6} {s.get('usd', 0):>8.2f} {s['avoidable_pct']:>6.0%} {_fmt(s['peak_ctx']):>6}  "
              f"{(s['title'] or '')[:50]}")
    print("(* = active in the last 5 minutes; pass an id to `cctune session`)")


def cmd_session(a):
    for d in store.scan():
        if d["summary"]["id"].startswith(a.id):
            s = d["summary"]
            print(f"{s['title']}  [{s['workflow']}]  {s['id']}  {s['cwd']}")
            print(f"api-equivalent ${s.get('usd', 0):.2f}  weighted {_fmt(s['weighted'])}  "
                  f"avoidable ~{s['avoidable_pct']:.0%} (~${s.get('avoidable_usd', 0):.2f})")
            for ag in d["agents"]:
                print(f"  {ag['type'][:20]:20} turns {ag['turns']:>4}  ${ag.get('usd', 0):>7.2f}  weighted {_fmt(ag['weighted']):>7}  "
                      f"peak {_fmt(ag['peak_ctx']):>6}  avoidable {_fmt(ag['avoidable']):>6}")
            print("findings:")
            for f in d["findings"]:
                print(f"  - [{f['rule']}] {f['agent']}: {f['detail']}")
            return
    print("no such session", file=sys.stderr)
    sys.exit(1)


def cmd_suggest(a):
    details = store.scan()
    wf = a.workflow
    if not wf:
        from collections import Counter
        c = Counter(d["summary"]["workflow"] for d in details if d["summary"]["workflow"] != "(no skill)")
        if not c:
            print("no workflows found")
            return
        wf = c.most_common(1)[0][0]
    rep = workflow_report(details, wf, last_n=a.last)
    text = improve_prompt(rep)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text)
        print(f"wrote {a.out}. Apply it with:  claude \"$(cat {a.out})\"")
    else:
        print(text)


def _settings_path(a):
    if a.project:
        return os.path.join(os.path.abspath(a.project), ".claude", "settings.local.json")
    return os.path.expanduser("~/.claude/settings.json")


def cmd_install(a):
    path = _settings_path(a)
    try:
        with open(path) as f:
            s = json.load(f)
    except FileNotFoundError:
        s = {}
    cmd = f'"{sys.executable}" "{HOOK_PATH}"'
    hooks = s.setdefault("hooks", {})
    for ev in ("PreToolUse", "PostToolUse", "PreCompact"):
        hooks[ev] = [g for g in hooks.get(ev, [])
                     if not any(MARK in h.get("command", "") for h in g.get("hooks", []))]
        if not a.uninstall:
            entry = {"hooks": [{"type": "command", "command": cmd, "timeout": 5}]}
            if ev == "PreToolUse":
                entry["matcher"] = "Read|Bash|Edit|Write|MultiEdit|NotebookEdit"
            elif ev == "PostToolUse":
                entry["matcher"] = "Read|Bash"
            hooks[ev].append(entry)
        if not hooks[ev]:
            del hooks[ev]
    if a.print:
        print(json.dumps({"hooks": {k: v for k, v in hooks.items() if k in ("PreToolUse", "PostToolUse", "PreCompact")}}, indent=2))
        return
    if os.path.exists(path):
        bak = f"{path}.bak-cctune-{time.strftime('%Y%m%d%H%M%S')}"
        shutil.copy2(path, bak)
        print(f"backup: {bak}")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(s, f, indent=2)
    print(("removed cctune hooks from " if a.uninstall else "installed cctune hooks in ") + path)
    if not a.uninstall:
        print(f"mode: {config.load()['mode']}  (change with: cctune mode shadow|advise|enforce|off)")


def cmd_statusline(a):
    path = os.path.expanduser("~/.claude/settings.json")
    try:
        with open(path) as f:
            s = json.load(f)
    except FileNotFoundError:
        s = {}
    cfg = config.load()
    cur = s.get("statusLine") or {}
    ours = STATUS_MARK in cur.get("command", "")
    if a.uninstall:
        if not ours:
            print("cctune status line is not installed")
            return
        prev = cfg.pop("wrapped_statusline_full", None)
        cfg.pop("wrapped_statusline", None)
        if prev:
            s["statusLine"] = prev
        else:
            s.pop("statusLine", None)
    else:
        if cur and not ours:  # keep the user's own status line: we run it first, then add our line
            cfg["wrapped_statusline"] = cur.get("command")
            cfg["wrapped_statusline_full"] = cur
            print(f"wrapping your existing status line: {cur.get('command')}")
        s["statusLine"] = {"type": "command", "command": f'"{sys.executable}" "{STATUS_PATH}"',
                           "refreshInterval": 60}
    if a.print:
        print(json.dumps({"statusLine": s.get("statusLine")}, indent=2))
        return
    config.save(cfg)
    if os.path.exists(path):
        bak = f"{path}.bak-cctune-{time.strftime('%Y%m%d%H%M%S')}"
        shutil.copy2(path, bak)
        print(f"backup: {bak}")
    with open(path, "w") as f:
        json.dump(s, f, indent=2)
    print(("removed cctune status line from " if a.uninstall else "installed cctune status line in ") + path)


def cmd_plan(a):
    cfg = config.load()
    if a.clear:
        cfg["subscription"] = None
    elif a.usd is not None:
        cfg["subscription"] = {"name": a.name or "subscription", "usd_per_month": a.usd}
    config.save(cfg)
    print(cfg.get("subscription"))


def cmd_mode(a):
    cfg = config.load()
    if a.mode:
        cfg["mode"] = a.mode
        config.save(cfg)
    print(cfg["mode"])


def main(argv=None):
    p = argparse.ArgumentParser(prog="cctune", description="Observe and tune Claude Code token usage.")
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("scan", help="list sessions with usage")
    s.add_argument("--days", type=int)
    s.add_argument("--limit", type=int, default=30)
    s.set_defaults(fn=cmd_scan)
    s = sub.add_parser("session", help="breakdown + findings for one session (id prefix)")
    s.add_argument("id")
    s.set_defaults(fn=cmd_session)
    s = sub.add_parser("serve", help="start the local dashboard")
    s.add_argument("--port", type=int, default=8765)
    s.set_defaults(fn=lambda a: __import__("cctune.server", fromlist=["serve"]).serve(a.port))
    s = sub.add_parser("suggest", help="ranked config changes for a workflow, as a prompt for Claude")
    s.add_argument("--workflow")
    s.add_argument("--last", type=int, default=12)
    s.add_argument("--out")
    s.set_defaults(fn=cmd_suggest)
    s = sub.add_parser("install-hooks", help="register the live hook in Claude Code settings")
    s.add_argument("--project", help="install into <dir>/.claude/settings.local.json instead of user settings")
    s.add_argument("--uninstall", action="store_true")
    s.add_argument("--print", action="store_true", help="print the hooks JSON, change nothing")
    s.set_defaults(fn=cmd_install)
    s = sub.add_parser("install-statusline", help="show plan limits in Claude Code and record them for the dashboard")
    s.add_argument("--uninstall", action="store_true")
    s.add_argument("--print", action="store_true", help="print the setting, change nothing")
    s.set_defaults(fn=cmd_statusline)
    s = sub.add_parser("plan", help="set your plan price, to compare API-equivalent value with what you pay")
    s.add_argument("--name")
    s.add_argument("--usd", type=float, help="monthly price in USD")
    s.add_argument("--clear", action="store_true")
    s.set_defaults(fn=cmd_plan)
    s = sub.add_parser("mode", help="get/set live hook mode")
    s.add_argument("mode", nargs="?", choices=["off", "shadow", "advise", "enforce"])
    s.set_defaults(fn=cmd_mode)
    s = sub.add_parser("hook", help="(internal) run as a Claude Code hook")
    s.set_defaults(fn=lambda a: sys.exit(__import__("cctune.hook", fromlist=["main"]).main()))
    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
