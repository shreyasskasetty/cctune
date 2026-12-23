"""cctune command line."""

import argparse
import json
import os
import shutil
import sys
import time
from datetime import datetime

from . import config, limits, report, store
from .analyze import compare, improve_prompt, workflow_report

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
          f"{'waste':>6} {'peak':>7}  title")
    for d in details[: a.limit]:
        s = d["summary"]
        sid = s["id"][:8] + ("*" if s["live"] else " ")
        print(f"{sid:9} {(s['start'] or '')[:16]:16} {s['project'][:16]:16} {s['workflow'][:18]:18} "
              f"{s['n_agents']:>6} {s['turns']:>6} {s['usd']:>8.2f} {s['waste_pct']:>6.0%} {_fmt(s['peak_ctx']):>7}  "
              f"{(s['title'] or '')[:50]}")
    print("(* = active in the last 5 minutes; waste = measured, see `cctune session <id>`)")


def cmd_session(a):
    d = next((d for d in store.scan() if d["summary"]["id"].startswith(a.id)), None)
    if not d:
        sys.exit("no such session")
    s = d["summary"]
    print(f"{s['title']}  [{s['workflow']}]  {s['id']}  {s['cwd']}")
    print(f"API-equivalent ${s['usd']:.2f}   measured waste ${s['waste_usd']:.2f} ({s['waste_pct']:.0%})   "
          f"possible savings up to ${s['potential_usd']:.2f} ({s['potential_pct']:.0%})")
    if s["unknown_models"]:
        print(f"no list price for {', '.join(s['unknown_models'])}: priced like the newest model of that family")
    for ag in d["agents"]:
        print(f"  {ag['type'][:20]:20} turns {ag['turns']:>4}  ${ag['usd']:>7.2f}  waste ${ag['waste_usd']:>6.2f}  "
              f"peak {_fmt(ag['peak_ctx']):>7}  {ag['description'] or ''}")
    for level, head in (("waste", "measured waste"), ("potential", "possible savings (upper bounds)"),
                        ("info", "worth knowing (overlaps with the above)")):
        fs = [f for f in d["findings"] if f["level"] == level and not f["minor"]]
        if fs:
            print(head + ":")
            for f in fs:
                print(f"  ${f['usd']:>6.2f}  [{f['rule']}] {f['agent']}: {f['detail']}")
    minor = sum(f["minor"] for f in d["findings"])
    if minor:
        print(f"({minor} findings under 1% of the session's cost not shown)")


def cmd_report(a):
    days = None if a.days == 0 else a.days
    plan = limits.plan(store.scan(since_days=30), store.usage_samples())
    text = report.build(store.scan(since_days=days), days, a.workflow, a.share, plan)
    if not text:
        sys.exit(f"no Claude Code sessions found in {config.PROJECTS_ROOT}"
                 + (f" in the last {days} days (try --days 0 for all)" if days else ""))
    if a.out:
        with open(a.out, "w", encoding="utf-8") as f:
            f.write(text)
        print(f"wrote {a.out}" + (". Please read it before you share it." if a.share else ""))
    else:
        print(text)


def cmd_check(a):
    details = store.scan(since_days=30)
    name = _workflow(details, a.workflow)
    runs = [d for d in details if d["summary"]["workflow"] == name and d["summary"]["usd"] > 0][-12:]
    if not runs:
        sys.exit(f"no runs of {name} in the last 30 days")
    now = time.time()
    rows = limits.check(runs, details, store.usage_samples(), now)
    print(f"Can you start {name} now? Based on {len(runs)} earlier run{'' if len(runs) == 1 else 's'}.\n")
    for r in rows:
        label = limits.NAMES[r["limit"]]
        used = "usage unknown" if r["used"] is None else f"{r['used']:.0f}% used"
        if r["resets_at"]:
            used += time.strftime(", resets %a %H:%M", time.localtime(r["resets_at"]))
        need = "size unknown"
        if r["size"] and r["need"]:
            need = (f"a typical run needs {limits.share(r['need']['typical'], r['size'])}, "
                    f"the largest {limits.share(r['need']['most'], r['size'])}")
        print(f"  {label:7} {used}; {need}")
    answers = [r["answer"] for r in rows]
    blocked = next((r for r in rows if r["answer"] == "no"), None)
    print()
    if blocked:
        when = time.strftime("%a %H:%M", time.localtime(blocked["resets_at"])) if blocked["resets_at"] else None
        fresh = limits.fits(blocked["need"], blocked["size"], 0)
        print(f"Probably not: it would likely hit your {limits.NAMES[blocked['limit']]} limit. "
              + (f"Wait until {when}, or split the work." if when and fresh != "no" else
                 "A typical run doesn't fit even in a new window, so split the work into parts."))
    elif "unknown" in answers:
        known = [r for r in rows if r["used"] is not None]
        print("Can't say yet: " + ("not enough limit measurements." if known else
              "cctune can't see your current usage. Run `cctune install-statusline`, or compare with /usage in Claude Code."))
    elif "maybe" in answers:
        tight = " and ".join(limits.NAMES[r["limit"]] for r in rows if r["answer"] == "maybe")
        print(f"It might not fit your {tight} limit. If you start, have agents save handoff notes as they go.")
    else:
        print("Yes, it should fit.")
    seen = max((r["sampled"] for r in rows if r["sampled"]), default=None)
    if seen and now - seen > 1800:
        print(f"Your usage was last seen {(now - seen) / 3600:.1f} hours ago, so check /usage too.")
    print("Estimates from this machine only. Anthropic doesn't publish how tokens count toward limits.")


