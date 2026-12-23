"""Parse Claude Code session transcripts (~/.claude/projects/**/*.jsonl).

A session is one top-level ``<id>.jsonl`` plus subagent transcripts in
``<id>/subagents/agent-*.jsonl`` (with a sibling ``.meta.json``), and the calls
Claude Code made to compact the conversation in ``subagents/model-calls/``.

The transcript format is undocumented; unknown records are skipped, never fatal.
"""

import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime
from statistics import median

from .pricing import price_turn, rates
from .reads import CHARS_PER_TOKEN, classify

KINDS = ("input", "cache_write", "cache_read", "output")
OVERSIZE_TOKENS = 6000     # past this, a whole-file dump or command output is "oversize"
REBUILD_MIN_TOKENS = 10_000
PROSE_CPT = 4              # characters per token of prose (briefs, reports); code and logs are denser
DUP_MIN = 0.5              # share of a read's lines already in context before it counts as a re-read

COMMAND_RE = re.compile(r"<command-name>/?([^<\s]+)</command-name>")
LINE_NO = re.compile(r"^\s*\d+(?:\t|→|:|-)")
BUILTIN_COMMANDS = {
    "add-dir", "agents", "btw", "bug", "clear", "compact", "config", "context", "copy", "cost", "doctor",
    "effort", "exit", "export", "fast", "feedback", "help", "hooks", "ide", "init", "login", "logout", "mcp",
    "memory", "model", "output-style", "permissions", "plan", "plugin", "quit", "release-notes", "reload-plugins",
    "remote-control", "rename", "resume", "rewind", "skills", "stats", "status", "statusline", "tasks",
    "terminal-setup", "theme", "upgrade", "usage", "vim",
}


def _records(path):
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    yield r
    except OSError:
        return


def _result_text(content):
    """(text, has_image) of a tool_result."""
    if isinstance(content, str):
        return content, False
    parts, image = [], False
    for c in content if isinstance(content, list) else []:
        if isinstance(c, dict) and c.get("type") == "image":
            image = True
        elif isinstance(c, dict):
            parts.append(c.get("text") if c.get("type") == "text" else json.dumps(c))
        else:
            parts.append(str(c))
    return "\n".join(p or "" for p in parts), image


def epoch(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError):
        return None


def _local_day(ts):
    t = epoch(ts)
    return datetime.fromtimestamp(t).strftime("%Y-%m-%d") if t else None


def _lines(text):
    """{hash of line: chars} for lines long enough to identify content, line numbers removed."""
    out = {}
    for line in text.split("\n"):
        s = LINE_NO.sub("", line).strip()
        if len(s) >= 8:
            out[hash(s)] = len(s)
    return out


def overlap(lines, seen):
    """Share of `lines` (by characters) that is already in `seen`."""
    total = sum(lines.values())
    return sum(n for h, n in lines.items() if h in seen) / total if total else 0.0


def _ctx(u):
    return sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens"))


def _turn(mid, model, usage, ts, inherited=False):
    usd, wp, rp = price_turn(model, usage)
    tr = {"id": mid, "model": model, "ts": ts, "end": ts, "ctx": _ctx(usage), "cr": usage.get("cache_read_input_tokens") or 0,
          "out": usage.get("output_tokens") or 0, "wp": wp, "rp": rp, "inherited": inherited,
          "ttl": 60 if (usage.get("cache_creation") or {}).get("ephemeral_1h_input_tokens") else 5,
          "cw": usage.get("cache_creation_input_tokens") or 0,
          "input": usage.get("input_tokens") or 0, "usd": usd}
    if inherited:  # copied from the session this one continues: already counted there
        tr["usd"] = dict.fromkeys(KINDS, 0.0)
        tr["wp"] = tr["rp"] = 0.0
    return tr


def _tokens(tr):
    if tr["inherited"]:
        return dict.fromkeys(KINDS, 0)
    return {"input": tr["input"], "cache_write": tr["cw"], "cache_read": tr["cr"], "output": tr["out"]}


