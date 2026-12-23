#!/usr/bin/env python3
"""Live Claude Code hook: spots token waste while an agent runs.

Register for PreToolUse, PostToolUse and PreCompact (``cctune install-hooks``).
Reads the hook event JSON on stdin. Never fails the tool call: any error is
swallowed and the call proceeds untouched.

Modes (``~/.cctune/config.json`` "mode", or env CCTUNE_MODE):
  off      do nothing
  shadow   only log what it would do (default; zero effect on the agent)
  advise   after a wasteful call, add a short hint to the agent's context
  enforce  deny a wasteful read ONCE with an explanation; an identical retry
           is always allowed, so the agent keeps the final say

It never returns "allow" (that would bypass permission prompts).
Stdlib only, so it runs standalone with any python3.
"""

import fcntl
import json
import os
import re
import sys
import time

HOME = os.environ.get("CCTUNE_HOME", os.path.expanduser("~/.cctune"))
STATE_DIR = os.path.join(HOME, "live")
LOG = os.path.join(HOME, "interventions.jsonl")
KEYS = os.path.join(HOME, "hook-input-keys.json")

READ_CMD = re.compile(r"(?:^|[;&|(]\s*|\s)(cat|sed|head|tail|nl|less|bat)\s")
CAT_CMD = re.compile(r"(?:^|[;&|(]\s*|\s)cat\s")
LIMITED = re.compile(r"\|\s*(head|grep|sed|tail|wc|awk|cut)\b")
PATH_RE = re.compile(
    r"(?<![\w$])((?:~|/|\.{1,2}/)?[\w.\-/]*[\w\-]\.(?:java|py|md|txt|json|jsonl|xml|"
    r"yaml|yml|toml|js|mjs|ts|tsx|jsx|go|rs|kt|scala|sh|gradle|properties|cfg|ini|"
    r"sql|html|css|c|h|cc|cpp|hpp|rb|swift|proto))\b"
)
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}


def _cfg():
    c = {"mode": "shadow", "large_read_lines": 400, "big_output_chars": 20000}
    try:
        with open(os.path.join(HOME, "config.json")) as f:
            c.update({k: v for k, v in json.load(f).items() if k in c})
    except (OSError, ValueError):
        pass
    if os.environ.get("CCTUNE_MODE"):
        c["mode"] = os.environ["CCTUNE_MODE"]
    return c


def _norm(p, cwd):
    p = os.path.expanduser(p)
    if not os.path.isabs(p) and cwd:
        p = os.path.join(cwd, p)
    return os.path.normpath(p)


def _mtime(p):
    try:
        return os.stat(p).st_mtime_ns
    except OSError:
        return None


def _lines(p, cap=100000):
    try:
        n = 0
        with open(p, "rb") as f:
            for _ in f:
                n += 1
                if n >= cap:
                    break
        return n
    except OSError:
        return 0


def read_info(tool, inp, cwd):
    """(signature, [paths], whole_file) for read-like calls, else None."""
    if tool == "Read":
        p = inp.get("file_path")
        if not p:
            return None
        p = _norm(p, cwd)
        whole = inp.get("offset") is None and inp.get("limit") is None
        return f"Read|{p}|{inp.get('offset')}|{inp.get('limit')}", [p], whole
    if tool == "Bash":
        cmd = (inp.get("command") or "").strip()
        if not READ_CMD.search(cmd):
            return None
        m = re.match(r"\s*cd\s+([^\s;&|]+)\s*(?:&&|;)", cmd)
        base = _norm(m.group(1), cwd) if m else cwd
        paths = []
        for p in PATH_RE.findall(cmd):
            n = _norm(p, base)
            if n not in paths:
                paths.append(n)
        if not paths:
            return None
        whole = bool(CAT_CMD.search(cmd)) and not LIMITED.search(cmd)
        return "Bash|" + cmd, paths, whole
    return None


