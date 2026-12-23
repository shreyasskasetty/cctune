"""Turn parsed agents into session summaries, findings and workflow suggestions.

All costs are USD at API list prices. Two kinds of number are kept apart:

waste      measured: money the transcript shows was spent twice (context written to the cache again
           after it expired; a file read again while its content was still in context)
potential  an upper bound: spending that a different setup *might* avoid (large dumps, several
           agents reading the same lines). The agent may have needed it.
"""

import os
from collections import Counter, defaultdict
from statistics import median

from .agentmap import HANDOFF_TOKENS, build_rounds, role_map
from .parse import DUP_MIN, KINDS, OVERSIZE_TOKENS, epoch, overlap

PEAK_CTX_WARN = 150_000
BASE_CTX_WARN = 30_000
CAUSES = {
    "agent_resumed": "an idle subagent got a new message after its 5-minute cache had expired",
    "agent_idle": "the subagent paused longer than its cache lives",
    "limit_pause": "work resumed after a usage-limit pause",
    "user_away": "the conversation was idle longer than its cache lives",
    "slow_tool": "a tool call ran longer than the cache lives",
    "model_switch": "the model was changed mid-session (caches are per model)",
    "prefix_changed": "something early in the context changed (tools, system prompt), which voids the cache",
}


def _short(p, root):
    if root and p.startswith(root.rstrip("/") + "/"):
        return p[len(root.rstrip("/")) + 1:]
    return p.replace(os.path.expanduser("~"), "~")


def _call(ev, root):
    inp = ev.get("input") or {}
    s = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or ""
    return " ".join(_short(str(s), root).split())[:160]


def _label(a):
    return a["type"] + (f" ({a['description']})" if a.get("description") else "")


def _mark_cross_agent(agents):
    """Reads whose lines an earlier agent of the session had already read."""
    seen = {}  # path -> {line hash: first agent}
    rows = sorted(((ev["ts"] or "", i, a["agent_id"], ev) for i, a in enumerate(agents)
                   for ev in a["events"] if ev["paths"] and not ev["error"]), key=lambda r: r[:2])
    for _, _, aid, ev in rows:
        others = {h for p in ev["paths"] for h, who in seen.get(p, {}).items() if who != aid}
        if ev["kind"] is None and len(ev["lines"]) >= 5:
            f = overlap(ev["lines"], others)
            if f >= DUP_MIN:
                ev["kind"], ev["potential"] = "cross_dup", ev["usd"] * f
        for p in ev["paths"]:
            d = seen.setdefault(p, {})
            for h in ev["lines"]:
                d.setdefault(h, aid)


