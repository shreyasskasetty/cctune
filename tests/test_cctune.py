import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cctune import limits  # noqa: E402
from cctune.analyze import analyze_session, compare, suggestions, workflow_report  # noqa: E402
from cctune.agentmap import role_map  # noqa: E402
from cctune.parse import parse_session, verdict  # noqa: E402
from cctune.pricing import price_turn, rates  # noqa: E402
from cctune.reads import classify  # noqa: E402
from cctune.report import build  # noqa: E402

OPUS = "claude-opus-5-5"


def at(minute):
    return f"2026-12-01T{10 + minute // 60:02d}:{minute % 60:02d}:00Z"


def usage(read=0, write=0, out=10, inp=0, ttl="1h"):
    return {"input_tokens": inp, "cache_creation_input_tokens": write, "cache_read_input_tokens": read,
            "output_tokens": out, "cache_creation": {f"ephemeral_{ttl}_input_tokens": write}}


def asst(mid, u, tools=(), minute=0, model=OPUS):
    return {"type": "assistant", "timestamp": at(minute), "cwd": "/repo",
            "message": {"id": mid, "model": model, "usage": u,
                        "content": [{"type": "tool_use", "id": t, "name": n, "input": i} for t, n, i in tools]}}


def result(tid, text, minute=0):
    return {"type": "user", "timestamp": at(minute),
            "message": {"content": [{"type": "tool_result", "tool_use_id": tid, "content": text}]}}


def user(text, minute=0, **kw):
    return {"type": "user", "timestamp": at(minute), "cwd": "/repo", "message": {"content": text}, **kw}


def text_of(name, n=2000):
    return "\n".join(f"{i}\t{name} line number {i} has some content" for i in range(n))


def write(path, rows):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write("\n".join(json.dumps(r) for r in rows))


