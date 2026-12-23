"""The shape of a multi-agent run: who starts whom, in how many rounds, and what each round costs.

A *round* is one stretch of work by a subagent: from its launch, or from a message that woke it after
it had finished, until it reports back.
"""

from collections import defaultdict
from statistics import median

from .parse import epoch

HANDOFF_TOKENS = 20_000  # assumed size of what a fresh agent must read to catch up
CLEAR_MARGIN = 40_000    # call "fresh" cheaper only if it could read this much and still break even


def _turn_usd(tr):
    return sum(tr["usd"].values())


def _fresh_or_resume(agent, i, j):
    """Compare what resuming cost (turns i..j) with starting a new agent of the same type.

    Resuming carries the old context through every turn of the round. A fresh agent pays its own
    start-up again plus whatever it must read to catch up. break_even is how many tokens it could
    read to catch up before it costs as much as resuming did.
    """
    T = agent["turn_rows"]
    end = next((c for c in agent["cuts"] if c > i), len(T))
    n = max(1, min(j, end) - i)
    old, first, birth = T[i - 1]["ctx"], T[i], T[0]
    cached = min(old, first["cr"])
    rp = first["rp"]
    wp = birth["wp"] if birth["cw"] else first["wp"]
    resume = cached * rp + (old - cached) * first["wp"] + old * rp * (n - 1)
    startup = _turn_usd(birth) - birth["usd"]["output"] + birth["ctx"] * rp * (n - 1)
    per_token = wp + rp * (n - 1)
    even = (resume - startup) / per_token if per_token else 0
    return {"break_even": int(even), "saving": resume - startup - HANDOFF_TOKENS * per_token,
            "cheaper": "fresh" if even >= CLEAR_MARGIN else "resume" if even < HANDOFF_TOKENS / 2 else "similar"}


def build_rounds(agents):
    """All subagent rounds of a session in time order."""
    by_id = {a["agent_id"]: a for a in agents}
    launched = {s["id"]: a for a in agents for s in a["sends"] if s["kind"] == "launch"}
    brief = {s["id"]: s["tokens"] for a in agents for s in a["sends"]}
    wakes = defaultdict(list)
    for a in agents:
        for s in a["sends"]:
            if s["kind"] == "message" and s.get("woke") and s["to"] in by_id:
                wakes[s["to"]].append((epoch(s["ts"]) or 0, s["tokens"], a))
    out = []
    for a in agents:
        T = a["turn_rows"]
        if a["agent_id"] in ("main", "model-calls") or not T:
            continue
        times = [epoch(t["ts"]) or 0 for t in T]
        parent = launched.get(a["launch_id"])
        starts = [(0, brief.get(a["launch_id"], 0), parent)]
        for ts, tokens, who in sorted(wakes[a["agent_id"]], key=lambda w: w[0]):
            i = next((k for k, t in enumerate(times) if t >= ts), None)
            if i is not None and i > starts[-1][0]:
                starts.append((i, tokens, who))
        for n, (i, tokens, who) in enumerate(starts):
            j = starts[n + 1][0] if n + 1 < len(starts) else len(T)
            if all(t["inherited"] for t in T[i:j]):
                continue
            t0, t1 = times[i], times[j] if j < len(T) else float("inf")
            reps = [r for r in a["reports"] if t0 <= (epoch(r["ts"]) or 0) < t1]
            rebuild = [r for r in a["rebuilds"] if r["turn"] == i + 1]
            row = {
                "agent_id": a["agent_id"], "type": a["type"], "description": a["description"], "round": n + 1,
                "by": who["type"] if who else "main", "start": T[i]["ts"], "end": T[j - 1]["end"], "turns": j - i,
                "usd": sum(_turn_usd(t) for t in T[i:j]), "ctx_start": T[i]["ctx"], "ctx_end": T[j - 1]["ctx"],
                "brief_tokens": tokens, "report_tokens": reps[-1]["tokens"] if reps else 0,
                "verdict": next((r["verdict"] for r in reversed(reps) if r["verdict"]), None),
                "idle_min": round((times[i] - (epoch(T[i - 1]["end"]) or 0)) / 60, 1) if i else None,
                "rebuild_usd": sum(r["usd"] for r in rebuild),
            }
            if i and not T[i]["inherited"] and not any(c == i for c in a["cuts"]):
                row.update(_fresh_or_resume(a, i, j))
            out.append(row)
    out.sort(key=lambda r: r["start"] or "")
    return out


def _review_loop(rounds, role):
    """Rounds of `role` that gave a verdict, and what other subagents spent after it asked for changes."""
    mine = [r for r in rounds if r["type"] == role and r["verdict"]]
    rework = 0.0
    for k, r in enumerate(mine):
        if r["verdict"] == "changes":
            until = mine[k + 1]["start"] if k + 1 < len(mine) else "9999"
            rework += sum(x["usd"] for x in rounds if x["type"] != role and r["end"] <= x["start"] < until)
    return {"verdicts": len(mine), "changes": sum(r["verdict"] == "changes" for r in mine),
            "review_usd": sum(r["usd"] for r in mine), "rework_usd": rework}


