import json
import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def asst(mid, turn_usage, tools=(), ts="2026-12-01T10:00:00Z"):
    return {"type": "assistant", "timestamp": ts, "cwd": "/repo",
            "message": {"id": mid, "model": "claude-opus-5-5", "usage": turn_usage,
                        "content": [{"type": "tool_use", "id": tid, "name": n, "input": i} for tid, n, i in tools]}}


def result(tid, text, ts="2026-12-01T10:00:01Z"):
    return {"type": "user", "timestamp": ts,
            "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}}


def U(cr):
    return {"input_tokens": 1, "cache_creation_input_tokens": 100, "cache_read_input_tokens": cr, "output_tokens": 10}


class ParseTest(unittest.TestCase):
    def test_reread_and_usage(self):
        from cctune.parse import parse_session
        from cctune.analyze import analyze_session
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "s1.jsonl")
            rows = [
                {"type": "user", "timestamp": "2026-12-01T10:00:00Z", "cwd": "/repo",
                 "message": {"content": "<command-name>/my-flow</command-name><command-args>do it</command-args>"}},
                asst("m1", U(1000), [("t1", "Read", {"file_path": "/repo/a.py"})]),
                asst("m1", U(1000)),  # streamed duplicate: must not count twice
                result("t1", "x" * 80000),
                asst("m2", U(2000), [("t2", "Read", {"file_path": "/repo/a.py"})]),
                result("t2", "x" * 80000),
                asst("m3", U(3000), [("t3", "Edit", {"file_path": "/repo/a.py"})]),
                result("t3", "ok"),
                asst("m4", U(4000), [("t4", "Read", {"file_path": "/repo/a.py"})]),
                result("t4", "x" * 400),
                asst("m5", U(5000)),
            ]
            with open(p, "w") as f:
                f.write("\n".join(json.dumps(r) for r in rows))
            sid, agents = parse_session(p)
            a = agents[0]
            self.assertEqual(a["turns"], 5)
            self.assertEqual(a["tokens"]["cache_read"], 15000)
            self.assertEqual(a["skill"], "my-flow")
            kinds = [e["kind"] for e in a["events"]]
            # 1st read: oversize; 2nd: reread (unchanged); after Edit: legit re-read
            self.assertEqual(kinds, ["oversize", "reread", None, None])
            summary, detail = analyze_session(sid, agents)
            self.assertGreater(summary["avoidable"], 0)
            self.assertEqual(summary["workflow"], "my-flow")


class HookTest(unittest.TestCase):
    def run_hook(self, home, data, mode):
        env = dict(os.environ, CCTUNE_HOME=home, CCTUNE_MODE=mode)
        r = subprocess.run([sys.executable, os.path.join(ROOT, "cctune", "hook.py")],
                           input=json.dumps(data), capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else None

    def test_enforce_denies_reread_once(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as repo:
            f = os.path.join(repo, "a.py")
            with open(f, "w") as fh:
                fh.write("x\n" * 10)
            ev = {"hook_event_name": "PreToolUse", "session_id": "s", "cwd": repo,
                  "tool_name": "Read", "tool_input": {"file_path": f}}
            self.assertIsNone(self.run_hook(home, ev, "enforce"))          # first read: fine
            out = self.run_hook(home, ev, "enforce")                        # re-read: denied
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
            self.assertIsNone(self.run_hook(home, ev, "enforce"))          # retry: allowed
            # after an edit, reading again is legitimate
            self.run_hook(home, {**ev, "tool_name": "Edit", "tool_input": {"file_path": f}}, "enforce")
            self.assertIsNone(self.run_hook(home, ev, "enforce"))

    def test_duplicate_registration_handles_each_call_once(self):
        # plugin hook + settings.json hook both fire for the same tool call
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as repo:
            f = os.path.join(repo, "a.py")
            with open(f, "w") as fh:
                fh.write("x\n")
            ev = {"hook_event_name": "PreToolUse", "session_id": "s", "cwd": repo, "tool_use_id": "t1",
                  "tool_name": "Read", "tool_input": {"file_path": f}}
            self.assertIsNone(self.run_hook(home, ev, "enforce"))
            self.assertIsNone(self.run_hook(home, ev, "enforce"))          # same call, second copy: no deny
            out = self.run_hook(home, {**ev, "tool_use_id": "t2"}, "enforce")  # a real reread
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_shadow_never_outputs_and_advise_hints(self):
        with tempfile.TemporaryDirectory() as home, tempfile.TemporaryDirectory() as repo:
            f = os.path.join(repo, "big.md")
            with open(f, "w") as fh:
                fh.write("line\n" * 1000)
            pre = {"hook_event_name": "PreToolUse", "session_id": "s", "cwd": repo,
                   "tool_name": "Bash", "tool_input": {"command": "cat big.md"}}
            post = {**pre, "hook_event_name": "PostToolUse", "tool_response": {"stdout": "line\n" * 1000}}
            self.assertIsNone(self.run_hook(home, pre, "shadow"))
            self.assertIsNone(self.run_hook(home, post, "shadow"))
            with open(os.path.join(home, "interventions.jsonl")) as fh:
                self.assertIn("would_deny", fh.read())
            pre2 = {**pre, "session_id": "s2"}
            self.assertIsNone(self.run_hook(home, pre2, "advise"))
            out = self.run_hook(home, {**post, "session_id": "s2"}, "advise")
            self.assertIn("grep -n", out["hookSpecificOutput"]["additionalContext"])

    def test_bad_input_is_harmless(self):
        with tempfile.TemporaryDirectory() as home:
            env = dict(os.environ, CCTUNE_HOME=home)
            r = subprocess.run([sys.executable, os.path.join(ROOT, "cctune", "hook.py")],
                               input="not json", capture_output=True, text=True, env=env)
            self.assertEqual((r.returncode, r.stdout), (0, ""))


if __name__ == "__main__":
    unittest.main()