def _agent_row(a, root):
    kinds = defaultdict(lambda: {"count": 0, "usd": 0.0})
    for ev in a["events"]:
        if ev["kind"]:
            kinds[ev["kind"]]["count"] += 1
            kinds[ev["kind"]]["usd"] += ev["waste"] + ev["potential"]
    rebuild = sum(r["usd"] for r in a["rebuilds"])
    if a["rebuilds"]:
        kinds["cache_rebuild"] = {"count": len(a["rebuilds"]), "usd": rebuild}
    tok, ctx = a["tokens"], a["ctx_series"]
    prompt = tok["input"] + tok["cache_write"] + tok["cache_read"]
    step = max(1, len(ctx) // 60)
    return {
        **{k: a[k] for k in ("agent_id", "type", "description", "model", "turns", "tokens", "first_ctx", "peak_ctx",
                             "base_usd", "compactions", "tool_calls", "errors")},
        "usd": a["usd_total"], "usd_by_kind": a["usd"],
        "waste_usd": rebuild + sum(e["waste"] for e in a["events"]),
        "potential_usd": sum(e["potential"] for e in a["events"]),
        "cache_hit": tok["cache_read"] / prompt if prompt else 0,
        "ctx_series": ctx[::step] + ctx[-1:],
        "flags": dict(kinds),
        "rebuilds": a["rebuilds"],
        "top_carry": [{"tool": e["tool"], "target": _call(e, root), "tokens": e["tokens"], "ts": e["ts"],
                       "carry_turns": e["carry_turns"], "usd": e["usd"], "kind": e["kind"]}
                      for e in sorted(a["events"], key=lambda e: -e["usd"])[:8]],
    }


def _agent_findings(a, row, root):
    out = []

    def add(rule, level, usd, detail):
        out.append({"rule": rule, "level": level, "agent": _label(a), "usd": usd, "detail": detail})

    by_cause = defaultdict(list)
    for r in a["rebuilds"]:
        by_cause[r["cause"]].append(r)
    for cause, rs in by_cause.items():
        idle = ", ".join("%.0f" % r["gap_min"] for r in rs[:6])
        add("cache_rebuild", "waste", sum(r["usd"] for r in rs),
            f"re-wrote {sum(r['tokens'] for r in rs) // 1000}k cached tokens in {len(rs)} turn(s): {CAUSES[cause]} "
            f"(idle {idle} min)")
    fl = row["flags"]
    if "reread" in fl:
        add("reread", "waste", fl["reread"]["usd"],
            f"{fl['reread']['count']} reads returned content that was already in context")
    if "oversize" in fl:
        big = max((e for e in a["events"] if e["kind"] == "oversize"), key=lambda e: e["tokens"])
        add("oversize", "potential", fl["oversize"]["usd"],
            f"{fl['oversize']['count']} whole-file reads or command outputs over {OVERSIZE_TOKENS // 1000}k tokens, "
            f"largest `{_call(big, root)[:90]}` ({big['tokens']:,} tok)")
    tr = [e for e in a["events"] if e["transcript_read"]]
    if tr:
        add("transcript_read", "info", sum(e["usd"] for e in tr),
            f"read raw .jsonl session transcripts {len(tr)}x; pass a handoff file instead")
    if a["above_150k_usd"] > 0.01:
        add("context_bloat", "info", a["above_150k_usd"],
            f"context reached {a['peak_ctx'] // 1000}k; cost shown is re-reading only the part above 150k")
    if a["first_ctx"] > BASE_CTX_WARN:
        add("base_context", "info", a["base_usd"],
            f"started with {a['first_ctx'] // 1000}k tokens (system prompt, tools, skills, MCP servers, CLAUDE.md, "
            "task); cost shown is carrying that through the run")
    n, calls = sum(a["errors"].values()), sum(a["tool_calls"].values())
    if n >= 5 and n > 0.1 * calls:
        add("tool_errors", "info", 0.0, f"{n} of {calls} tool calls failed: {a['errors']}")
    return out


def analyze_session(sid, agents, project_dir=None):
    main = agents[0]
    root = main.get("cwd")
    _mark_cross_agent(agents)

    rows = [_agent_row(a, root) for a in agents]
    findings = [f for a, row in zip(agents, rows) for f in _agent_findings(a, row, root)]

    readers, sizes = defaultdict(set), defaultdict(int)
    for a in agents:
        for ev in a["events"]:
            for p in ev["paths"]:
                readers[p].add(a["agent_id"])
            if ev["info"] and len(ev["info"]["whole"]) == 1 == len(ev["paths"]):
                sizes[ev["paths"][0]] = max(sizes[ev["paths"][0]], ev["tokens"])
    shared = sorted(((p, len(r)) for p, r in readers.items() if len(r) >= 3), key=lambda x: -x[1])
    dup = sum(ev["potential"] for a in agents for ev in a["events"] if ev["kind"] == "cross_dup")
    if dup:
        eg = ", ".join(f"{os.path.basename(p)} ({n} agents)" for p, n in shared[:5])
        findings.append({"rule": "cross_dup", "level": "potential", "agent": "session", "usd": dup,
                         "detail": "subagents read lines another agent had already read" + (f", e.g. {eg}" if eg else "")})
    usd = sum(a["usd_total"] for a in agents)
    for f in findings:  # kept for workflow totals, hidden when showing one session
        f["minor"] = 0 < f["usd"] < 0.01 * usd
    order = {"waste": 0, "potential": 1, "info": 2}
    findings.sort(key=lambda f: (order[f["level"]], -f["usd"]))

    tot, usd_kind = Counter(), Counter()
    daily, daily_usd = defaultdict(Counter), defaultdict(Counter)
    for a in agents:
        tot.update(a["tokens"])
        usd_kind.update(a["usd"])
        for d, v in a["daily"].items():
            daily[d].update(v)
        for d, v in a["daily_usd"].items():
            daily_usd[d].update(v)
    prompt = tot["input"] + tot["cache_write"] + tot["cache_read"]
    log = [t for a in agents for t in a["turn_log"]]
    waste, potential = sum(r["waste_usd"] for r in rows), sum(r["potential_usd"] for r in rows)
    calls = sum(sum(a["tool_calls"].values()) for a in agents)
    ends = [a["end"] for a in agents if a["end"]]
    starts = [a["start"] for a in agents if a["start"]]
    summary = {
        "id": sid,
        "project": os.path.basename(root) if root else (project_dir or "?"),
        "cwd": root,
        "title": main.get("title") or (main.get("first_prompt") or "")[:80],
        "prompt": main.get("first_prompt"),
        "workflow": main.get("skill") or "(no skill)",
        "start": min(starts, default=None), "end": max(ends, default=None),
        "version": main.get("version"),
        "n_agents": sum(a["agent_id"] != "model-calls" for a in agents),
        "turns": sum(a["turns"] for a in agents),
        "tokens": {k: tot[k] for k in KINDS},
        "usd": usd, "usd_by_kind": dict(usd_kind),
        "waste_usd": waste, "waste_pct": waste / usd if usd else 0,
        "potential_usd": potential, "potential_pct": potential / usd if usd else 0,
        "peak_ctx": max((a["peak_ctx"] for a in agents), default=0),
        "cache_hit": tot["cache_read"] / prompt if prompt else 0,
        "usd_by_model": dict(sum((Counter(a["usd_by_model"]) for a in agents), Counter())),
        "unknown_models": sorted({m for a in agents for m in a["unknown_models"]}),
        "prompts": main["prompts"], "interrupts": main["interrupts"],
        "tool_calls": calls, "tool_errors": sum(sum(a["errors"].values()) for a in agents),
        "limit_hits": [dict(h, agent=a["type"]) for a in agents for h in a["limit_hits"]],
        "daily": {d: dict(v) for d, v in daily.items()},
        "daily_usd": {d: dict(v) for d, v in daily_usd.items()},
        "check": _check(main["cost_states"], log),
    }
    detail = {
        "summary": summary, "agents": rows, "findings": findings,
        "shared_files": [{"path": _short(p, root), "agents": n} for p, n in shared[:30]],
        "file_sizes": {_short(p, root): {"tokens": n, "agents": len(readers[p])} for p, n in sizes.items()},
        "rounds": build_rounds(agents),
        "turn_log": log,
    }
    return summary, detail


def _check(states, log):
    """Compare our price with what Claude Code itself recorded for the same stretch of time."""
    last = {}
    for s in states:  # totals are cumulative per process; keep the last one of each
        last[s["start"]] = s
    out = {"reported": 0.0, "ours": 0.0}
    for s in last.values():
        if s["at"] and s["usd"]:
            out["reported"] += s["usd"]
            out["ours"] += sum(u for _, t, u in log if t and s["start"] - 1 <= t <= s["at"] + 1)
    return out if out["reported"] else None


# ---------------------------------------------------------------- workflows
def _runs(details, workflow):
    runs = [d for d in details if d["summary"]["workflow"] == workflow and d["summary"]["usd"] > 0]
    return sorted(runs, key=lambda d: d["summary"]["start"] or "")


def workflow_report(details, workflow, last_n=12, marks=()):
    runs = _runs(details, workflow)
    keys = ("id", "start", "title", "usd", "waste_usd", "waste_pct", "potential_pct", "n_agents", "peak_ctx", "turns")
    recent = runs[-last_n:]
    by_type = defaultdict(list)
    for d in recent:
        for a in d["agents"]:
            by_type[a["type"]].append(a)
    agent_types = []
    for t, rows in by_type.items():
        n, usd = len(rows), sum(r["usd"] for r in rows)
        agent_types.append({
            "type": t, "runs": n, "usd": usd, "avg_usd": usd / n,
            "avg_turns": sum(r["turns"] for r in rows) / n,
            "avg_peak": sum(r["peak_ctx"] for r in rows) / n,
            "waste_pct": sum(r["waste_usd"] for r in rows) / usd if usd else 0,
            "models": dict(Counter(r["model"] for r in rows)),
        })
    agent_types.sort(key=lambda x: -x["usd"])
    mark = next((m for m in reversed(marks) if m.get("workflow") in (None, workflow)), None)
    return {"workflow": workflow, "runs": len(runs),
            "trend": [{k: d["summary"][k] for k in keys} for d in runs],
            "agent_types": agent_types, "suggestions": suggestions(recent) if recent else [],
            "map": role_map(recent),
            "compare": dict(compare(details, workflow, mark["t"]), mark=mark) if mark else None}


METRICS = [  # key, label, how to read a rise
    ("usd", "Cost per run", "cost"), ("usd_per_turn", "Cost per turn", "cost"), ("waste_pct", "Measured waste", "cost"),
    ("turns", "Turns", "cost"), ("peak_ctx", "Peak context", "cost"),
    ("prompts", "User prompts", "quality"), ("interrupts", "Interrupted or rejected", "quality"),
    ("error_rate", "Failed tool calls", "quality"),
]


def compare(details, workflow, split):
    """Medians of a workflow's runs that started before and after the time `split`."""
    sides = {"before": [], "after": []}
    for d in _runs(details, workflow):
        s = d["summary"]
        sides["after" if (epoch(s["start"]) or 0) >= split else "before"].append(
            {**s, "usd_per_turn": s["usd"] / max(1, s["turns"]), "error_rate": s["tool_errors"] / max(1, s["tool_calls"])})
    n = {k: len(v) for k, v in sides.items()}
    rows = []
    for key, label, kind in METRICS:
        b, a = (median(r[key] for r in sides[k]) if sides[k] else None for k in ("before", "after"))
        rows.append({"key": key, "label": label, "kind": kind, "before": b, "after": a,
                     "change": (a - b) / b if a is not None and b else None})
    return {"n": n, "rows": rows, "enough": min(n.values()) >= 5}


def suggestions(runs):
    """Concrete config changes, ranked by what recurring spending they address across recent runs."""
    out, n = [], len(runs)
    total = sum(d["summary"]["usd"] for d in runs) or 1

    def spent(rule):
        return sum(f["usd"] for d in runs for f in d["findings"] if f["rule"] == rule)

    def add(id_, title, usd, basis, risk, why, evidence, action, snippet=None):
        out.append({"id": id_, "title": title, "impact": usd / total, "usd": usd, "basis": basis, "risk": risk,
                    "why": why, "evidence": evidence, "action": action, "snippet": snippet})

    # 1. cache rebuilds, by what caused them
    causes = defaultdict(list)
    for d in runs:
        for a in d["agents"]:
            for r in a["rebuilds"]:
                causes[r["cause"]].append((a["type"], r))

    def rows_for(*names):
        rows = [x for c in names for x in causes.get(c, [])]
        by = defaultdict(list)
        for t, r in rows:
            by[t].append(r)
        ev = [f"{t}: {len(rs)}x, {sum(r['tokens'] for r in rs) // len(rs) // 1000}k tokens each on average, "
              f"${sum(r['usd'] for r in rs):.2f}" for t, rs in sorted(by.items(), key=lambda x: -sum(r["usd"] for r in x[1]))]
        return sum(r["usd"] for _, r in rows), ev

    usd, _ = rows_for("agent_resumed", "agent_idle")
    m = role_map(runs)
    later = [r for r in (m["roles"] if m else []) if r["fresh_cheaper"] and r["fresh_saving"] > 0]
    saving = sum(r["fresh_saving"] for r in later)
    if saving / total > 0.01:
        later.sort(key=lambda r: -r["fresh_saving"])
        add("fresh_agents", "Start a fresh agent for later rounds", saving,
            f"estimated saving, if catching up takes {HANDOFF_TOKENS // 1000}k tokens", "medium",
            "Waking a finished subagent carries its whole old context through every turn of the new round. "
            + (f"After 5 idle minutes its cache has also expired and is written again (${usd:.2f} here)." if usd > 0.01 else ""),
            [f"{r['type']}: {r['fresh_cheaper']} of {r['resumed']} later rounds cheaper fresh, about "
             f"${r['fresh_saving']:.2f}; could read {r['break_even'] // 1000}k tokens to catch up and still break even"
             for r in later],
            "Have each agent end its work with a short handoff file of its own, and brief a new agent from it for the next round. "
            "Wake the old agent only for a quick question right after it finished. Check that review findings don't get worse.",
            "When you launch a subagent, give it its own handoff path that no other agent uses, such as "
            "`<run folder>/handoff-<role>-<number>.md`. Before it finishes, it writes there: decisions and why, files "
            "changed, open points, commands to verify. If it can't write files, it ends its report with these notes and "
            "you save them to that path. For any further round, launch a NEW agent of the same type and give it the "
            "earlier handoff path plus the new request. Message the finished agent instead only if it ended less than 5 "
            "minutes ago and the follow-up is small.")
    usd, ev = rows_for("user_away", "slow_tool")
    if usd / total > 0.01:
        add("long_pauses", "Hand off before long pauses", usd, "measured", "low",
            "The main conversation's cache expires after an hour idle; the next message re-writes all of it.", ev,
            "Before leaving a large session, run /compact or have the orchestrator write its state to a file and "
            "continue in a new session. Run very slow commands in the background.")
    usd, ev = rows_for("limit_pause")
    if usd / total > 0.01:
        add("limit_pauses", "Plan large runs around the usage limit", usd, "measured", "none",
            "Runs that hit the limit resumed with cold caches, for every agent that was open.", ev,
            "Check the 5-hour window before starting a large run, and let agents write handoff files so work can resume "
            "in fresh contexts.")
    usd, ev = rows_for("model_switch", "prefix_changed")
    if usd / total > 0.01:
        add("stable_prefix", "Keep model and tools fixed within a session", usd, "measured", "none",
            "Changing the model or the tool set mid-session voids the cache.", ev,
            "Pick the model and MCP servers before starting; switch right after /compact or /clear.")

    # 2. files several agents read
    hot = Counter(f["path"] for d in runs for f in d["shared_files"])
    common = [p for p, c in hot.most_common(10) if c >= max(1, n / 2)]
    if common and spent("cross_dup") / total > 0.01:
        add("context_pack", "Give subagents a shared context pack", spent("cross_dup"), "upper bound", "low",
            f"In at least half of the last {n} runs, three or more agents read these files.", common,
            "Have the orchestrator write one context-pack.md with the relevant excerpts and line ranges, and tell every "
            "subagent to read it before exploring. Agents still pay to read the pack, so only trimmed content saves money.")

    # 3. big files read whole, and files that grow run over run
    sizes = defaultdict(list)
    for d in runs:
        for p, v in d["file_sizes"].items():
            sizes[p].append((d["summary"]["start"] or "", v["tokens"], v["agents"]))
    big = []
    for p, rows in sizes.items():
        rows.sort()
        avg = sum(r[1] for r in rows) / len(rows)
        if avg > 4000 and len(rows) >= max(1, n / 2):
            big.append((avg * max(r[2] for r in rows), p, int(avg), rows[-1][1] - rows[0][1], max(r[2] for r in rows)))
    big.sort(reverse=True)
    if big and spent("oversize") / total > 0.005:
        grows = any(b[3] > 500 for b in big)
        add("split_big_files", "Stop reading large files whole", spent("oversize"), "upper bound", "low",
            "These files are read whole in at least half of the runs"
            + (", and some grow from run to run, so every run costs more than the last." if grows else "."),
            [f"{p}: ~{avg:,} tokens, up to {k} agents" + (f", +{g:,} tokens since the first run" if g > 500 else "")
             for _, p, avg, g, k in big[:8]],
            "Split guideline and memory files by topic behind a short index, and read only the matching section. Cap "
            "files that grow: merge or retire entries on each update.")

    # 4. very long contexts
    usd = spent("context_bloat")
    if usd / total > 0.01:
        cnt = Counter(t for d in runs for t in {a["type"] for a in d["agents"] if a["peak_ctx"] > PEAK_CTX_WARN})
        add("split_phases", "Restart long-lived agents between phases", usd, "upper bound", "medium",
            "Every turn re-reads the whole context. This counts only the part above 150k tokens.",
            [f"{t}: over 150k in {c} of {n} sessions" for t, c in cnt.most_common()],
            "End a phase with a written handoff and start a fresh agent for the next one. Watch review findings.")

    # 5. raw transcript reads
    if spent("transcript_read") > 0:
        add("handoff_files", "Pass handoff files, not raw transcripts", spent("transcript_read"), "upper bound", "none",
            "Some agents read .jsonl session transcripts, which are mostly JSON metadata.", [],
            "Have the orchestrator write the task, issue or review text to a file and pass its path.")

    # 6. checker roles on the largest model
    types = defaultdict(lambda: [0.0, Counter()])
    for d in runs:
        for a in d["agents"]:
            if a["type"] not in ("main", "(compaction)"):
                types[a["type"]][0] += a["usd"]
                types[a["type"]][1][a["model"]] += 1
    cands = [(u, t) for t, (u, models) in types.items()
             if u / total >= 0.01 and all("opus" in (m or "") or "fable" in (m or "") for m in models)
             and any(k in t for k in ("test", "gap", "check", "explore", "retro", "lint"))]
    if cands:
        cands.sort(reverse=True)
        add("model_routing", "Try a smaller model for checker roles", sum(u for u, _ in cands) * 0.5,
            "assumes half the token price and equal token use", "unknown: measure",
            "These roles run on the largest model and mostly verify work.",
            [f"{t}: {u / total:.0%} of cost" for u, t in cands],
            "Set `model: sonnet` for one of them for a few runs and keep it only if its findings match the baseline.")
    out.sort(key=lambda x: -x["impact"])
    return out


def improve_prompt(report):
    """Markdown prompt to hand to Claude Code to apply the suggestions."""
    lines = [f"# Token tuning for workflow `{report['workflow']}`", "",
             f"cctune analyzed the recent runs of this workflow ({report['runs']} in total). "
             "Apply the changes below to the workflow's skill and agent definition files. Rules:", "",
             "- Never weaken a quality gate, guideline, test or review step. The goal is the same outcome for less.",
             "- Keep each change small and explain it.",
             "- Skip any suggestion that would remove information an agent needs to decide correctly.",
             "- Amounts marked \"upper bound\" are what the pattern costs today, not a promised saving. "
             "Suggestions can overlap, so don't add them up.", ""]
    for i, s in enumerate(report["suggestions"], 1):
        lines += [f"## {i}. {s['title']}", "",
                  f"${s['usd']:.2f}, {s['impact']:.1%} of these runs ({s['basis']}). Risk: {s['risk']}.", "", s["why"], ""]
        lines += [f"- {e}" for e in s["evidence"]]
        lines += ["", f"**Change:** {s['action']}", ""]
        if s.get("snippet"):
            lines += ["Instruction to add to the orchestrator, adapted to its style:", "", "> " + s["snippet"], ""]
    if not report["suggestions"]:
        lines.append("Nothing stands out in the recent runs.")
    return "\n".join(lines)