def _totals(turns):
    tot, usd = Counter(dict.fromkeys(KINDS, 0)), Counter(dict.fromkeys(KINDS, 0.0))
    daily, daily_usd = defaultdict(Counter), defaultdict(Counter)
    log, unknown, by_model = [], set(), Counter()
    for tr in turns:
        tok = _tokens(tr)
        tot.update(tok)
        usd.update(tr["usd"])
        by_model[tr["model"] or "?"] += sum(tr["usd"].values())
        d = _local_day(tr["ts"])
        if d and not tr["inherited"]:
            daily[d].update(tok)
            daily_usd[d].update(tr["usd"])
        if tr["model"] and tr["model"] != "<synthetic>" and rates(tr["model"])[1] is None:
            unknown.add(tr["model"])
        if not tr["inherited"]:
            log.append([tr["id"], epoch(tr["ts"]), sum(tr["usd"].values())])
    return {"tokens": dict(tot), "usd": dict(usd), "usd_total": sum(usd.values()),
            "daily": {d: dict(v) for d, v in daily.items()}, "daily_usd": {d: dict(v) for d, v in daily_usd.items()},
            "usd_by_model": {k: v for k, v in by_model.items() if v}, "turn_log": log, "unknown_models": sorted(unknown)}


_NO = r"not (?:yet )?(?:ready|approved)|changes? (?:are )?(?:required|needed|requested)|reject|fail|blocked"
_YES = r"approved?\b|ready|pass(?:ed|es)?\b|lgtm|no blockers"


def _report(ts, text):
    return {"ts": ts, "tokens": int(len(text) / PROSE_CPT), "verdict": verdict(text)}


def verdict(text):
    """"changes" or "approved" if a report states a verdict near its top or end, else None. Never guesses from tone."""
    return _verdict(text[:1200]) or (_verdict(text[-300:]) if len(text) > 1200 else None)


def _verdict(text):
    head = re.sub(r"[*_`#]", "", text)
    m = re.search(r"\bverdict\b", head, re.I)
    if m:
        near = head[m.end(): m.end() + 80]
        hits = [(x.start(), v) for rx, v in ((_NO, "changes"), (_YES, "approved")) for x in [re.search(rx, near, re.I)] if x]
        if hits:
            return min(hits, key=lambda h: (h[0], h[1] != "changes"))[1]
    m = re.search(r"\b(?:(CHANGES (?:REQUIRED|NEEDED|REQUESTED)|NOT READY|NOT APPROVED|REJECTED)|(APPROVED?|READY|LGTM))\b", head[:300])
    return ("changes" if m.group(1) else "approved") if m else None


