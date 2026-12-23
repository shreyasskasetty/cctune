"""Parse Claude Code session transcripts (~/.claude/projects/**/*.jsonl).

A session is one top-level ``<id>.jsonl`` plus any subagent transcripts in
``<id>/subagents/agent-*.jsonl`` (with a sibling ``.meta.json``).

Everything here is a heuristic over the transcript format; unknown records are
skipped, never fatal.
"""

import json
import os
import re
from collections import Counter, defaultdict
from datetime import datetime

from .config import weights
from .pricing import turn_cost

CHARS_PER_TOKEN = 4  # rough; good enough for attribution
OVERSIZE_CHARS = 16_000  # ~4k tokens: past this a whole-file dump is "oversize"

READ_CMD = re.compile(r"(?:^|[;&|(]\s*|\s)(cat|sed|head|tail|nl|less|bat)\s")
PATH_RE = re.compile(
    r"(?<![\w$])((?:~|/|\.{1,2}/)?[\w.\-/]*[\w\-]\.(?:java|py|md|txt|json|jsonl|xml|"
    r"yaml|yml|toml|js|mjs|ts|tsx|jsx|go|rs|kt|scala|sh|gradle|properties|cfg|ini|"
    r"sql|html|css|c|h|cc|cpp|hpp|rb|swift|proto))\b"
)
COMMAND_RE = re.compile(r"<command-name>/?([^<\s]+)</command-name>")
BUILTIN_COMMANDS = {
    "clear", "compact", "config", "context", "cost", "help", "init", "login",
    "logout", "model", "permissions", "resume", "status", "remote-control",
    "fast", "memory", "mcp", "agents", "hooks", "doctor", "exit", "plugin",
    "usage", "add-dir", "ide", "theme", "vim", "rewind", "export", "bug",
}
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def _records(path):
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue
    except OSError:
        return


def _content_text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for c in content:
            if isinstance(c, dict):
                if c.get("type") == "text":
                    parts.append(c.get("text", ""))
                elif c.get("type") == "image":
                    parts.append("[image]")
                else:
                    parts.append(json.dumps(c))
            else:
                parts.append(str(c))
        return "\n".join(parts)
    return json.dumps(content) if content is not None else ""


def _local_day(ts):
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d")
    except (ValueError, AttributeError):
        return None


def _norm(p, cwd):
    p = os.path.expanduser(p)
    if not os.path.isabs(p) and cwd:
        p = os.path.join(cwd, p)
    return os.path.normpath(p)


def read_targets(tool, inp, cwd):
    """Return (paths, signature, whole_file) for a read-like tool call, else None."""
    if tool == "Read":
        p = inp.get("file_path")
        if not p:
            return None
        whole = inp.get("offset") is None and inp.get("limit") is None
        sig = f"Read|{_norm(p, cwd)}|{inp.get('offset')}|{inp.get('limit')}"
        return [_norm(p, cwd)], sig, whole
    if tool == "Bash":
        cmd = inp.get("command") or ""
        if not READ_CMD.search(cmd):
            return None
        # `cd X && cat y` -> resolve relative to X
        m = re.match(r"\s*cd\s+([^\s;&|]+)\s*(?:&&|;)", cmd)
        base = _norm(m.group(1), cwd) if m else cwd
        paths = []
        for p in PATH_RE.findall(cmd):
            n = _norm(p, base)
            if n not in paths:
                paths.append(n)
        if not paths:
            return None
        whole = bool(re.search(r"(?:^|[;&|]\s*|\s)cat\s", cmd)) and not re.search(r"\|\s*(head|grep|sed|tail|wc)", cmd)
        return paths, "Bash|" + cmd.strip(), whole
    return None


