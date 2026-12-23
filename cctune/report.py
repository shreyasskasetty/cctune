"""`cctune report`: where the money went, what to change first, and how the agents work together.

Plain Markdown, so it reads well in a terminal, a file or an issue. With share=True it holds no
names, titles, paths or text from the user's work, only counts, costs and generic role names.
"""

import os
from collections import defaultdict

from .agentmap import HANDOFF_TOKENS
from .analyze import suggestions, workflow_report

BUILTIN_AGENTS = {"main", "(compaction)", "general-purpose", "claude", "Explore", "Plan", "web-fetch",
                  "claude-code-guide", "statusline-setup", "subagent"}
KINDS_OF_ROLE = [(("test",), "tester"), (("gap", "check", "verif"), "checker"), (("critic", "review", "judge"), "reviewer"),
                 (("explore", "research", "search"), "explorer"), (("plan", "architect"), "planner"),
                 (("implement", "code", "coder", "develop", "engineer"), "coder"), (("retro",), "retro"), (("lint",), "linter")]


def _usd(v):
    return f"${v:,.0f}" if v >= 100 else f"${v:.2f}"


def _n(n, word):
    return f"{n} {word}{'' if n == 1 else 's'}"


def _bar(share, width=20):
    return "█" * max(1 if share > 0.005 else 0, round(share * width))


def anonymize(details):
    """Copies of sessions with everything identifying removed. Built from an allow-list of fields."""
    roles, flows = {}, {}

    def role(t):
        if t in BUILTIN_AGENTS:
            return t
        if t not in roles:  # keep what kind of agent it is, not its name
            kind = next((k for words, k in KINDS_OF_ROLE if any(w in t.lower() for w in words)), "role")
            roles[t] = f"{kind}-{sum(r.startswith(kind + '-') for r in roles.values()) + 1}"
        return roles[t]

    out = []
    for d in details:
        s = d["summary"]
        wf = s["workflow"]
        if wf != "(no skill)":
            wf = flows.setdefault(wf, f"workflow-{len(flows) + 1}")
        out.append({
            "summary": {**{k: s[k] for k in ("usd", "waste_usd", "waste_pct", "potential_usd", "potential_pct", "start",
                                             "n_agents", "peak_ctx", "turns", "tokens", "check",
                                             "usd_by_model")},
                        "id": "", "title": "", "workflow": wf},
            "agents": [{**{k: a[k] for k in ("usd", "waste_usd", "turns", "peak_ctx", "flags", "rebuilds", "model")},
                        "type": role(a["type"])} for a in d["agents"]],
            "findings": [{"rule": f["rule"], "usd": f["usd"]} for f in d["findings"]],
            "shared_files": [], "file_sizes": {},
            "rounds": [{**{k: v for k, v in r.items() if k not in ("agent_id", "description")},
                        "type": role(r["type"]), "by": role(r["by"])} for r in d["rounds"]],
        })
    return out


def pick_workflow(details):
    """The workflow that spent the most on subagents."""
    spent = defaultdict(float)
    for d in details:
        spent[d["summary"]["workflow"]] += sum(r["usd"] for r in d["rounds"])
    best = max(spent, key=spent.get, default=None)
    return best if best is not None and spent[best] > 0 else None


def definition_files(details, workflow):
    """Where a workflow is defined, if its files are in the usual places."""
    found = []
    name = workflow.split(":")[-1]
    for root in {d["summary"]["cwd"] for d in details if d["summary"]["workflow"] == workflow and d["summary"]["cwd"]}:
        for base in (os.path.join(root, ".claude"), os.path.expanduser("~/.claude")):
            for p in (os.path.join(base, "skills", name, "SKILL.md"), os.path.join(base, "commands", name + ".md")):
                if os.path.isfile(p) and p not in found:
                    found.append(p)
    return [p.replace(os.path.expanduser("~"), "~") for p in found]


def render_map(m):
    lines = [f"main {'.' * 25} {m['main_share']:>4.0%}  {_usd(m['main_usd'])}"]
    into = {}
    for e in m["edges"]:
        into.setdefault(e["to"], []).append(e)
    for i, r in enumerate(m["roles"]):
        es = into.get(r["type"], [])
        calls = f"{sum(e['launches'] for e in es)} started, {sum(e['messages'] for e in es)} woken again"
        other = sorted({e["from"] for e in es} - {"main"})
        name = r["type"][:24]
        lines.append(f"{'└─' if i == len(m['roles']) - 1 else '├─'} {name} {'.' * (26 - len(name))} {r['share']:>4.0%}  "
                     f"{_usd(r['usd']):<8} {calls}" + (f" (by {', '.join(other)})" if other else ""))
    return lines


