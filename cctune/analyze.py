"""Turn parsed agents into session summaries, findings and workflow suggestions."""

import os
from collections import Counter, defaultdict

PEAK_CTX_WARN = 150_000


def _short(p, root):
    if root and p.startswith(root.rstrip("/") + "/"):
        return p[len(root.rstrip("/")) + 1:]
    return p.replace(os.path.expanduser("~"), "~")


def _cmd(ev):
    inp = ev.get("input") or {}
    s = inp.get("command") or inp.get("file_path") or inp.get("pattern") or inp.get("description") or ""
    return " ".join(str(s).split())[:160]


def analyze_session(sid, agents, project_dir=None):
    main = agents[0]
    root = main.get("cwd")

    # cross-agent duplicate reads: a file another agent of this session already read
    first_reader = {}
    for a in agents:
        for ev in a["events"]:
            for p in ev.get("paths", [])[:1]:
                cur = first_reader.get(p)
                if cur is None or (ev["ts"] or "") < cur[1]:
                    first_reader[p] = (a["agent_id"], ev["ts"] or "")
    readers = defaultdict(set)
    for a in agents:
        for ev in a["events"]:
            for p in ev.get("paths", [])[:1]:
                readers[p].add(a["agent_id"])
                if ev["kind"] is None and first_reader[p][0] != a["agent_id"] and len(agents) > 1:
                    ev["kind"] = "cross_dup"
                    ev["avoidable"] = ev["cost"]

    W_tot = sum(a["weighted"] for a in agents)
    agent_rows = []
    findings = []
    for a in agents:
        kinds = defaultdict(lambda: [0, 0.0])
        for ev in a["events"]:
            if ev["kind"]:
                kinds[ev["kind"]][0] += 1
                kinds[ev["kind"]][1] += ev["avoidable"]
        avoid = sum(ev["avoidable"] for ev in a["events"])
        top_carry = sorted(a["events"], key=lambda e: -e["cost"])[:8]
        tok = a["tokens"]
        denom = tok["input"] + tok["cache_write"] + tok["cache_read"]
        step = max(1, len(a["ctx_series"]) // 60)
        agent_rows.append({
            "agent_id": a["agent_id"], "type": a["type"], "description": a["description"],
            "model": a["model"], "turns": a["turns"], "tokens": tok, "weighted": a["weighted"],
            "usd": a["usd_total"], "usd_by_kind": a["usd"],
            "avoidable_usd": a["usd_total"] * (avoid / a["weighted"]) if a["weighted"] else 0,
            "avoidable": avoid, "first_ctx": a["first_ctx"], "peak_ctx": a["peak_ctx"],
            "cache_hit": tok["cache_read"] / denom if denom else 0,
            "ctx_series": a["ctx_series"][::step] + ([a["ctx_series"][-1]] if a["ctx_series"] else []),
            "compactions": len(a["compactions"]), "tool_calls": a["tool_calls"], "errors": a["errors"],
            "waste": {k: {"count": v[0], "cost": v[1]} for k, v in kinds.items()},
            "top_carry": [{"tool": e["tool"], "target": _short(_cmd(e), root), "tokens": e["tokens"],
                           "carry_turns": e["carry_turns"], "cost": e["cost"], "kind": e["kind"]}
                          for e in top_carry],
        })
        label = f"{a['type']}" + (f" ({a['description']})" if a.get("description") else "")
        if a["peak_ctx"] > PEAK_CTX_WARN:
            findings.append({"rule": "context_bloat", "agent": label, "cost": a["weighted"] * 0.3,
                             "detail": f"context grew {a['first_ctx'] // 1000}k → {a['peak_ctx'] // 1000}k over "
                                       f"{a['turns']} turns; every turn re-reads all of it"})
        rr = kinds.get("reread")
        if rr and rr[0]:
            findings.append({"rule": "reread", "agent": label, "cost": rr[1],
                             "detail": f"{rr[0]} re-reads of unchanged files"})
        ov = kinds.get("oversize")
        if ov and ov[0]:
            big = [e for e in a["events"] if e["kind"] == "oversize"]
            big.sort(key=lambda e: -e["chars"])
            findings.append({"rule": "oversize", "agent": label, "cost": ov[1],
                             "detail": f"{ov[0]} whole-file dumps/outputs >4k tokens, e.g. "
                                       f"`{_short(_cmd(big[0]), root)[:90]}` ({big[0]['tokens']:,} tok)"})
        tr = [e for e in a["events"] if e.get("transcript_read")]
        if tr:
            findings.append({"rule": "transcript_read", "agent": label, "cost": sum(e["cost"] for e in tr),
                             "detail": f"read raw .jsonl session transcripts {len(tr)}x; pass a handoff file instead"})
        if a["errors"]:
            n = sum(a["errors"].values())
            if n >= 3:
                findings.append({"rule": "tool_errors", "agent": label, "cost": 0,
                                 "detail": f"{n} failed tool calls: {a['errors']}"})

    shared = sorted(((p, len(r)) for p, r in readers.items() if len(r) >= 3), key=lambda x: -x[1])
    if shared:
        cd = sum(ev["avoidable"] for a in agents for ev in a["events"] if ev["kind"] == "cross_dup")
        findings.append({"rule": "cross_dup", "agent": "session", "cost": cd,
                         "detail": f"{len(shared)} files read by ≥3 agents, e.g. "
                                   + ", ".join(f"{os.path.basename(p)} ({n})" for p, n in shared[:5])})
    findings.sort(key=lambda f: -f["cost"])

    tot = Counter()
    daily = defaultdict(Counter)
    daily_usd = defaultdict(Counter)
    hourly_usd = Counter()
    usd_kind = Counter()
    limit_hits = []
    for a in agents:
        tot.update(a["tokens"])
        usd_kind.update(a["usd"])
        hourly_usd.update(a["hourly_usd"])
        limit_hits += [dict(h, agent=a["type"]) for h in a["limit_hits"]]
        for d, v in a["daily"].items():
            daily[d].update(v)
        for d, v in a["daily_usd"].items():
            daily_usd[d].update(v)
    usd_total = sum(usd_kind.values())
    denom = tot["input"] + tot["cache_write"] + tot["cache_read"]
    avoid_total = sum(r["avoidable"] for r in agent_rows)
    # files read per run with size, for cross-run trend (e.g. a growing PATTERNS.md)
    file_reads = defaultdict(lambda: {"agents": 0, "max_tokens": 0})
    for p, r in readers.items():
        file_reads[_short(p, root)]["agents"] = len(r)
    for a in agents:
        for ev in a["events"]:
            if ev.get("whole") and ev.get("paths"):
                k = _short(ev["paths"][0], root)
                file_reads[k]["max_tokens"] = max(file_reads[k]["max_tokens"], ev["tokens"])

    summary = {
        "id": sid,
        "project": os.path.basename(root) if root else (project_dir or "?"),
        "cwd": root,
        "title": main.get("title") or (main.get("first_prompt") or "")[:80],
        "prompt": main.get("first_prompt"),
        "workflow": main.get("skill") or "(no skill)",
        "start": min((a["start"] for a in agents if a["start"]), default=None),
        "end": max((a["end"] for a in agents if a["end"]), default=None),
        "version": main.get("version"),
        "n_agents": len(agents),
        "turns": sum(a["turns"] for a in agents),
        "tokens": dict(tot),
        "weighted": W_tot,
        "avoidable": avoid_total,
        "avoidable_pct": avoid_total / W_tot if W_tot else 0,
        "usd": usd_total,
        "usd_by_kind": dict(usd_kind),
        "avoidable_usd": sum(r["avoidable_usd"] for r in agent_rows),
        "limit_hits": limit_hits,
        "hourly_usd": dict(hourly_usd),
        "daily_usd": {d: dict(v) for d, v in daily_usd.items()},
        "peak_ctx": max((a["peak_ctx"] for a in agents), default=0),
        "cache_hit": tot["cache_read"] / denom if denom else 0,
        "models": dict(Counter(a["model"] for a in agents if a["model"])),
        "n_findings": len(findings),
        "daily": {d: dict(v) for d, v in daily.items()},
    }
    detail = {"summary": summary, "agents": agent_rows, "findings": findings[:25],
              "shared_files": [{"path": _short(p, root), "agents": n} for p, n in shared[:30]],
              "file_reads": dict(file_reads)}
    return summary, detail


# ---------------------------------------------------------------- workflows
def workflow_report(details, workflow, last_n=12):
    runs = [d for d in details if d["summary"]["workflow"] == workflow and d["summary"]["weighted"] > 0]
    runs.sort(key=lambda d: d["summary"]["start"] or "")
    trend = [{"id": d["summary"]["id"], "start": d["summary"]["start"], "title": d["summary"]["title"],
              "weighted": d["summary"]["weighted"], "avoidable_pct": d["summary"]["avoidable_pct"],
              "usd": d["summary"].get("usd", 0),
              "n_agents": d["summary"]["n_agents"], "peak_ctx": d["summary"]["peak_ctx"]} for d in runs]
    recent = runs[-last_n:]
    sugg = suggestions(recent) if recent else []
    by_type = defaultdict(list)
    for d in recent:
        for a in d["agents"]:
            by_type[a["type"]].append(a)
    agent_types = []
    for t, rows in by_type.items():
        n = len(rows)
        agent_types.append({
            "type": t, "runs": n,
            "avg_weighted": sum(r["weighted"] for r in rows) / n,
            "avg_usd": sum(r.get("usd", 0) for r in rows) / n,
            "avg_turns": sum(r["turns"] for r in rows) / n,
            "avg_peak": sum(r["peak_ctx"] for r in rows) / n,
            "avoidable_pct": (sum(r["avoidable"] for r in rows) / max(1, sum(r["weighted"] for r in rows))),
            "models": dict(Counter(r["model"] for r in rows)),
        })
    agent_types.sort(key=lambda x: -x["avg_weighted"] * x["runs"])
    return {"workflow": workflow, "runs": len(runs), "trend": trend, "agent_types": agent_types,
            "suggestions": sugg}


def suggestions(runs):
    """Rank concrete config changes from recurring waste across runs of one workflow."""
    out = []
    n = len(runs)
    tot_w = sum(d["summary"]["weighted"] for d in runs) or 1

    def share(rule):
        return sum(f["cost"] for d in runs for f in d["findings"] if f["rule"] == rule) / tot_w

    # 1. files every agent reads -> shared context pack
    hot = Counter()
    for d in runs:
        for f in d["shared_files"]:
            hot[f["path"]] += 1
    common = [p for p, c in hot.most_common(15) if c >= max(1, n // 2)]
    s = share("cross_dup")
    if common and s > 0.02:
        out.append({
            "id": "context_pack", "title": "Hand subagents a shared context pack",
            "impact": s, "risk": "low",
            "why": f"In {n} recent runs, these files were re-read by 3+ agents in the same session.",
            "evidence": common[:10],
            "action": "Have the orchestrator write one context-pack.md (relevant excerpts with line ranges, "
                      "sibling-file pointers, contracts) once, and tell every subagent to read it before "
                      "exploring; subagents fetch only what the pack lacks.",
        })

    # 2. big files read whole, and files that grow run over run
    sizes = defaultdict(list)
    for d in runs:
        for p, v in d["file_reads"].items():
            if v["max_tokens"]:
                sizes[p].append((d["summary"]["start"] or "", v["max_tokens"], v["agents"]))
    big = []
    for p, rows in sizes.items():
        rows.sort()
        avg = sum(r[1] for r in rows) / len(rows)
        growth = rows[-1][1] - rows[0][1] if len(rows) > 1 else 0
        if avg > 3000 and len(rows) >= max(1, n // 2):
            big.append((p, int(avg), growth, max(r[2] for r in rows)))
    big.sort(key=lambda x: -x[1] * x[3])
    if big:
        growing = [b for b in big if b[2] > 500]
        out.append({
            "id": "split_big_files", "title": "Stop reading large files whole",
            "impact": share("oversize") or 0.02, "risk": "low",
            "why": "These files are read whole in most runs (avg tokens, max agents per run)"
                   + ("; some grow run over run, so cost rises every time the workflow 'learns'." if growing else "."),
            "evidence": [f"{p}: ~{a:,} tok, up to {k} agents" + (f", +{g:,} tok since first run" if g > 500 else "")
                         for p, a, g, k in big[:8]],
            "action": "Split memory/guideline files by topic with a short index and read only matching sections; "
                      "cap growing memory files (merge or retire entries on each update); in agent prompts, prefer "
                      "`grep -n` then line ranges over `cat`.",
        })

    # 3. long-lived agents with bloated context
    bloat = Counter()
    for d in runs:
        for t in {a["type"] for a in d["agents"] if a["peak_ctx"] > PEAK_CTX_WARN}:
            bloat[t] += 1
    if bloat:
        out.append({
            "id": "split_phases", "title": "Restart long-lived agents between phases",
            "impact": share("context_bloat") * 0.5, "risk": "medium",
            "why": "These agent types often exceed 150k context; each later turn re-pays everything read earlier.",
            "evidence": [f"{t}: over 150k in {c}/{n} runs" for t, c in bloat.most_common()],
            "action": "End the phase with a written handoff (analysis.md / decisions.md) and start a fresh agent "
                      "for the next phase instead of continuing the same one. A/B test: watch critic findings.",
        })

    # 4. re-reads within an agent
    s = share("reread")
    if s > 0.01:
        out.append({
            "id": "no_rereads", "title": "Avoid re-reading unchanged files",
            "impact": s, "risk": "low",
            "why": "Agents re-read files they had not edited and that were still in context.",
            "evidence": [], "action": "Enable the cctune live hook in advise mode; it nudges the agent on a re-read.",
        })

    # 5. raw transcript reads
    if share("transcript_read") > 0:
        out.append({
            "id": "handoff_files", "title": "Pass handoff files, not raw transcripts",
            "impact": share("transcript_read"), "risk": "none",
            "why": "Some agents read .jsonl session transcripts, which are mostly JSON noise.",
            "evidence": [], "action": "Have the orchestrator write task/issue/review text to a scratch file and pass its path.",
        })

    # 6. single-model pipelines: candidates for routing experiments
    types = defaultdict(lambda: [0, 0.0, Counter()])
    for d in runs:
        for a in d["agents"]:
            if a["type"] != "main":
                types[a["type"]][0] += 1
                types[a["type"]][1] += a["weighted"]
                types[a["type"]][2][a["model"]] += 1
    cands = [(t, v[1] / tot_w) for t, v in types.items()
             if v[2] and all("opus" in (m or "") or "fable" in (m or "") for m in v[2])
             and any(k in t for k in ("test", "gap", "check", "explore", "retro", "lint"))
             and v[1] / tot_w >= 0.01]
    if cands:
        cands.sort(key=lambda x: -x[1])
        out.append({
            "id": "model_routing", "title": "Try a smaller model for verification-style agents",
            "impact": sum(c[1] for c in cands) * 0.5, "risk": "unknown — measure",
            "why": "Every agent runs on the largest model. Checker and tester roles are routing candidates.",
            "evidence": [f"{t}: {sh:.0%} of workflow cost" for t, sh in cands],
            "action": "Set `model: sonnet` in one agent's frontmatter for a few runs; keep it only if its findings "
                      "and test outcomes match the baseline (compare in this dashboard).",
        })
    out.sort(key=lambda x: -x["impact"])
    return out


def improve_prompt(report, files_hint=""):
    """Markdown prompt to hand to Claude Code to apply the suggestions."""
    lines = [f"# Token tuning for workflow `{report['workflow']}`", "",
             f"cctune analyzed the last runs of this workflow ({report['runs']} total). "
             "Apply the changes below to the workflow's skill and agent definition files"
             + (f" ({files_hint})" if files_hint else "") + ". Rules:", "",
             "- Never weaken a quality gate, guideline, test or review step. The goal is the same outcome for fewer tokens.",
             "- Make each change small and explain it in a comment at the top of the diff summary.",
             "- Skip any suggestion that would remove information an agent needs to decide correctly.", ""]
    for i, s in enumerate(report["suggestions"], 1):
        imp = f"{s['impact']:.0%}" if s["impact"] >= 0.005 else "<1%"
        lines += [f"## {i}. {s['title']}  (est. {imp} of cost, risk: {s['risk']})", "",
                  s["why"], ""]
        lines += [f"- {e}" for e in s["evidence"]]
        lines += ["", f"**Change:** {s['action']}", ""]
    return "\n".join(lines)