def cmd_verify(a):
    """Check our prices against the totals Claude Code writes into its own transcripts."""
    rows = [d["summary"] for d in store.scan()]
    checked = [s for s in rows if s["check"]]
    print(f"{'session':9} {'Claude Code':>12} {'cctune':>9} {'diff':>7}  title")
    for s in checked:
        c = s["check"]
        print(f"{s['id'][:8]:9} {c['reported']:>12.2f} {c['ours']:>9.2f} {c['ours'] / c['reported'] - 1:>+7.1%}  "
              f"{(s['title'] or '')[:50]}")
    if checked:
        r, o = (sum(s["check"][k] for s in checked) for k in ("reported", "ours"))
        print(f"{'total':9} {r:>12.2f} {o:>9.2f} {o / r - 1:>+7.1%}")
        print("A gap of a few percent below is expected: Claude Code makes small background calls (titles, "
              "summaries) that it doesn't write to transcripts.")
    else:
        print("no session has a recorded total yet (Claude Code writes one when a session ends)")
    unknown = sorted({m for s in rows for m in s["unknown_models"]})
    if unknown:
        print(f"models without a list price: {', '.join(unknown)}. Set them under \"prices\" in {config.CONFIG_PATH}")


def _workflow(details, name):
    if name:
        return name
    from collections import Counter
    c = Counter(d["summary"]["workflow"] for d in details if d["summary"]["workflow"] != "(no skill)")
    if not c:
        sys.exit("no workflows found")
    return c.most_common(1)[0][0]


def cmd_mark(a):
    m = store.add_mark(a.note, a.workflow)
    print(f"marked {time.strftime('%Y-%m-%d %H:%M', time.localtime(m['t']))}: {a.note}. After a few more runs: cctune compare"
          + (f" --workflow {a.workflow}" if a.workflow else ""))


def cmd_compare(a):
    details = store.scan()
    wf = _workflow(details, a.workflow)
    if a.since:
        try:
            split, label = datetime.fromisoformat(a.since).timestamp(), a.since
        except ValueError:
            sys.exit("--since takes a date like 2026-12-20 or 2026-12-20T15:00")
    else:
        ms = [m for m in store.marks() if m.get("workflow") in (None, wf)]
        if not ms:
            sys.exit("no change marked yet. Run `cctune mark \"what I changed\"` when you change a workflow, "
                     "or pass --since DATE")
        split, label = ms[-1]["t"], ms[-1]["note"]
    c = compare(details, wf, split)
    print(f"{wf}: runs before vs after \"{label}\"  (medians; {c['n']['before']} before, {c['n']['after']} after)")
    f = {"usd": "${:.2f}", "usd_per_turn": "${:.3f}", "waste_pct": "{:.1%}", "error_rate": "{:.1%}"}
    show = lambda k, v: "-" if v is None else f.get(k, "{:,.0f}").format(v)
    for r in c["rows"]:
        ch = "" if r["change"] is None else f"{r['change']:+.0%}"
        print(f"  {r['label']:24} {show(r['key'], r['before']):>10} {show(r['key'], r['after']):>10} {ch:>7}  ({r['kind']})")
    if not c["enough"]:
        print("Too few runs to conclude anything: tasks differ in size, so wait for at least 5 on each side.")


def cmd_suggest(a):
    details = store.scan()
    wf = _workflow(details, a.workflow)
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
                entry["matcher"] = "Read|Bash|SendMessage"
            elif ev == "PostToolUse":
                entry["matcher"] = "Read|Bash|SendMessage"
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
    s = sub.add_parser("report", help="start here: what you spent, what to change first, how your agents work together")
    s.add_argument("--days", type=int, default=30, help="how far back to look (default 30, 0 = everything)")
    s.add_argument("--workflow", help="only sessions started with this skill")
    s.add_argument("--share", action="store_true", help="leave out names, titles, paths and text")
    s.add_argument("--out", help="write Markdown to this file")
    s.set_defaults(fn=cmd_report)
    s = sub.add_parser("check", help="before a big run: does it fit in what's left of your plan limits?")
    s.add_argument("workflow", nargs="?")
    s.set_defaults(fn=cmd_check)
    s = sub.add_parser("scan", help="list sessions with usage")
    s.add_argument("--days", type=int)
    s.add_argument("--limit", type=int, default=30)
    s.set_defaults(fn=cmd_scan)
    s = sub.add_parser("session", help="breakdown + findings for one session (id prefix)")
    s.add_argument("id")
    s.set_defaults(fn=cmd_session)
    s = sub.add_parser("serve", help="start the local dashboard")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--share", action="store_true", help="hide names, titles, paths, text and plan details, for screenshots")
    s.set_defaults(fn=lambda a: __import__("cctune.server", fromlist=["serve"]).serve(a.port, a.share))
    s = sub.add_parser("suggest", help="ranked config changes for a workflow, as a prompt for Claude")
    s.add_argument("--workflow")
    s.add_argument("--last", type=int, default=12)
    s.add_argument("--out")
    s.set_defaults(fn=cmd_suggest)
    s = sub.add_parser("mark", help="note that you changed a workflow, to compare runs before and after")
    s.add_argument("note")
    s.add_argument("--workflow", help="only this workflow (default: all)")
    s.set_defaults(fn=cmd_mark)
    s = sub.add_parser("compare", help="cost and quality signals of a workflow before vs after a change")
    s.add_argument("--workflow")
    s.add_argument("--since", help="date of the change (default: the last mark)")
    s.set_defaults(fn=cmd_compare)
    s = sub.add_parser("verify", help="check cctune's costs against Claude Code's own totals")
    s.set_defaults(fn=cmd_verify)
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