class State:
    def __init__(self, sid, agent):
        os.makedirs(STATE_DIR, exist_ok=True)
        safe = re.sub(r"[^\w.-]", "_", f"{sid}__{agent}")
        self.path = os.path.join(STATE_DIR, safe + ".json")
        self.fh = open(self.path, "a+")
        fcntl.flock(self.fh, fcntl.LOCK_EX)
        self.fh.seek(0)
        try:
            self.d = json.loads(self.fh.read() or "{}")
        except ValueError:
            self.d = {}
        self.d.setdefault("reads", {})     # sig -> {"mtimes": [...], "n": call index}
        self.d.setdefault("edited", {})    # path -> call index
        self.d.setdefault("denied", [])    # sigs denied once
        self.d.setdefault("pending", {})   # sig -> hint for PostToolUse
        self.d.setdefault("n", 0)

    def save(self):
        self.fh.seek(0)
        self.fh.truncate()
        self.fh.write(json.dumps(self.d))
        self.fh.flush()
        fcntl.flock(self.fh, fcntl.LOCK_UN)
        self.fh.close()


def log(row):
    os.makedirs(HOME, exist_ok=True)
    row["ts"] = time.strftime("%Y-%m-%dT%H:%M:%S")
    with open(LOG, "a") as f:
        f.write(json.dumps(row) + "\n")


def _record_keys(data):
    """Remember which fields hook input carries (e.g. whether agent_id exists)."""
    try:
        known = {}
        if os.path.exists(KEYS):
            with open(KEYS) as f:
                known = json.load(f)
        ev = data.get("hook_event_name", "?")
        keys = sorted(data.keys())
        if "context_window" in data and "context_window_sample" not in known:
            known["context_window_sample"] = data["context_window"]
            known[ev] = None  # force a write below
        if "agent_id" in data and "agent_id_sample" not in known:
            known["agent_id_sample"] = {k: data.get(k) for k in ("agent_id", "agent_type", "transcript_path")}
            known[ev] = None
        if known.get(ev) != keys:
            known[ev] = keys
            with open(KEYS, "w") as f:
                json.dump(known, f, indent=1)
    except (OSError, ValueError):
        pass


def check_pre(st, tool, inp, cwd, cfg):
    """Return (rule, message) for a wasteful call, else (None, None)."""
    info = read_info(tool, inp, cwd)
    if not info:
        return None, None, None
    sig, paths, whole = info
    if any("/.claude/projects/" in p and p.endswith(".jsonl") for p in paths):
        return sig, "transcript_read", (
            "cctune: this reads a raw Claude Code session transcript (.jsonl), which is mostly JSON "
            "metadata. Prefer a handoff/summary file from the orchestrator, or grep for the specific text you need.")
    prev = st.d["reads"].get(sig)
    if prev:
        mt = [_mtime(p) for p in paths]
        edited = any(st.d["edited"].get(p, -1) > prev["n"] for p in paths)
        if mt == prev["mtimes"] and not edited:
            return sig, "reread", (
                f"cctune: you already ran this exact read {st.d['n'] - prev['n']} tool calls ago and the "
                "file has not changed since; its output is still in your context (unless the conversation "
                "was compacted). Reuse it instead of re-reading. If you truly need it again, retry the same call.")
    if whole:
        n = sum(_lines(p) for p in paths if os.path.isfile(p))
        if n > cfg["large_read_lines"]:
            return sig, "large_read", (
                f"cctune: this reads ~{n} lines whole. Every later turn re-pays those tokens. Prefer "
                "`grep -n <symbol>` to locate, then read only the needed line ranges (Read offset/limit or "
                "`sed -n A,Bp`). If you need the whole file, retry the same call.")
    return sig, None, None