def parse_agent(path, agent_id="main", meta=None, cwd_hint=None):
    meta = meta or {}
    msgs = {}  # message id -> turn dict
    turn_order = []
    calls = {}  # tool_use_id -> (name, input, turn)
    events = []
    compactions = []
    cwd = cwd_hint
    tool_calls = Counter()
    errors = Counter()
    edits = defaultdict(list)  # path -> [turn]
    first_ts = last_ts = None
    commands = []
    first_prompt = None
    title = None
    attribution = Counter()
    version = None
    limit_hits = []

    for r in _records(path):
        ts = r.get("timestamp")
        if ts:
            first_ts = first_ts or ts
            last_ts = ts
        if r.get("cwd") and not cwd:
            cwd = r["cwd"]
        version = r.get("version") or version
        t = r.get("type")
        if t == "ai-title":
            title = r.get("aiTitle") or title
            continue
        if t == "system" and r.get("subtype") == "compact_boundary":
            compactions.append(len(turn_order))
            continue
        m = r.get("message") or {}
        if t == "assistant" and r.get("isApiErrorMessage"):
            q = r.get("quotaLimits") or (r.get("apiErrorParams") or {}).get("rate_limit_info")
            if q or r.get("error") == "rate_limit":
                q = q or {}
                limit_hits.append({"ts": ts, "type": q.get("rateLimitType"), "resets_at": q.get("resetsAt"),
                                   "status": q.get("status"), "overage": q.get("overageStatus"),
                                   "error": r.get("apiError") or r.get("error")})
            continue
        if t == "assistant":
            if r.get("attributionSkill"):
                attribution[r["attributionSkill"]] += 1
            mid = m.get("id") or r.get("uuid")
            u = m.get("usage")
            if mid not in msgs:
                if not u:
                    continue
                msgs[mid] = {"idx": len(turn_order) + 1, "ts": ts, "model": m.get("model")}
                turn_order.append(mid)
            if u:  # keep the last (final) usage of a streamed message
                msgs[mid].update(
                    input=u.get("input_tokens", 0) or 0,
                    cache_write=u.get("cache_creation_input_tokens", 0) or 0,
                    cache_read=u.get("cache_read_input_tokens", 0) or 0,
                    output=u.get("output_tokens", 0) or 0,
                    usd=turn_cost(msgs[mid].get("model"), u, u.get("speed")),
                )
            for c in m.get("content") or []:
                if isinstance(c, dict) and c.get("type") == "tool_use":
                    name, inp = c.get("name"), c.get("input") or {}
                    tool_calls[name] += 1
                    calls[c.get("id")] = (name, inp, msgs[mid]["idx"])
                    if name in EDIT_TOOLS:
                        p = inp.get("file_path") or inp.get("notebook_path")
                        if p:
                            edits[_norm(p, cwd)].append(msgs[mid]["idx"])
        elif t == "user":
            content = m.get("content")
            if isinstance(content, list):
                for c in content:
                    if isinstance(c, dict) and c.get("type") == "tool_result":
                        name, inp, turn = calls.get(c.get("tool_use_id"), ("?", {}, len(turn_order)))
                        text = _content_text(c.get("content"))
                        if c.get("is_error"):
                            errors[name] += 1
                        events.append({"turn": turn, "chars": len(text), "tool": name, "input": inp,
                                       "ts": ts, "error": bool(c.get("is_error"))})
                    elif isinstance(c, dict) and c.get("type") == "text" and not r.get("isSidechain"):
                        commands += COMMAND_RE.findall(c.get("text", ""))
            elif isinstance(content, str) and not r.get("isSidechain"):
                commands += COMMAND_RE.findall(content)
                if first_prompt is None and content.strip() and not content.lstrip().startswith("<"):
                    first_prompt = content.strip()[:300]
            if first_prompt is None and isinstance(content, str) and "<command-args>" in content:
                a = re.search(r"<command-args>(.*?)</command-args>", content, re.S)
                if a and a.group(1).strip():
                    first_prompt = a.group(1).strip()[:300]

    W = weights()
    turns = [msgs[mid] for mid in turn_order]
    for tr in turns:
        for k in ("input", "cache_write", "cache_read", "output"):
            tr.setdefault(k, 0)
    T = len(turns)
    tot = {k: sum(tr[k] for tr in turns) for k in W}
    weighted = sum(tot[k] * W[k] for k in W)
    ctx = [tr["input"] + tr["cache_write"] + tr["cache_read"] for tr in turns]
    daily = defaultdict(lambda: dict.fromkeys(W, 0))
    daily_usd = defaultdict(lambda: dict.fromkeys(W, 0.0))
    hourly_usd = defaultdict(float)  # UTC hour "YYYY-MM-DDTHH" -> USD
    usd = dict.fromkeys(W, 0.0)
    for tr in turns:
        c = tr.get("usd") or dict.fromkeys(W, 0.0)
        for k in W:
            usd[k] += c[k]
        d = _local_day(tr.get("ts"))
        if d:
            for k in W:
                daily[d][k] += tr[k]
                daily_usd[d][k] += c[k]
        if tr.get("ts"):
            hourly_usd[tr["ts"][:13]] += sum(c.values())

    # ---- per tool result: carry cost + waste classification -----------------
    def carry_end(turn):
        for c in compactions:
            if c > turn:
                return c
        return T

    seen_sig = {}  # sig -> turn last read
    reads = []
    for ev in events:
        tok = ev["chars"] / CHARS_PER_TOKEN
        remaining = max(0, carry_end(ev["turn"]) - ev["turn"])
        ev["tokens"] = int(tok)
        ev["carry_turns"] = remaining
        # written to cache once, then re-read every later turn until compaction
        ev["cost"] = tok * W["cache_write"] + tok * W["cache_read"] * max(0, remaining - 1)
        ev["kind"] = None
        ev["avoidable"] = 0.0
        rt = read_targets(ev["tool"], ev["input"], cwd)
        if rt and not ev["error"]:
            paths, sig, whole = rt
            ev["paths"], ev["whole"] = paths, whole
            prev = seen_sig.get(sig)
            if prev is not None:
                edited = any(prev < e <= ev["turn"] for p in paths for e in edits.get(p, []))
                compacted = any(prev < c <= ev["turn"] for c in compactions)
                if not edited and not compacted:
                    ev["kind"] = "reread"
                    ev["avoidable"] = ev["cost"]
            seen_sig[sig] = ev["turn"]
            reads.append(ev)
        if ev["kind"] is None and ev["chars"] > OVERSIZE_CHARS and (
            (rt and rt[2]) or (ev["tool"] == "Bash" and not rt)
        ):
            ev["kind"] = "oversize"
            ev["avoidable"] = ev["cost"] * (ev["chars"] - OVERSIZE_CHARS) / ev["chars"]
        if rt and any("/.claude/projects/" in p and p.endswith(".jsonl") for p in rt[0]):
            ev["transcript_read"] = True

    skill = None
    for c in commands:
        if c.split(":")[-1] not in BUILTIN_COMMANDS:
            skill = c
            break

    return {
        "agent_id": agent_id,
        "type": meta.get("agentType", "main") if agent_id != "main" else "main",
        "description": meta.get("description"),
        "model": Counter(tr.get("model") for tr in turns).most_common(1)[0][0] if turns else meta.get("model"),
        "turns": T,
        "tokens": tot,
        "weighted": weighted,
        "first_ctx": ctx[0] if ctx else 0,
        "peak_ctx": max(ctx) if ctx else 0,
        "ctx_series": ctx,
        "compactions": compactions,
        "tool_calls": dict(tool_calls),
        "errors": dict(errors),
        "events": events,
        "daily": dict(daily),
        "daily_usd": dict(daily_usd),
        "hourly_usd": dict(hourly_usd),
        "usd": usd,
        "usd_total": sum(usd.values()),
        "limit_hits": limit_hits,
        "start": first_ts,
        "end": last_ts,
        "cwd": cwd,
        "skill": skill,
        "first_prompt": first_prompt,
        "title": title,
        "version": version,
    }


