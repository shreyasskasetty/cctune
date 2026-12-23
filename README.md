# cctune

[![tests](https://github.com/shreyasskasetty/cctune/actions/workflows/test.yml/badge.svg)](https://github.com/shreyasskasetty/cctune/actions/workflows/test.yml)

**Get more out of your Claude plan. See which agents use up your limits, and what to change first.**

![Agent map from cctune: an orchestrator and six kinds of subagent, with each one's cost, rounds of work and observations](https://raw.githubusercontent.com/shreyasskasetty/cctune/main/docs/agent-map.png)

*Six real runs of a coding workflow, $287 of work at API prices. In 19 of 22 later rounds, waking the old coder agent cost more than a new one should have. Agent names are anonymized. The savings are estimates: we haven't measured a before and after yet.*

```bash
uvx --from git+https://github.com/shreyasskasetty/cctune cctune report
```

One command, no setup, nothing leaves your machine. On a Pro or Max plan it shows how much of your limits your work uses. If you pay per token, the same numbers are your cost. An excerpt from a real report:

```
You ran out 4 times in the last 30 days: 1x weekly limit, 3x 5-hour limit.
A typical `workflow-2` run uses 43-107% of a 5-hour limit and 15-24% of a weekly limit.
A full week fits about 5.0-7.8 average runs. "Start a fresh agent for later rounds"
could make that 5.6-8.7, if its estimated saving holds.

$322 of usage at API prices in the last 30 days: 17 sessions, 60 subagents.
$51.21 (16%) went to work that was paid for twice.
The first thing to change: start a fresh agent for later rounds (about $30.23).

main .........................  33%  $94.17
├─ coder-1 ...................  25%  $70.53   10 started, 22 woken again
├─ reviewer-1 ................  20%  $56.43   20 started, 11 woken again
├─ tester-1 ..................  10%  $27.96   12 started, 4 woken again
...
- reviewer-1: asked for changes in 16 of 29 reviews (55%); the reviews cost $52.67.
  The work that followed those verdicts cost $52.97.
```

`cctune report --share` leaves out names, titles, paths and text, so you can post it. `cctune serve --share` does the same for a dashboard screenshot. **Does its top suggestion fit your setup? [Tell us](https://github.com/shreyasskasetty/cctune/issues/new?template=report-feedback.md), right or wrong.** So far the advice is based on few setups.

cctune reads the transcripts Claude Code already writes (`~/.claude/projects/**/*.jsonl`, including subagent transcripts) and:

1. **Measures** what each session, agent and day cost at API list prices, how context grows, and what each tool result costs while it stays in context.
2. **Finds waste**: context written to the cache a second time because the cache had expired (the largest item in our own multi-agent runs), repeated reads, oversized dumps, and files that several subagents read. Measured waste and upper-bound estimates are reported separately.
3. **Suggests config changes** per workflow (skill), with dollar amounts and risk. It can export them as a prompt for Claude Code to apply.
4. **Intervenes live** with an optional hook. The hook nudges a running agent. It can also block a wasteful call once; a retry always goes through.
5. **Tracks improvement**: mark a change, then compare cost and quality signals of the runs before and after it.

No dependencies. Python 3.9+ stdlib only. Everything stays on your machine ([privacy](https://github.com/shreyasskasetty/cctune/blob/main/PRIVACY.md)).

## Install as a Claude Code plugin

```
/plugin install cctune --marketplace shreyasskasetty/cctune
```

On older Claude Code: `/plugin marketplace add shreyasskasetty/cctune`, then `/plugin install cctune@cctune`.

The plugin registers the live hook (in `shadow` mode, so it only logs) and adds these skills:

| skill | what it does |
|---|---|
| `/cctune:analyze [session or workflow]` | cost per agent, waste findings and the fixes. Also triggers on its own when you ask "why was that session so expensive?" |
| `/cctune:tune <workflow>` | proposes edits to a workflow's skill and subagent files from measured waste, and applies only the ones you approve |
| `/cctune:check [workflow]` | before a big run: does it fit in what is left of your 5-hour and weekly limits? |
| `/cctune:dashboard` | starts the local dashboard |
| `/cctune:mode [off\|shadow\|advise\|enforce]` | shows or changes the hook mode |
| `/cctune:setup` | optional status line for plan usage, and your plan price |

The plugin needs `python3` (3.9+) on your PATH. If you also ran `cctune install-hooks`, the hook is registered twice; that is harmless, since each tool call is handled once, but `cctune install-hooks --uninstall` removes the extra copy.

## Quick start (CLI)

```bash
git clone https://github.com/shreyasskasetty/cctune && cd cctune
pip install -e .            # or run in place with: python3 -m cctune ...
cctune report               # start here: spending, top changes, how your agents work together
cctune check my-skill       # does another run fit in what is left of your plan limits?
cctune scan                 # sessions table in the terminal
cctune session <id-prefix>  # per-agent breakdown and findings
cctune serve                # dashboard at http://127.0.0.1:8765
cctune verify               # check cctune's costs against Claude Code's own totals
cctune suggest --workflow my-skill --out improve.md
claude "$(cat improve.md)"  # let Claude apply the suggestions
cctune mark "handoff files between phases" --workflow my-skill
cctune compare --workflow my-skill   # after some more runs: before vs after
```

## Live hook

```bash
cctune install-hooks --print   # see what would be added
cctune install-hooks           # add to ~/.claude/settings.json (backs up first; existing hooks are kept)
cctune install-hooks --project /path/to/repo   # or only for one repo (.claude/settings.local.json)
cctune mode shadow|advise|enforce|off
cctune install-hooks --uninstall
```

| mode | effect on the agent |
|---|---|
| `shadow` (default) | none: only logs what it would have done, shown under "Live hook activity" |
| `advise` | after a wasteful call, adds a short hint to the agent's context (PostToolUse `additionalContext`). Exception: `stale_resume` is denied **once**, because after the call the money is already spent |
| `enforce` | denies a wasteful call **once** with an explanation; an identical retry is always allowed |

| rule | fires when |
|---|---|
| `stale_resume` | an agent messages a subagent that has been idle for over 5 minutes and holds over 80k tokens: its cache has expired, so the whole context is written again |
| `reread` | the exact read already succeeded in this agent's context and the file has not changed |
| `large_read` | whole files of more than about 6k tokens are read |
| `transcript_read` | a raw session transcript is read (hint only, never blocked) |
| `big_output` | a command printed more than about 8k tokens (hint only) |

Output that Claude Code saved to a file is not flagged: the agent saw only a short preview.

Commands that do more than read are never blocked. Each agent has its own record. If you installed the hook before `stale_resume` existed, run `cctune install-hooks` again to add the `SendMessage` matcher.

The hook never returns `allow`, so it never bypasses permission prompts. Any internal error is swallowed, so it can't break a tool call. Its state resets on compaction.

Recommended rollout: run in `shadow` for a few days, check on the dashboard that the flagged calls really were waste, then move to `advise`.

## Subscription usage and cost

- **API-equivalent cost**: every API response in your transcripts is priced at list rates for its model (`cctune/pricing.py`, overridable with `prices` in the config). Cache writes are priced by their real TTL: 1.25× input for 5 minutes, 2× for 1 hour.
- **Plan limits**: Claude Code shares your 5-hour and weekly limit usage only with status line scripts. `cctune install-statusline` adds one that shows `5h 24% · 7d 41% · ctx 34%` and logs samples to `~/.cctune/usage.jsonl` for the dashboard. If you already had a status line, it is kept and its output shown first. `--uninstall` restores it.
- **How big your limits are**: Anthropic doesn't publish how tokens count toward a limit, so cctune estimates the size in API dollars. It uses requests that were blocked (the work since that window began filled the limit) and status line readings (that work divided by the percentage used). Estimates often disagree, so you see a range. Work on claude.ai or another computer isn't visible and makes a limit look smaller than it is.
- **`cctune check [workflow]`** compares what earlier runs used with what is left. It answers yes or no only when every estimate agrees, and otherwise says it might not fit.
- **Value**: `cctune plan --name Max --usd 100` makes the dashboard compare this month's API-equivalent usage with what you pay.
- **Limit hits**: requests blocked by a 5-hour or weekly limit are read from the transcripts, so this history goes back as far as your transcripts do.

## How the numbers are made, and how far to trust them

**Cost.** Every API response in the transcripts, including subagents and compaction calls, is priced at its model's list price and real cache TTL. Responses copied into a continued session are counted once. Claude Code records its own running total in some transcripts; `cctune verify` compares the two. On the maintainer's sessions cctune comes out 0-4% lower, because small background calls (titles, summaries) never reach the transcripts.

**Tool results.** The API reports context size per turn, not per tool result. cctune estimates a result from its length, calibrated per agent on turns with a single result (about 2.5 characters per token, not the usual 4), and caps it at the growth the API reported. A result costs one cache write plus one cache read for every later turn until the context is cut.

**Measured waste** is money the transcript shows was spent twice:
- *Cache rebuilds*: tokens that had been cached and were written again, times the difference between the write and read price. The cause (idle agent, usage limit, model switch, ...) is inferred from the time gap and what happened in between.
- *Re-reads*: a read whose lines were already in that agent's context, compared by content. A read after an edit doesn't count.

"Measured" doesn't mean all of it can be avoided: a fresh agent or a compacted session has its own, smaller, start-up cost.

**Possible savings** are upper bounds: the part of large dumps beyond 6k tokens, and lines another agent had already read. The agent may well have needed them.

**Rounds and fresh agents.** A round runs from an agent's launch, or from a message that wakes it after it finished, until it reports back. For each later round, cctune compares what carrying the old context cost with starting a new agent of that type: its start-up cost, plus 20k tokens to catch up. The break-even figure says how much the new agent could read before the saving is gone. This ignores any extra thinking a fresh agent needs, so treat it as an estimate and test it.

**Verdicts** count only when a report states one ("Verdict: APPROVED", "CHANGES REQUIRED"). cctune never judges tone.

**Before/after comparisons** use medians and need at least 5 runs on each side. Prompts, interruptions and failed tool calls are only rough signals of quality, so check the work itself too.

## Roadmap

- Benchmark harness: run task × config × N seeds in worktrees and plot the Pareto frontier of success vs cost.
- Detect workflow changes automatically instead of with `cctune mark`.
- Contextual-bandit model routing per agent role.
- More detectors: dead-end exploration, retry loops.

## Contributing

Contributions are welcome, especially new waste detectors, live hook rules and the benchmark harness. See [CONTRIBUTING.md](CONTRIBUTING.md). The key rules: stdlib only, the hook must never hurt the agent, measure before claiming savings, and nothing leaves the user's machine.

## License

Apache-2.0
