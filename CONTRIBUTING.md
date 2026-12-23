# Contributing to cctune

Thanks for helping. cctune has one goal: **spend fewer tokens in Claude Code without making the work worse.** Every change is judged against both halves of that sentence.

## Getting started

```bash
git clone https://github.com/shreyasskasetty/cctune && cd cctune
python3 -m unittest discover -s tests   # no dependencies, Python 3.9+
python3 -m cctune scan                  # runs against your own ~/.claude/projects
python3 -m cctune serve                 # dashboard on http://127.0.0.1:8765
```

To work without touching your real data, point cctune elsewhere:

```bash
CCTUNE_HOME=/tmp/cctune-dev CCTUNE_PROJECTS=/path/to/sample/projects python3 -m cctune serve
```

## Ground rules

1. **Stdlib only.** Install is a `git clone`. No runtime dependencies, including in the dashboard (vanilla JS and SVG, no CDN).
2. **The live hook must never hurt the agent.** In `cctune/hook.py`:
   - never raise, and never block on anything slow; it runs on every tool call
   - never return `permissionDecision: "allow"`, which would bypass the user's permission prompts
   - `enforce` mode may deny a call once, but an identical retry always goes through. `advise` may do this only for rules in `BLOCK_IN_ADVISE`, where a hint after the call is too late
   - new rules start as `shadow`-only until data shows they are right
3. **Measure before claiming savings.** "Avoidable" numbers are heuristics, so label them that way. A change that lowers tokens but could lower task quality needs evidence, such as runs compared on the dashboard or, once it exists, the benchmark harness.
4. **Privacy.** Everything stays on the user's machine. The dashboard binds to `127.0.0.1` only. Don't add telemetry or network calls, and never commit real transcripts. Test fixtures must be synthetic.
5. **Transcripts are an undocumented format.** Parse defensively: skip unknown records, and never crash on a missing field.

## Where things live

| File | What it does |
|---|---|
| `cctune/parse.py` | transcript → per-agent turns, tokens, tool results, limit hits |
| `cctune/reads.py` | which files a tool call reads or writes; shared by the parser and the hook |
| `cctune/pricing.py` | list prices per model; per-turn USD with 5m/1h cache-write split |
| `cctune/analyze.py` | waste detectors, session findings, workflow suggestions, the "improve" prompt |
| `cctune/agentmap.py` | who starts whom, rounds of work, fresh agent vs waking the old one, review loops |
| `cctune/limits.py` | plan limits: estimated size, what a workflow uses, whether a run fits |
| `cctune/report.py` | `cctune report`, and the anonymized copy behind `--share`. New fields are hidden until added to its allow-lists |
| `cctune/store.py` | scanning with an mtime cache in `~/.cctune/cache` |
| `cctune/hook.py` | live PreToolUse/PostToolUse hook (shadow / advise / enforce) |
| `cctune/statusline.py` | status line: plan-limit display + samples for the dashboard |
| `cctune/server.py`, `static/index.html` | local dashboard |
| `.claude-plugin/`, `hooks/hooks.json`, `skills/`, `scripts/cctune` | Claude Code plugin: manifest, marketplace entry, hook registration, skills, and the wrapper the skills call. Check with `claude plugin validate .` |

## Good first contributions

- **A new detector**, e.g. dead-end exploration, retry loops, or config changes that break the cache. Add it in `parse.py`/`analyze.py` with a synthetic-transcript test in `tests/`.
- **A live rule** in `hook.py`, shadow-only first, with a test for each mode.
- **Pricing updates** in `pricing.py`, with a link to the source.
- **Dashboard views.** Keep to the existing palette and chart conventions: one y-axis, legend for 2+ series, a table view where it helps.

Bigger items on the roadmap (open an issue to discuss first):
- a benchmark harness (task × config × N seeds in worktrees → success-vs-cost Pareto chart)
- per-run config hashes, so trends can be tied to prompt changes
- model routing per agent role (contextual bandit)

## Pull requests

- Keep PRs small and focused, with tests for new behavior (`python3 -m unittest discover -s tests` must pass).
- For detector or hook changes, describe a real situation it catches and how you checked it doesn't fire on legitimate work.
- Never include transcript content from real sessions in issues or PRs. Redact or synthesize it.