def build(details, days=None, workflow=None, share=False):
    """The report as Markdown, or None if there is nothing to report."""
    details = [d for d in details if d["summary"]["usd"] > 0]
    if workflow:
        details = [d for d in details if d["summary"]["workflow"] == workflow]
    if not details:
        return None
    if share:
        details = anonymize(details)
        workflow = details[0]["summary"]["workflow"] if workflow else None
    S = [d["summary"] for d in details]
    usd, waste = sum(s["usd"] for s in S), sum(s["waste_usd"] for s in S)
    n_sub = sum(a["type"] not in ("main", "(compaction)") for d in details for a in d["agents"])
    fixes = suggestions(details)
    top = pick_workflow(details)
    period = f"in the last {days} days" if days else "so far"

    out = ["# cctune report", "",
           f"**{_usd(usd)}** of usage at API prices {period}: {_n(len(S), 'session')}, {_n(n_sub, 'subagent')}. "
           f"**{_usd(waste)}** ({waste / usd:.0%}) went to work that was paid for twice."]
    if fixes:
        out += [f"The first thing to change: **{fixes[0]['title'].lower()}** (about {_usd(fixes[0]['usd'])})."]
    out.append("")

    out += ["## What to change first", ""]
    if not fixes:
        out += ["Nothing stands out. Your sessions reuse their cache well and contexts stay small.", ""]
    for i, f in enumerate(fixes[:3], 1):
        out += [f"### {i}. {f['title']}", "", f"{_usd(f['usd'])}, {f['impact']:.0%} of spending ({f['basis']}). "
                f"Risk to quality: {f['risk']}.", "", f["why"], ""]
        out += [f"- {e}" for e in f["evidence"][:4]] + ([""] if f["evidence"] else [])
        out += [f"**Do this:** {f['action']}", ""]
        if f.get("snippet"):
            where = definition_files(details, top) if top and not share else []
            out += [f"Add this to your orchestrator's instructions{' (`' + '`, `'.join(where) + '`)' if where else ''}:",
                    "", "> " + f["snippet"], ""]
    if len(fixes) > 1:
        out += ["These overlap, so don't add the amounts up."
                + (f" {len(fixes) - 3} smaller suggestions are in `cctune suggest`." if len(fixes) > 3 else ""), ""]

    if top:
        rep = workflow_report(details, top)
        m = rep["map"]
        label = "sessions started without a skill" if top == "(no skill)" else f"`{top}`"
        out += [f"## How your agents work together: {label}", "",
                f"Last {_n(m['runs'], 'run')} with subagents, {_usd(m['usd'])} in total.", "", "```", *render_map(m), "```", ""]
        shown = {f["id"] for f in fixes[:3]}
        notes = [x for x in m["notes"] if not (x["kind"] == "rounds" and "fresh_agents" in shown)][:6]
        if notes:
            out += [f"- {x['text']}" for x in notes] + [""]

    by_model = defaultdict(float)
    for s in S:
        for model, v in s["usd_by_model"].items():
            by_model[model.replace("claude-", "")] += v
    out += ["## Spending by model", "", "```"]
    for model, v in sorted(by_model.items(), key=lambda x: -x[1])[:6]:
        out.append(f"{model:16} {_usd(v):>8}  {v / usd:>4.0%}  {_bar(v / usd)}")
    out += ["```", "", "## How sure is this?", ""]
    checks = [s["check"] for s in S if s["check"]]
    if checks:
        r, o = sum(c["reported"] for c in checks), sum(c["ours"] for c in checks)
        out.append(f"- Costs: within {abs(o / r - 1):.1%} of Claude Code's own totals, in the {len(checks)} sessions that record one.")
    out += ["- \"Paid for twice\" is measured from the transcripts. Avoiding it isn't free, so expect to save less.",
            f"- Fresh-agent savings are estimates. They assume a new agent needs {HANDOFF_TOKENS // 1000}k tokens to catch up, and "
            "don't count extra thinking it may do.",
            "- cctune can't see whether the result was right. After a change, run `cctune mark` and later `cctune compare`, "
            "and keep checking the work.", ""]
    if share:
        out += ["*Anonymized: role and workflow names are replaced; no paths, titles, prompts or code are included.*", ""]
    return "\n".join(out)