def parse_agent(path, agent_id="main", meta=None, cwd_hint=None, skip_ids=()):
    meta = meta or {}
    turns, by_id, calls = [], {}, {}
    ops = []          # ("write", path) / ("run", command) / ("result", event), in transcript order
    boundaries = []   # number of turns when the context was cut (compaction or context editing)
    n_compactions = 0
    between = defaultdict(set)  # turn count -> what happened before the next turn
    tool_calls, errors = Counter(), Counter()
    limit_hits, cost_states, commands = [], [], []
    cwd, title, version, first_prompt = cwd_hint, None, None, None
    first_ts = last_ts = None
    prompts = interrupts = 0
    sends, reports, last_text = [], [], ""  # work handed to other agents; what this agent reported back

    for r in _records(path):
        ts, t = r.get("timestamp"), r.get("type")
        if ts:
            first_ts, last_ts = first_ts or ts, ts
        cwd = cwd or r.get("cwd")
        version = r.get("version") or version
        m = r.get("message") if isinstance(r.get("message"), dict) else {}
        if t == "ai-title":
            title = r.get("aiTitle") or title
        elif t == "cost-state":
            cost_states.append({"start": (r.get("startTime") or 0) / 1000, "at": epoch(last_ts),
                                "usd": r.get("totalCostUSD") or 0})
        elif t == "system" and r.get("subtype") == "compact_boundary":
            boundaries.append(len(turns))
            n_compactions += 1
        elif t == "assistant" and r.get("isApiErrorMessage"):
            q = r.get("quotaLimits") or (r.get("apiErrorParams") or {}).get("rate_limit_info")
            if q or r.get("error") == "rate_limit":
                q = q or {}
                between[len(turns)].add("limit")
                limit_hits.append({"ts": ts, "type": q.get("rateLimitType"), "resets_at": q.get("resetsAt"),
                                   "status": q.get("status"), "overage": q.get("overageStatus"),
                                   "error": r.get("apiError") or r.get("error")})
        elif t == "assistant":
            mid, u = m.get("id") or r.get("uuid"), m.get("usage")
            if u:  # one response spans several records; the last one has the final usage
                tr = _turn(mid, m.get("model"), u, ts, mid in skip_ids)
                if mid in by_id:
                    tr["ts"] = by_id[mid]["ts"]
                    by_id[mid].update(tr)
                else:
                    by_id[mid] = tr
                    turns.append(tr)
            elif mid not in by_id:
                continue
            for c in m.get("content") or []:
                if isinstance(c, dict) and c.get("type") == "text":
                    last_text = c.get("text") or last_text
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    name, inp = c.get("name"), c.get("input") if isinstance(c.get("input"), dict) else {}
                    tool_calls[name] += 1
                    info = classify(name, inp, r.get("cwd") or cwd)
                    calls[c.get("id")] = (name, inp, info, ts)
                    if name in ("Agent", "Task", "SendMessage"):
                        body = str(inp.get("prompt") or inp.get("message") or "")
                        sends.append({"kind": "message" if name == "SendMessage" else "launch", "id": c.get("id"),
                                      "ts": ts, "to": str(inp.get("to") or ""), "tokens": int(len(body) / PROSE_CPT)})
                    elif name == "SubagentHandback":
                        reports.append(_report(ts, max((str(v) for v in inp.values()), key=len, default="")))
                    ops += [("write", p) for p in (info or {}).get("writes", [])]
                    if name == "Bash" and not (info and info["pure"]):
                        ops.append(("run", inp.get("command") or ""))
        elif t == "user":
            content = m.get("content")
            blocks = content if isinstance(content, list) else [{"type": "text", "text": content or ""}]
            for c in blocks:
                if not isinstance(c, dict):
                    continue
                if c.get("type") == "tool_result":
                    name, inp, info, t0 = calls.get(c.get("tool_use_id"), ("?", {}, None, None))
                    text, image = _result_text(c.get("content"))
                    res = r.get("toolUseResult")
                    if name in ("Agent", "Task", "SendMessage") and isinstance(res, dict):
                        for x in sends:
                            if x["id"] == c.get("tool_use_id"):
                                x["to"] = res.get("agentId") or res.get("resumedAgentId") or x["to"]
                                x["woke"] = bool(res.get("resumedAgentId"))  # the agent had finished before
                    err = bool(c.get("is_error"))
                    errors[name] += err
                    if t0 and ts and (epoch(ts) or 0) - (epoch(t0) or 0) > 240:
                        between[len(turns)].add("slow_tool")
                    if "[Request interrupted by user" in text or "doesn't want to proceed" in text:
                        interrupts += 1
                    ops.append(("result", {"turn": len(turns), "chars": len(text), "image": image, "tool": name,
                                           "input": inp, "ts": ts, "error": err, "info": info,
                                           "lines": _lines(text) if info and info["paths"] else {},
                                           "digest": hash(text)}))
                elif c.get("type") == "text" and not r.get("isCompactSummary"):
                    text = (c.get("text") or "").strip()
                    if text.startswith("[Request interrupted by user"):
                        interrupts += 1
                        continue
                    if text and (agent_id != "main" or not r.get("isMeta")):
                        between[len(turns)].add("message")
                    if r.get("isMeta") or r.get("isSidechain") or not text:
                        continue
                    if text.startswith("<command-"):  # the user ran a slash command
                        cmds = COMMAND_RE.findall(text)
                        commands += cmds
                        arg = re.search(r"<command-args>(.*?)</command-args>", text, re.S)
                        if any(x.split(":")[-1] not in BUILTIN_COMMANDS for x in cmds):
                            prompts += 1
                            first_prompt = first_prompt or (arg and arg.group(1).strip()[:300]) or None
                    elif not text.startswith("<") or text.startswith("<pasted_content"):
                        prompts += 1
                        first_prompt = first_prompt or text[:300]

    T = len(turns)
    ctx = [tr["ctx"] for tr in turns]
    cuts = set(boundaries) | {i for i in range(1, T) if ctx[i] < ctx[i - 1] * 0.7}
    cuts = sorted(cuts)
    events = [x for k, x in ops if k == "result"]
    _size_events(events, turns)

    # ---- what each tool result cost: written to cache on the next turn, then re-read every
    # turn until the context is cut
    rp_sum = [0.0]
    for tr in turns:
        rp_sum.append(rp_sum[-1] + tr["rp"])
    for ev in events:
        k = ev["turn"]  # index of the next turn, the first to carry this result
        end = next((c for c in cuts if c > k), T)
        ev["carry_turns"] = max(0, end - k)
        ev["usd"] = ev["tokens"] * (turns[k]["wp"] + rp_sum[end] - rp_sum[k + 1]) if k < T and k not in cuts else 0.0
        ev["kind"], ev["waste"], ev["potential"] = None, 0.0, 0.0
        ev["paths"] = (ev["info"] or {}).get("paths", [])

    _find_rereads(ops, cuts)
    for ev in events:
        info = ev["info"]
        big = info["whole"] if info and info["paths"] else ev["tool"] == "Bash"
        if ev["kind"] is None and big and ev["tokens"] > OVERSIZE_TOKENS and not ev["image"]:
            ev["kind"] = "oversize"
            ev["potential"] = ev["usd"] * (1 - OVERSIZE_TOKENS / ev["tokens"])
        ev["transcript_read"] = any("/.claude/projects/" in p and p.endswith(".jsonl") for p in ev["paths"])

    skill = next((c for c in commands if c.split(":")[-1] not in BUILTIN_COMMANDS), None)
    return {
        "agent_id": agent_id,
        "type": "main" if agent_id == "main" else meta.get("agentType") or "subagent",
        "description": meta.get("description"),
        "model": Counter(tr["model"] for tr in turns).most_common(1)[0][0] if turns else meta.get("model"),
        "turns": sum(not tr["inherited"] for tr in turns),
        "first_ctx": ctx[0] if ctx else 0,
        "peak_ctx": max(ctx, default=0),
        "ctx_series": ctx,
        # what the first turn's context (system prompt, tools, CLAUDE.md, task) cost over the whole run
        "base_usd": ctx[0] * (turns[0]["wp"] + rp_sum[T] - rp_sum[1]) if turns else 0.0,
        # cost of re-reading the part of the context above 150k
        "above_150k_usd": sum(max(0, tr["ctx"] - 150_000) * tr["rp"] for tr in turns),
        "compactions": n_compactions,
        "tool_calls": dict(tool_calls),
        "errors": {k: v for k, v in errors.items() if v},
        "events": events, "turn_rows": turns, "cuts": cuts,
        "launch_id": meta.get("toolUseId"), "sends": sends,
        "reports": reports or ([_report(last_ts, last_text)] if last_text and agent_id != "main" else []),
        "rebuilds": _find_rebuilds(turns, set(boundaries), between, agent_id == "main"),
        "limit_hits": limit_hits, "cost_states": cost_states,
        "prompts": prompts, "interrupts": interrupts,
        "start": first_ts, "end": last_ts, "cwd": cwd, "skill": skill,
        "first_prompt": first_prompt, "title": title, "version": version,
        **_totals(turns),
    }