def parse_session(main_path):
    sid = os.path.basename(main_path)[: -len(".jsonl")]
    main = parse_agent(main_path, "main")
    agents = [main]
    sub_dir = os.path.join(os.path.dirname(main_path), sid, "subagents")
    if os.path.isdir(sub_dir):
        for fn in sorted(os.listdir(sub_dir)):
            if not fn.endswith(".jsonl"):
                continue
            p = os.path.join(sub_dir, fn)
            meta = {}
            mp = p[: -len(".jsonl")] + ".meta.json"
            if os.path.exists(mp):
                try:
                    with open(mp) as f:
                        meta = json.load(f)
                except (OSError, ValueError):
                    pass
            aid = fn[len("agent-"):-len(".jsonl")] if fn.startswith("agent-") else fn[:-6]
            a = parse_agent(p, aid, meta, cwd_hint=main["cwd"])
            if a["turns"]:
                agents.append(a)
    return sid, agents


def session_files(main_path):
    """All files whose change should invalidate a cached parse."""
    sid = os.path.basename(main_path)[: -len(".jsonl")]
    files = [main_path]
    sub_dir = os.path.join(os.path.dirname(main_path), sid, "subagents")
    if os.path.isdir(sub_dir):
        files += [os.path.join(sub_dir, f) for f in sorted(os.listdir(sub_dir))]
    return files
