#!/usr/bin/env python3
"""Live Claude Code hook: spots token waste while an agent runs.

Register for PreToolUse, PostToolUse and PreCompact (``cctune install-hooks``).
Reads the hook event JSON on stdin. Never fails the tool call: any error is
swallowed and the call proceeds untouched.

Modes (``~/.cctune/config.json`` "mode", or env CCTUNE_MODE):
  off      do nothing
  shadow   only log what it would do (default; zero effect on the agent)
  advise   after a wasteful call, add a short hint to the agent's context. Waking
           a large idle subagent is denied once instead: afterwards is too late
  enforce  deny a wasteful call ONCE with an explanation; an identical retry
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

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from reads import CHARS_PER_TOKEN, classify  # noqa: E402  (this file runs as a script)

HOME = os.environ.get("CCTUNE_HOME", os.path.expanduser("~/.cctune"))
STATE_DIR = os.path.join(HOME, "live")
LOG = os.path.join(HOME, "interventions.jsonl")
KEYS = os.path.join(HOME, "hook-input-keys.json")

# Denied once even in advise mode: the whole cost is paid by the call itself, so a hint after it saves nothing.
BLOCK_IN_ADVISE = {"stale_resume"}
# Added only when a call is denied. After a call that ran, "retry" would make the agent pay twice.
IF_DENIED = {
    "stale_resume": " If its full context is needed, send the same message again.",
    "reread": " If you do need it again, retry the same call.",
    "large_read": " If you need all of it, retry the same call.",
}


def _cfg():
    c = {"mode": "shadow", "large_read_tokens": 6000, "big_output_tokens": 8000,
         "resume_idle_minutes": 5, "resume_min_tokens": 80000}
    try:
        with open(os.path.join(HOME, "config.json")) as f:
            c.update({k: v for k, v in json.load(f).items() if k in c})
    except (OSError, ValueError):
        pass
    if os.environ.get("CCTUNE_MODE"):
        c["mode"] = os.environ["CCTUNE_MODE"]
    return c


def _mtime(p):
    try:
        return os.stat(p).st_mtime_ns
    except OSError:
        return None


def _tokens(paths):
    n = 0
    for p in paths:
        try:
            n += os.path.getsize(p)
        except OSError:
            pass
    return int(n / CHARS_PER_TOKEN)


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
        if not self.d:
            _forget_old()
        self.d.setdefault("reads", {})     # sig -> {"mtimes": [...], "n": call index}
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


def _forget_old(days=7):
    for fn in os.listdir(STATE_DIR):
        p = os.path.join(STATE_DIR, fn)
        if time.time() - os.path.getmtime(p) > days * 86400:
            os.remove(p)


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


def idle_agent(data):
    """(idle minutes, context tokens) of the subagent a SendMessage call targets, if it can be found."""
    to = str((data.get("tool_input") or {}).get("to") or "")
    base = (data.get("transcript_path") or "")[:-len(".jsonl")]
    if not re.fullmatch(r"[\w-]+", to) or not base:
        return None
    path = os.path.join(base, "subagents", f"agent-{to}.jsonl")
    try:
        idle = (time.time() - os.path.getmtime(path)) / 60
        with open(path, "rb") as f:
            f.seek(max(0, os.path.getsize(path) - 400_000))
            tail = f.read().decode("utf-8", "replace").split("\n")
    except OSError:
        return None
    for line in reversed(tail):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        u = (r.get("message") or {}).get("usage") if r.get("type") == "assistant" else None
        if u and not r.get("isApiErrorMessage"):
            return idle, sum(u.get(k) or 0 for k in ("input_tokens", "cache_creation_input_tokens",
                                                     "cache_read_input_tokens"))
    return None


def check_pre(st, data, info, cfg):
    """(signature, rule, message) for a call; rule is None if nothing is wrong with it."""
    if data.get("tool_name") == "SendMessage":
        found = idle_agent(data)
        if found and found[0] >= cfg["resume_idle_minutes"] and found[1] >= cfg["resume_min_tokens"]:
            to = data["tool_input"]["to"]
            return f"SendMessage|{to}", "stale_resume", (
                f"cctune: agent {to} has been idle for {found[0]:.0f} minutes, so its 5-minute prompt cache has "
                f"expired. Messaging it re-writes its whole context (~{found[1] // 1000}k tokens) at the full "
                "cache-write price. If a short summary of its work is enough, start a fresh agent with that summary "
                "instead.")
        return None, None, None
    if not info or not info["paths"]:
        return None, None, None
    sig, paths = info["sig"], info["paths"]
    if any("/.claude/projects/" in p and p.endswith(".jsonl") for p in paths):
        return sig, "transcript_read", (
            "cctune: this reads a raw Claude Code session transcript (.jsonl), which is mostly JSON "
            "metadata. Prefer a handoff or summary file, or grep for the specific text you need.")
    if not info["pure"]:  # the command does more than read: repeating or blocking it is not our call
        return sig, None, None
    prev = st.d["reads"].get(sig)
    if prev and [_mtime(p) for p in paths] == prev["mtimes"] and None not in prev["mtimes"]:
        return sig, "reread", (
            f"cctune: you already ran this exact read {st.d['n'] - prev['n']} tool calls ago and the file has not "
            "changed since, so its output is still in your context. Reuse it.")
    n = _tokens(info["whole"])
    if n > cfg["large_read_tokens"]:
        return sig, "large_read", (
            f"cctune: this reads about {n // 1000}k tokens of whole files, and every later turn re-reads them from "
            "cache. When you need only part of a file, use `grep -n` to find it and read that line range.")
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
        info = classify(tool, inp, cwd)
        target = str(inp.get("command") or inp.get("file_path") or inp.get("to") or "")[:200]
        if ev == "PreToolUse":
            st.d["n"] += 1
            sig, rule, msg = check_pre(st, data, info, cfg)
            if sig and sig in st.d["denied"]:  # the agent insisted: let it through
                st.d["denied"].remove(sig)
                log({**base, "rule": rule or "retry", "action": "retry_allowed", "target": target})
                return None
            if not rule:
                return None
            hint_only = rule == "transcript_read"
            if (cfg["mode"] == "enforce" and not hint_only) or (cfg["mode"] == "advise" and rule in BLOCK_IN_ADVISE):
                st.d["denied"].append(sig)
                log({**base, "rule": rule, "action": "denied", "target": target})
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                               "permissionDecision": "deny",
                                               "permissionDecisionReason": msg + IF_DENIED.get(rule, "")}}
            if cfg["mode"] in ("advise", "enforce"):
                st.d["pending"][sig] = [rule, msg]
            else:
                log({**base, "rule": rule, "action": "would_advise" if hint_only else "would_deny", "target": target})
            return None
        if ev == "PostToolUse":  # only fires when the call succeeded
            resp = data.get("tool_response")
            sig = f"SendMessage|{inp.get('to')}" if tool == "SendMessage" else (info or {}).get("sig")
            if isinstance(resp, dict) and resp.get("persistedOutputPath"):
                # Claude Code saved the output to a file and showed the agent only a short preview,
                # so nothing large entered its context, and reading the file again is not a reread.
                st.d["pending"].pop(sig, None)
                return None
            hints = []
            if sig and sig in st.d["pending"]:
                rule, msg = st.d["pending"].pop(sig)
                hints.append(msg)
                log({**base, "rule": rule, "action": "advised", "target": target})
            paths = (info or {}).get("paths")
            if paths and info["pure"]:
                st.d["reads"][sig] = {"mtimes": [_mtime(p) for p in paths], "n": st.d["n"]}
            text = resp.get("stdout") if isinstance(resp, dict) and isinstance(resp.get("stdout"), str) else \
                json.dumps(resp or "")
            size = int(len(text) / CHARS_PER_TOKEN)
            if tool == "Bash" and not paths and size > cfg["big_output_tokens"]:
                if cfg["mode"] in ("advise", "enforce"):
                    hints.append(
                        f"cctune: that command printed about {size // 1000}k tokens, which stay in context for the rest "
                        "of this session. Next time pipe it through `tail -n 80` or `grep`, or redirect it to a file "
                        "and read only the relevant part.")
                log({**base, "rule": "big_output", "tokens": size, "target": target,
                     "action": "advised" if cfg["mode"] in ("advise", "enforce") else "would_advise"})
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