class TempCase(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = os.path.realpath(t.name)

    def session(self, rows, subagents=None, sid="s1"):
        p = os.path.join(self.dir, "proj", sid + ".jsonl")
        write(p, rows)
        for aid, sub in (subagents or {}).items():
            write(os.path.join(self.dir, "proj", sid, "subagents", aid), sub)
        return p


class ReadsTest(unittest.TestCase):
    def bash(self, cmd):
        return classify("Bash", {"command": cmd}, "/r")

    def test_reads(self):
        for cmd, paths, whole in [
            ("cat a.py", ["/r/a.py"], ["/r/a.py"]),
            ("cd sub && cat a.py b.md", ["/r/sub/a.py", "/r/sub/b.md"], ["/r/sub/a.py", "/r/sub/b.md"]),
            ("sed -n 1,20p a.py", ["/r/a.py"], []),
            ("head -n 20 a.py", ["/r/a.py"], []),
            ("cat a.py | grep foo", ["/r/a.py"], []),
            ("cat a.py 2>/dev/null; echo ---; cat Makefile", ["/r/a.py", "/r/Makefile"], ["/r/a.py", "/r/Makefile"]),
        ]:
            c = self.bash(cmd)
            self.assertEqual((c["paths"], c["whole"], c["pure"]), (paths, whole, True), cmd)

    def test_not_reads(self):
        for cmd in ["cat > out.py <<'EOF'\ncat a.py\nEOF", "python3 - <<'EOF'\nopen('cat a.py')\nEOF",
                    'grep "cat a.py" b.txt', "cat a.py > b.py", "cat $FILE", "make test | tail -5", "echo 'unbalanced"]:
            self.assertEqual(self.bash(cmd)["paths"], [], cmd)

    def test_writes_and_purity(self):
        self.assertEqual(self.bash("sed -i '' s/a/b/ a.py")["writes"][-1], "/r/a.py")
        self.assertEqual(self.bash("cat a.py > b.py")["writes"], ["/r/b.py"])
        self.assertFalse(self.bash("make && cat log.txt")["pure"])
        self.assertFalse(self.bash("cat a.py > b.py")["pure"])

    def test_images_are_not_whole_text_reads(self):
        self.assertEqual(classify("Read", {"file_path": "/x/a.png"}, "/r")["whole"], [])


class PricingTest(unittest.TestCase):
    def test_model_ids(self):
        self.assertEqual(rates("claude-opus-5-6")[0]["input"], 4.0)       # not Opus 5
        self.assertEqual(rates("claude-opus-5")[0]["input"], 5.0)
        self.assertEqual(rates("claude-opus-4-1-20250805")[0]["input"], 15.0)
        self.assertEqual(rates("us.anthropic.claude-haiku-4-5-20251001-v1:0")[1], "claude-haiku-4-5")
        self.assertEqual(rates("claude-opus-4-8[1m]")[1], "claude-opus-4-8")
        r, known = rates("claude-sonnet-9")                                # unknown: newest Sonnet, flagged
        self.assertEqual((r["input"], known), (2.0, None))

    def test_turn(self):
        usd, wp, rp = price_turn(OPUS, usage(read=1_000_000, write=1_000_000, out=0))
        self.assertAlmostEqual(usd["cache_write"], 8.0)
        self.assertAlmostEqual(usd["cache_read"], 0.2)
        self.assertAlmostEqual(wp * 1e6, 8.0)
        usd, _, _ = price_turn(OPUS, {**usage(write=1_000_000, ttl="5m"), "speed": "fast"})
        self.assertAlmostEqual(usd["cache_write"], 10.0)


class ParseTest(TempCase):
    def test_usage_rereads_and_tokens(self):
        big = text_of("a")
        tok = int(len(big) / 2.5)
        rows = [
            user("<command-name>/my-flow</command-name><command-args>do it</command-args>"),
            asst("m1", usage(0, 20_000), [("t1", "Read", {"file_path": "/repo/a.py"})]),
            asst("m1", usage(0, 20_000)),  # second record of the same response: not counted twice
            result("t1", big),
            asst("m2", usage(20_000, tok), [("t2", "Bash", {"command": "cat a.py"})]),
            result("t2", big),  # same content through another command
            asst("m3", usage(20_000 + tok, tok), [("t3", "Edit", {"file_path": "/repo/a.py"})]),
            result("t3", "ok"),
            asst("m4", usage(20_000 + 2 * tok, 10), [("t4", "Read", {"file_path": "/repo/a.py"})]),
            result("t4", big),  # checking an edit: legitimate
            asst("m5", usage(20_010 + 2 * tok, tok)),
        ]
        sid, agents = parse_session(self.session(rows))
        a = agents[0]
        self.assertEqual((a["turns"], a["skill"], a["prompts"]), (5, "my-flow", 1))
        self.assertEqual(a["tokens"]["cache_write"], 20_010 + 3 * tok)
        self.assertEqual([e["kind"] for e in a["events"]], ["oversize", "reread", None, "oversize"])
        self.assertAlmostEqual(a["events"][0]["tokens"], tok, delta=tok * 0.02)
        first = a["events"][0]  # written once on turn 2, then re-read on turns 3 to 5
        self.assertAlmostEqual(first["usd"], first["tokens"] * (8 + 3 * 0.2) / 1e6, places=6)
        s, _ = analyze_session(sid, agents)
        self.assertGreater(s["waste_usd"], 0)
        self.assertLess(s["waste_usd"] + s["potential_usd"], s["usd"])

    def test_result_size_is_bounded_by_context_growth(self):
        rows = [asst("m1", usage(0, 20_000), [("t1", "Bash", {"command": "x"})]), result("t1", "y" * 100_000),
                asst("m2", usage(20_000, 1_010))]
        self.assertEqual(parse_session(self.session(rows))[1][0]["events"][0]["tokens"], 1_000)

    def test_quoted_command_is_not_a_workflow(self):
        rows = [user("Fix this\n<command-name>/other</command-name>"),
                user("summary <command-name>/other</command-name>", isCompactSummary=True), asst("m1", usage(0, 10))]
        self.assertIsNone(parse_session(self.session(rows))[1][0]["skill"])

    def test_cache_rebuilds(self):
        main = [user("go"), asst("m1", usage(0, 100_000), minute=0), user("back", 90),
                asst("m2", usage(0, 100_100), minute=90),       # idle past the 1-hour TTL
                asst("m3", usage(100_100, 50), minute=91),      # normal
                asst("m4", usage(0, 100_200), minute=92, model="claude-sonnet-5-5"),
                {"type": "system", "subtype": "compact_boundary", "timestamp": at(93)},
                asst("m5", usage(0, 80_000), minute=94, model="claude-sonnet-5-5")]  # compaction: expected
        sub = [asst("a1", usage(0, 100_000, ttl="5m"), minute=0), user("more work", 9, isSidechain=True, isMeta=True),
               asst("a2", usage(0, 100_100, ttl="5m"), minute=9)]
        sid, agents = parse_session(self.session(main, {"agent-x.jsonl": sub}))
        self.assertEqual([r["cause"] for r in agents[0]["rebuilds"]], ["user_away", "model_switch"])
        r = agents[1]["rebuilds"][0]
        self.assertEqual((r["cause"], r["tokens"]), ("agent_resumed", 100_000))
        self.assertAlmostEqual(r["usd"], 100_000 * (5 - 0.2) / 1e6)
        _, d = analyze_session(sid, agents)
        self.assertIn("long_pauses", [s["id"] for s in suggestions([d])])

    def test_cross_agent_duplicates_compare_content(self):
        def sub(mid, body):
            return [asst(mid + "1", usage(0, 20_000), [("t", "Read", {"file_path": "/repo/a.py"})]), result("t", body),
                    asst(mid + "2", usage(20_000, 40_000))]
        _, agents = parse_session(self.session([asst("m", usage(0, 9))], {
            "agent-a.jsonl": sub("a", text_of("a", 100)), "agent-b.jsonl": sub("b", text_of("a", 100)),
            "agent-c.jsonl": sub("c", text_of("other part", 100))}))
        analyze_session("s", agents)
        self.assertEqual([a["events"][0]["kind"] for a in agents[1:]], [None, "cross_dup", None])

    def test_compaction_calls_and_reported_cost(self):
        rows = [asst("m1", usage(0, 1_000_000), minute=1),
                {"type": "cost-state", "startTime": 1000 * 1796119200, "totalCostUSD": 8.5}]  # 10:00 UTC
        call = [{"type": "attachment", "timestamp": at(1), "attachment": {"sent": {"model": OPUS}}},
                {"type": "attachment", "timestamp": at(1),
                 "attachment": {"came": {"requestId": "r", "usage": usage(1_000_000, out=0)}}}]
        sid, agents = parse_session(self.session(rows, {"model-calls/calls.jsonl.record": call}))
        s, _ = analyze_session(sid, agents)
        self.assertEqual([a["type"] for a in agents], ["main", "(compaction)"])
        self.assertAlmostEqual(s["usd"], 8.2, places=2)
        self.assertEqual(s["check"]["reported"], 8.5)
        self.assertAlmostEqual(s["check"]["ours"], 8.2, places=2)


class AgentMapTest(TempCase):
    def run_with_rounds(self):
        """main launches SECRET-critic; it asks for changes, a coder works, then the critic is woken after 20 minutes."""
        def tool(tid, name, inp, res, minute):
            r = result(tid, "ok", minute)
            r["toolUseResult"] = res
            return [asst("m-" + tid, usage(0, 1_000), [(tid, name, inp)], minute), r]
        main = [user("<command-name>/SECRET-flow</command-name><command-args>SECRET task</command-args>"),
                *tool("L1", "Agent", {"prompt": "x" * 400, "description": "SECRET"}, {"agentId": "crit"}, 0),
                *tool("L2", "Agent", {"prompt": "x" * 400}, {"agentId": "code"}, 5),
                *tool("M1", "SendMessage", {"to": "crit", "message": "again"}, {"resumedAgentId": "crit"}, 20)]
        back = lambda tid, text: [(tid, "SubagentHandback", {"message": text})]
        critic = [asst("c1", usage(0, 30_000, ttl="5m"), minute=1),
                  asst("c2", usage(30_000, 170_000, ttl="5m"), back("h1", "## Verdict: CHANGES REQUIRED"), minute=2),
                  user("again", 20, isSidechain=True, isMeta=True),
                  *[asst(f"c{i}", usage(0 if i == 3 else 200_000, 200_000 if i == 3 else 100, ttl="5m"),
                         back("h2", "Verdict: **APPROVED**") if i == 9 else (), minute=21) for i in range(3, 10)]]
        coder = [asst("d1", usage(0, 30_000, ttl="5m"), minute=6)]
        p = self.session(main, {"agent-crit.jsonl": critic, "agent-code.jsonl": coder})
        for aid, tid, kind in (("crit", "L1", "SECRET-critic"), ("code", "L2", "SECRET-coder")):
            write(os.path.join(p[:-6], "subagents", f"agent-{aid}.meta.json"),
                  [{"agentType": kind, "toolUseId": tid, "description": "SECRET"}])
        return analyze_session(*parse_session(p))[1]

    def test_rounds_and_advice(self):
        d = self.run_with_rounds()
        self.assertEqual([(r["type"], r["round"], r["turns"], r["verdict"]) for r in d["rounds"]],
                         [("SECRET-critic", 1, 2, "changes"), ("SECRET-coder", 1, 1, None), ("SECRET-critic", 2, 7, "approved")])
        subs = sum(a["usd"] for a in d["agents"] if a["type"] != "main")
        self.assertAlmostEqual(sum(r["usd"] for r in d["rounds"]), subs)
        last = d["rounds"][2]
        self.assertEqual((last["cheaper"], last["by"]), ("fresh", "main"))
        # resuming: 200k written, then read on 6 more turns. Fresh: 30k start-up treated the same way.
        rate = (5 + 6 * 0.2) / 1e6
        self.assertAlmostEqual(last["saving"], (200_000 - 30_000 - 20_000) * rate, places=4)
        self.assertAlmostEqual(last["break_even"], 170_000, delta=5)
        critic = next(r for r in role_map([d])["roles"] if r["type"] == "SECRET-critic")
        self.assertEqual((critic["verdicts"], critic["changes"], critic["agents"], critic["rounds"]), (2, 1, 1, 2))
        self.assertAlmostEqual(critic["rework_usd"], d["rounds"][1]["usd"])

    def test_verdicts_are_stated_not_guessed(self):
        for text, want in [("## 1. Verdict: CHANGES REQUIRED\nOne blocker", "changes"), ("Verdict: not approved yet", "changes"),
                           ("**Verdict: APPROVE.** I found no blockers", "approved"), ("Stage two: NOT READY, text only", "changes"),
                           ("All tests pass and it looks good", None), ("I found several problems", None),
                           ("x" * 2000 + "\nVerdict: approved", "approved")]:
            self.assertEqual(verdict(text), want, text[:40])

    def test_report_and_sharing(self):
        d = self.run_with_rounds()
        plain, shared = build([d]), build([d], share=True)
        self.assertIn("SECRET-critic", plain)
        self.assertIn("Start a fresh agent", plain)
        self.assertIn("handoff-<role>-<number>.md", plain)  # one file per agent, so they can't overwrite each other
        for word in ("SECRET", "/repo", os.path.basename(self.dir)):
            self.assertNotIn(word, shared)
        self.assertIn("reviewer-1", shared)
        d["summary"]["usd_by_model"]["arn:aws:SECRET"] = 1.0
        d["agents"][0]["model"] = "SECRET-gateway"
        from cctune.report import anonymize
        blob = json.dumps(anonymize([d]))  # what `serve --share` shows
        for word in ("SECRET", "/repo", os.path.basename(self.dir), d["summary"]["id"]):
            self.assertNotIn(word, blob)
        self.assertNotIn("can't be measured", plain)  # both critic reports state a verdict
        self.assertIsNone(build([]))
        solo = analyze_session(*parse_session(self.session([asst("m", usage(0, 9))], sid="solo")))[1]
        self.assertIn("Nothing stands out", build([solo]))


class LimitsTest(unittest.TestCase):
    NOW = 1_800_000_000

    def session(self, log, hits=()):
        return {"turn_log": [["m", t, u] for t, u in log], "summary": {"limit_hits": list(hits), "title": "", "id": "x"}}

    def test_sizes_from_blocks_and_samples(self):
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat().replace("+00:00", "Z")
        end = self.NOW - 86400
        d = self.session([(end - 6 * 3600, 99), (end - 4 * 3600, 20), (end - 3600, 10), (self.NOW - 60, 8)],
                         [{"ts": iso(end - 600), "type": "five_hour", "resets_at": end}])
        live = self.NOW + 3600
        samples = [{"t": self.NOW - 30, "five_hour": {"pct": 20, "resets_at": live}},
                   {"t": self.NOW - 20, "five_hour": {"pct": 3, "resets_at": live}}]  # an idle session's old number
        z = limits.sizes([d], samples, self.NOW)
        self.assertEqual(z, {"five_hour": {"low": 30, "high": 40, "n": 2}})  # work before the window doesn't count
        rows = limits.check([self.session([(1, 5), (2, 5)])], [d], samples, self.NOW)
        self.assertEqual([(r["used"], r["answer"]) for r in rows], [(20, "yes"), (None, "unknown")])
        self.assertEqual(limits.check([d], [d], samples, live + 1)[0]["used"], 0)  # that window is over

    def test_fits_only_when_all_estimates_agree(self):
        size = {"low": 30, "high": 40}
        for typical, most, used, want in [(10, 20, 0, "yes"), (10, 35, 0, "maybe"), (35, 35, 0, "maybe"),
                                          (41, 50, 0, "no"), (10, 20, 80, "no"), (1, 1, 100, "no")]:
            self.assertEqual(limits.fits({"typical": typical, "most": most}, size, used), want)

    def test_busiest_stretch_and_share(self):
        self.assertEqual(limits.busiest([["a", 1, 5], ["b", 100, 7], ["c", 150, 1]], 60), 8)
        self.assertEqual(limits.share(30, {"low": 30, "high": 60}), "50-100%")
        self.assertIsNone(limits.plan([self.session([(1, 1)])], []))  # API users see no plan section


class StoreTest(TempCase):
    def test_continued_sessions_count_once(self):
        shared = asst("m1", usage(0, 100_000))
        self.session([shared], sid="old")
        time.sleep(0.02)
        self.session([shared, asst("m2", usage(100_000, 100), minute=1)], sid="new")
        code = ("import json; from cctune import store; "
                "print(json.dumps({d['summary']['id']: [d['summary']['turns'], d['summary']['tokens']] for d in store.scan()}))")
        env = dict(os.environ, CCTUNE_HOME=os.path.join(self.dir, "home"), CCTUNE_PROJECTS=self.dir)
        for _ in range(2):  # cold and cached
            out = json.loads(subprocess.check_output([sys.executable, "-c", code], env=env, cwd=ROOT))
            self.assertEqual(out["old"][0] + out["new"][0], 2)
            self.assertEqual(sum(v[1]["cache_write"] for v in out.values()), 100_100)

    def test_compare(self):
        def run(day, usd):
            return {"summary": {"workflow": "w", "start": f"2026-12-{day:02d}T00:00:00Z", "usd": usd, "turns": 10,
                                "waste_pct": 0, "peak_ctx": 1, "prompts": 1, "interrupts": 0, "tool_errors": 0,
                                "tool_calls": 5}}
        c = compare([run(1, 10), run(2, 20), run(3, 30), run(8, 5)], "w", 1796428800)  # 2026-12-05
        self.assertEqual((c["n"], c["enough"]), ({"before": 3, "after": 1}, False))
        self.assertEqual((c["rows"][0]["before"], c["rows"][0]["after"]), (20, 5))
        self.assertEqual(workflow_report([], "none")["suggestions"], [])


class HookTest(TempCase):
    def hook(self, data, mode):
        env = dict(os.environ, CCTUNE_HOME=os.path.join(self.dir, "home"), CCTUNE_MODE=mode)
        r = subprocess.run([sys.executable, os.path.join(ROOT, "cctune", "hook.py")],
                           input=data if isinstance(data, str) else json.dumps(data),
                           capture_output=True, text=True, env=env, cwd=self.dir)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout)["hookSpecificOutput"] if r.stdout.strip() else None

    def log(self):
        try:
            with open(os.path.join(self.dir, "home", "interventions.jsonl")) as f:
                return [json.loads(x) for x in f]
        except FileNotFoundError:
            return []

    def file(self, name, text):
        p = os.path.join(self.dir, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def ev(self, tool, inp, when="Pre", **kw):
        return {"hook_event_name": f"{when}ToolUse", "session_id": "s", "cwd": self.dir, "tool_name": tool,
                "tool_input": inp, "tool_response": {"stdout": "ok"}, **kw}

    def test_enforce_denies_reread_once(self):
        f = self.file("a.py", "x\n")
        pre, post = self.ev("Read", {"file_path": f}), self.ev("Read", {"file_path": f}, "Post")
        self.assertIsNone(self.hook(pre, "enforce"))
        self.assertIsNone(self.hook(pre, "enforce"))      # the first read never succeeded: not a re-read
        self.hook(post, "enforce")
        self.assertIsNone(self.hook({**pre, "agent_id": "sub"}, "enforce"))  # another agent has its own context
        self.assertEqual(self.hook(pre, "enforce")["permissionDecision"], "deny")
        self.assertIsNone(self.hook(pre, "enforce"))      # an identical retry goes through
        self.file("a.py", "changed\n")
        self.assertIsNone(self.hook(pre, "enforce"))

    def test_duplicate_registration_handles_each_call_once(self):
        f = self.file("a.py", "x\n")
        for _ in range(2):
            self.assertIsNone(self.hook(self.ev("Read", {"file_path": f}, tool_use_id="t1"), "enforce"))
            self.assertIsNone(self.hook(self.ev("Read", {"file_path": f}, "Post", tool_use_id="t1"), "enforce"))
        self.assertEqual(self.hook(self.ev("Read", {"file_path": f}, tool_use_id="t2"), "enforce")["permissionDecision"], "deny")

    def test_shadow_only_logs_and_advise_hints(self):
        self.file("big.md", "some line of text\n" * 2000)
        inp = {"command": "cat big.md"}
        self.assertIsNone(self.hook(self.ev("Bash", inp), "shadow"))
        self.assertIsNone(self.hook(self.ev("Bash", inp, "Post"), "shadow"))
        self.assertEqual([(r["rule"], r["action"]) for r in self.log()], [("large_read", "would_deny")])
        self.assertIsNone(self.hook(self.ev("Bash", inp, session_id="s2"), "advise"))
        self.assertIn("grep -n", self.hook(self.ev("Bash", inp, "Post", session_id="s2"), "advise")["additionalContext"])

    def test_no_false_alarms(self):
        self.file("big.py", "some line of text\n" * 2000)
        png = self.file("shot.png", "x" * 100_000)
        for tool, inp in [("Read", {"file_path": png}), ("Read", {"file_path": "big.py", "offset": 1, "limit": 50}),
                          ("Bash", {"command": "python3 - <<'EOF'\ns = 'cat big.py'\nEOF"}),
                          ("Bash", {"command": "make && cat big.py"})]:
            self.assertIsNone(self.hook(self.ev(tool, inp), "enforce"), inp)
        self.assertEqual(self.log(), [])

    def test_waking_an_idle_agent(self):
        tr = self.session([asst("m", usage())])
        sub = os.path.join(tr[:-6], "subagents", "agent-abc.jsonl")
        write(sub, [asst("a", usage(150_000, 1_000))])
        ev = self.ev("SendMessage", {"to": "abc", "message": "next round"}, transcript_path=tr)
        self.assertIsNone(self.hook(ev, "enforce"))       # still warm
        os.utime(sub, (time.time() - 1200,) * 2)
        self.assertIn("151k", self.hook(ev, "enforce")["permissionDecisionReason"])
        self.assertIsNone(self.hook(ev, "enforce"))       # sent again: allowed

    def test_advise_blocks_only_waking_an_idle_agent(self):
        tr = self.session([asst("m", usage())])
        sub = os.path.join(tr[:-6], "subagents", "agent-abc.jsonl")
        write(sub, [asst("a", usage(150_000, 1_000))])
        os.utime(sub, (time.time() - 1200,) * 2)
        ev = self.ev("SendMessage", {"to": "abc", "message": "next round"}, transcript_path=tr)
        out = self.hook(ev, "advise")
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("send the same message again", out["permissionDecisionReason"])
        self.assertIsNone(self.hook(ev, "advise"))        # sent again: allowed
        self.file("big.md", "some line of text\n" * 2000)
        inp = {"command": "cat big.md"}
        self.assertIsNone(self.hook(self.ev("Bash", inp), "advise"))
        self.assertNotIn("retry", self.hook(self.ev("Bash", inp, "Post"), "advise")["additionalContext"])
        self.assertIn("retry", self.hook(self.ev("Bash", inp, session_id="s2"), "enforce")["permissionDecisionReason"])

    def test_output_saved_to_a_file_is_not_flagged(self):
        self.file("big.md", "some line of text\n" * 2000)
        big = {"stdout": "x" * 30_000}
        saved = {**big, "persistedOutputPath": "/tmp/out.txt", "persistedOutputSize": 50_000}
        for cmd in ("cat big.md", "git diff"):
            pre, post = self.ev("Bash", {"command": cmd}), self.ev("Bash", {"command": cmd}, "Post")
            self.assertIsNone(self.hook(pre, "advise"))
            self.assertIsNone(self.hook({**post, "tool_response": saved}, "advise"))
            self.assertIsNone(self.hook(pre, "advise"))
            hint = self.hook({**post, "tool_response": big}, "advise")["additionalContext"]
            self.assertNotIn("already ran", hint)         # the first output never reached the context

    def test_bad_input_is_harmless(self):
        for bad in ("not json", "[]", "{}", '{"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": 3}'):
            self.assertIsNone(self.hook(bad, "enforce"))


if __name__ == "__main__":
    unittest.main()