def role_map(runs):
    """Roles, hand-offs between them, and advice, over several runs of one workflow."""
    runs = [d for d in runs if d["rounds"]]
    if not runs:
        return None
    n = len(runs)
    total = sum(d["summary"]["usd"] for d in runs) or 1
    rounds = [r for d in runs for r in d["rounds"]]
    by_role = defaultdict(list)
    for r in rounds:
        by_role[r["type"]].append(r)
    roles = []
    for role, rs in by_role.items():
        later = [r for r in rs if "cheaper" in r]
        fresh = [r for r in later if r["cheaper"] == "fresh"]
        loops = [_review_loop(d["rounds"], role) for d in runs]
        rows = [a for d in runs for a in d["agents"] if a["type"] == role]
        roles.append({
            "type": role, "agents": len(rows), "rounds": len(rs),
            "runs": sum(any(r["type"] == role for r in d["rounds"]) for d in runs),
            "usd": sum(r["usd"] for r in rs), "share": sum(r["usd"] for r in rs) / total,
            "usd_per_round": median(r["usd"] for r in rs),
            "brief_tokens": int(median(r["brief_tokens"] for r in rs)),
            "report_tokens": int(median(r["report_tokens"] for r in rs)),
            "peak_ctx": max((a["peak_ctx"] for a in rows), default=0),
            "dup_usd": sum(a["flags"].get("cross_dup", {}).get("usd", 0) for a in rows),
            "resumed": len(later), "fresh_cheaper": len(fresh),
            "fresh_saving": sum(r["saving"] for r in fresh),
            "break_even": int(median(r["break_even"] for r in fresh)) if fresh else None,
            **{k: sum(x[k] for x in loops) for k in ("verdicts", "changes", "review_usd", "rework_usd")},
        })
    roles.sort(key=lambda r: -r["usd"])
    main = sum(a["usd"] for d in runs for a in d["agents"] if a["type"] in ("main", "(compaction)"))
    edges = defaultdict(lambda: {"launches": 0, "messages": 0})
    for r in rounds:
        edges[r["by"], r["type"]]["launches" if r["round"] == 1 else "messages"] += 1
    return {"runs": n, "usd": total, "main_usd": main, "main_share": main / total, "roles": roles,
            "edges": [{"from": a, "to": b, **v} for (a, b), v in edges.items()],
            "notes": _notes(roles, main / total)}


def _notes(roles, main_share):
    """Plain observations about the design. Each one states the numbers it rests on."""
    out = []
    for r in roles:
        t = r["type"]
        if r["fresh_cheaper"] and r["fresh_saving"] > 0:
            out.append({"role": t, "kind": "rounds", "usd": r["fresh_saving"], "text":
                        f"{t}: in {r['fresh_cheaper']} of {r['resumed']} later rounds, a fresh agent would have cost less "
                        f"than waking the old one. It could read about {r['break_even'] // 1000}k tokens to catch up "
                        "and still break even (median)."})
        if r["verdicts"] >= 3:
            rate = r["changes"] / r["verdicts"]
            tail = (f" The work that followed those verdicts cost ${r['rework_usd']:.2f}." if r["changes"] else
                    " If that holds over more runs, try running it less often or on a smaller model.")
            out.append({"role": t, "kind": "review", "usd": r["review_usd"], "text":
                        f"{t}: asked for changes in {r['changes']} of {r['verdicts']} reviews ({rate:.0%}); "
                        f"the reviews cost ${r['review_usd']:.2f}.{tail}"})
        elif any(k in t.lower() for k in ("check", "critic", "review", "gap", "verif", "judge")) and r["share"] >= 0.02 \
                and r["verdicts"] < r["rounds"] / 2:
            out.append({"role": t, "kind": "no_verdict", "usd": r["usd"], "text":
                        f"{t}: cost ${r['usd']:.2f}, but {r['verdicts'] or 'none'} of its {r['rounds']} reports gave a clear "
                        "verdict, so its effect can't be measured. Have it start each report with "
                        "`Verdict: APPROVED` or `Verdict: CHANGES REQUIRED`."})
        if r["dup_usd"] > 0.05 * r["usd"] and r["dup_usd"] > 0.5:
            out.append({"role": t, "kind": "rediscovery", "usd": r["dup_usd"], "text":
                        f"{t}: ${r['dup_usd']:.2f} of its cost went to lines another agent had already read. "
                        f"Its briefs are about {r['brief_tokens']:,} tokens; excerpts in the brief could replace some reads."})
    if main_share > 0.4:
        out.append({"role": "main", "kind": "main", "usd": 0, "text":
                    f"The orchestrator itself is {main_share:.0%} of the cost. Check whether it reads or writes code that "
                    "a subagent could handle in its own, smaller context."})
    out.sort(key=lambda x: -x["usd"])
    return out