def _size_events(events, turns):
    """Estimate each tool result's tokens.

    The API reports context size per turn, so growth between two turns bounds what the results
    in between can weigh. Turns with a single text result also calibrate characters per token.
    """
    by_turn = defaultdict(list)
    for ev in events:
        by_turn[ev["turn"]].append(ev)
    growth = {}
    for k in by_turn:
        if 0 < k < len(turns) and turns[k]["ctx"] >= turns[k - 1]["ctx"]:
            growth[k] = max(0, turns[k]["ctx"] - turns[k - 1]["ctx"] - turns[k - 1]["out"])
    ratios = [evs[0]["chars"] / growth[k] for k, evs in by_turn.items()
              if len(evs) == 1 and evs[0]["chars"] > 2000 and not evs[0]["image"] and growth.get(k)]
    ratios = [r for r in ratios if 1.5 <= r <= 5]  # outside this, something else entered the context too
    cpt = median(ratios) if len(ratios) >= 5 else CHARS_PER_TOKEN
    for k, evs in by_turn.items():
        for ev in evs:
            ev["tokens"] = ev["chars"] / cpt
        images = [ev for ev in evs if ev["image"]]
        total = sum(ev["tokens"] for ev in evs)
        if k in growth and images:
            for ev in images:
                ev["tokens"] += max(0, growth[k] - total) / len(images)
        elif k in growth and total > growth[k]:
            for ev in evs:
                ev["tokens"] *= growth[k] / total
        for ev in evs:
            ev["tokens"] = int(ev["tokens"])


def _find_rereads(ops, cuts):
    """Flag results whose content the agent already had: same file, same lines, still in context.

    Compares the text that came back, so a file that changed for any reason is not a re-read.
    A read that follows an edit (or a script that mentions the file) is a legitimate check.
    """
    seen, segment = {}, 0  # path -> {"lines": set, "digests": set}
    for kind, x in ops:
        if kind == "write":
            seen.pop(x, None)
        elif kind == "run":
            for p in [p for p in seen if os.path.basename(p) in x]:
                del seen[p]
        else:
            now = sum(c <= x["turn"] for c in cuts)
            if now != segment:
                seen, segment = {}, now
            if x["error"] or not x["paths"] or x["image"]:
                continue
            old = [seen[p] for p in x["paths"] if p in seen]
            if old:
                f = 1.0 if any(x["digest"] in o["digests"] for o in old) else \
                    overlap(x["lines"], set().union(*(o["lines"] for o in old))) if len(x["lines"]) >= 5 else 0.0
                if f >= DUP_MIN:
                    x["kind"], x["waste"] = "reread", x["usd"] * f
            for p in x["paths"]:
                o = seen.setdefault(p, {"lines": set(), "digests": set()})
                o["lines"].update(x["lines"])
                o["digests"].add(x["digest"])