def handle(data):
    cfg = _cfg()
    if cfg["mode"] == "off":
        return None
    _record_keys(data)
    ev = data.get("hook_event_name")
    sid = data.get("session_id") or "unknown"
    agent = (data.get("agent_id") or data.get("agentId")
             or os.path.basename(data.get("transcript_path") or "").replace(".jsonl", "") or "main")
    cwd = data.get("cwd") or os.getcwd()
    tool = data.get("tool_name")
    inp = data.get("tool_input") or {}
    st = State(sid, agent)
    out = None
    try:
        base = {"session": sid, "agent": agent, "agent_type": data.get("agent_type"), "cwd": cwd,
                "tool": tool, "mode": cfg["mode"]}
        if ev in ("PreCompact",) or (ev == "SessionStart" and data.get("source") in ("compact", "clear")):
            st.d["reads"], st.d["denied"], st.d["pending"] = {}, [], {}
            return None
        # The same hook can be registered twice (plugin + settings.json). Handle each tool call once,
        # otherwise the second copy would see the first copy's record and flag a false reread.
        tuid = data.get("tool_use_id")
        if tuid:
            seen = st.d.setdefault("seen", [])
            key = f"{ev}:{tuid}"
            if key in seen:
                return None
            seen.append(key)
            del seen[:-400]
        if ev == "PreToolUse":
            st.d["n"] += 1
            if tool in EDIT_TOOLS:
                p = inp.get("file_path") or inp.get("notebook_path")
                if p:
                    st.d["edited"][_norm(p, cwd)] = st.d["n"]
                return None
            sig, rule, msg = check_pre(st, tool, inp, cwd, cfg)
            if sig:
                info = read_info(tool, inp, cwd)
                st.d["reads"][sig] = {"mtimes": [_mtime(p) for p in info[1]], "n": st.d["n"]}
            target = (inp.get("command") or inp.get("file_path") or "")[:200]
            if sig and sig in st.d["denied"]:  # the agent insisted: let it through
                st.d["denied"].remove(sig)
                log({**base, "rule": rule or "retry", "action": "retry_allowed", "target": target})
                return None
            if not rule:
                return None
            if cfg["mode"] == "enforce" and rule in ("reread", "large_read"):
                st.d["denied"].append(sig)
                st.d["reads"].pop(sig, None)  # so the retry is not flagged again
                log({**base, "rule": rule, "action": "denied", "target": target})
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                               "permissionDecision": "deny",
                                               "permissionDecisionReason": msg}}
            if cfg["mode"] in ("advise", "enforce"):
                st.d["pending"][sig] = [rule, msg]
            else:
                log({**base, "rule": rule, "action": "would_" + ("deny" if rule != "transcript_read" else "advise"),
                     "target": target})
            return None
        if ev == "PostToolUse":
            info = read_info(tool, inp, cwd)
            hints = []
            if info and info[0] in st.d["pending"]:
                rule, msg = st.d["pending"].pop(info[0])
                hints.append(msg)
                log({**base, "rule": rule, "action": "advised",
                     "target": (inp.get("command") or inp.get("file_path") or "")[:200]})
            size = len(json.dumps(data.get("tool_response", "")))
            if tool == "Bash" and not info and size > cfg["big_output_chars"]:
                msg = (f"cctune: that command printed ~{size // 4:,} tokens, which stay in context for the rest "
                       "of this session. Next time pipe through `tail -n 80` / `grep`, or redirect to a file "
                       "and read only the relevant part.")
                if cfg["mode"] in ("advise", "enforce"):
                    hints.append(msg)
                log({**base, "rule": "big_output",
                     "action": "advised" if cfg["mode"] in ("advise", "enforce") else "would_advise",
                     "target": (inp.get("command") or "")[:200], "tokens": size // 4})
            if hints:
                out = {"hookSpecificOutput": {"hookEventName": "PostToolUse",
                                              "additionalContext": "\n".join(hints)}}
        return out
    finally:
        st.save()


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    try:
        out = handle(data)
    except Exception as e:  # never break the agent
        try:
            log({"rule": "hook_error", "action": "error", "detail": repr(e)[:300]})
        except Exception:
            pass
        out = None
    if out:
        sys.stdout.write(json.dumps(out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