def _find_rebuilds(turns, compacted, between, is_main):
    """Turns that paid to write context to the cache again although it had been cached before.

    waste = tokens rewritten x (cache write price - cache read price).
    """
    out = []
    for i in range(1, len(turns)):
        a, b = turns[i - 1], turns[i]
        if i in compacted or b["inherited"] or b["ctx"] < a["ctx"] * 0.7:
            continue
        # tokens after the last cache breakpoint may never have been cached: don't count them
        lost = min(a["cr"] + a["cw"], b["ctx"]) - b["cr"]
        if lost < max(REBUILD_MIN_TOKENS, 0.3 * a["ctx"]):
            continue
        gap = ((epoch(b["ts"]) or 0) - (epoch(a["end"]) or 0)) / 60
        why = between[i]
        if a["model"] != b["model"]:
            cause = "model_switch"
        elif gap < a["ttl"]:
            cause = "prefix_changed"
        elif "limit" in why:
            cause = "limit_pause"
        elif "slow_tool" in why:
            cause = "slow_tool"
        elif is_main:
            cause = "user_away"
        else:
            cause = "agent_resumed" if "message" in why else "agent_idle"
        out.append({"turn": i + 1, "ts": b["ts"], "tokens": lost, "gap_min": round(gap, 1), "ttl_min": a["ttl"],
                    "cause": cause, "usd": lost * max(0.0, b["wp"] - b["rp"])})
    return out


def parse_model_calls(path):
    """Compaction calls, which Claude Code logs apart from the conversation. None if there are none."""
    turns, model, start, end = [], None, None, None
    for r in _records(path):
        a = r.get("attachment") if isinstance(r.get("attachment"), dict) else {}
        if isinstance(a.get("sent"), dict):
            model = a["sent"].get("model") or model
        came = a.get("came")
        if isinstance(came, dict) and came.get("usage"):
            ts = r.get("timestamp")
            start, end = start or ts, ts
            turns.append(_turn(came.get("requestId") or r.get("uuid"), model, came["usage"], ts))
    if not turns:
        return None
    return {"agent_id": "model-calls", "type": "(compaction)", "description": None, "model": model,
            "turns": len(turns), "first_ctx": 0, "peak_ctx": 0, "ctx_series": [], "base_usd": 0.0,
            "above_150k_usd": 0.0, "compactions": 0, "tool_calls": {}, "errors": {}, "events": [], "rebuilds": [],
            "turn_rows": turns, "cuts": [], "launch_id": None, "sends": [], "reports": [],
            "limit_hits": [], "cost_states": [], "prompts": 0, "interrupts": 0, "start": start, "end": end,
            "cwd": None, "skill": None, "first_prompt": None, "title": None, "version": None, **_totals(turns)}


def _sub_dir(main_path):
    return os.path.join(main_path[: -len(".jsonl")], "subagents")


def session_files(main_path):
    """All files whose change should invalidate a cached parse."""
    files = [main_path]
    for d, _, names in sorted(os.walk(_sub_dir(main_path))):
        files += [os.path.join(d, f) for f in sorted(names)]
    return files


def parse_session(main_path, skip_ids=()):
    sid = os.path.basename(main_path)[: -len(".jsonl")]
    main = parse_agent(main_path, "main", skip_ids=skip_ids)
    agents = [main]
    for p in session_files(main_path)[1:]:
        fn = os.path.basename(p)
        if os.path.basename(os.path.dirname(p)) == "model-calls":
            a = parse_model_calls(p)
            if a:
                agents.append(a)
        elif fn.endswith(".jsonl"):
            meta = {}
            try:
                with open(p[: -len(".jsonl")] + ".meta.json") as f:
                    meta = json.load(f)
            except (OSError, ValueError):
                pass
            aid = fn[: -len(".jsonl")]
            a = parse_agent(p, aid[len("agent-"):] if aid.startswith("agent-") else aid, meta,
                            cwd_hint=main["cwd"], skip_ids=skip_ids)
            if a["turns"]:
                agents.append(a)
    return sid, agents
