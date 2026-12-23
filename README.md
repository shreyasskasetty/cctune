# cctune

[![tests](https://github.com/shreyasskasetty/cctune/actions/workflows/test.yml/badge.svg)](https://github.com/shreyasskasetty/cctune/actions/workflows/test.yml)

Observe and tune Claude Code token usage, especially in multi-agent workflows, without making the work worse.

cctune reads the transcripts Claude Code already writes (`~/.claude/projects/**/*.jsonl`, including subagent transcripts) and:

1. **Measures** price-weighted tokens per session, agent and day. It also shows how context grows over turns and what each tool result costs while it stays in context.
2. **Detects waste**: re-reads of unchanged files, the same file read by several subagents, whole-file dumps, huge command output, raw transcript reads, and agents whose context keeps growing.
3. **Suggests config changes** per workflow (skill), ranked by estimated impact and risk. It can export them as a prompt for Claude Code to apply.
4. **Intervenes live** with an optional hook. The hook nudges a running agent, or in enforce mode blocks a wasteful read once; a retry always goes through.
5. **Tracks improvement** on a local dashboard: cost per run of each workflow over time, so you can see whether a change helped.

No dependencies. Python 3.9+ stdlib only. Everything stays on your machine.

## Quick start

```bash
git clone https://github.com/shreyasskasetty/cctune && cd cctune
pip install -e .            # or run in place with: python3 -m cctune ...
cctune scan                 # sessions table in the terminal
cctune session <id-prefix>  # per-agent breakdown and findings
cctune serve                # dashboard at http://127.0.0.1:8765
cctune suggest --workflow my-skill --out improve.md
claude "$(cat improve.md)"  # let Claude apply the suggestions, then compare runs on the dashboard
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
| `advise` | after a wasteful call, adds a short hint to the agent's context (PostToolUse `additionalContext`) |
| `enforce` | denies a re-read of an unchanged file, or a whole read of a large file, **once** with an explanation; an identical retry is always allowed |

The hook never returns `allow`, so it never bypasses permission prompts. Any internal error is swallowed, so it can't break a tool call. Its state resets on compaction.

Recommended rollout: run in `shadow` for a few days, check on the dashboard that the flagged calls really were waste, then move to `advise`.

## Subscription usage and cost

- **API-equivalent cost**: every API response in your transcripts is priced at list rates for its model (`cctune/pricing.py`, overridable with `prices` in the config). Cache writes are priced by their real TTL: 1.25× input for 5 minutes, 2× for 1 hour.
- **Plan limits**: Claude Code shares your 5-hour and weekly limit usage only with status line scripts. `cctune install-statusline` adds one that shows `5h 24% · 7d 41% · ctx 34%` and logs samples to `~/.cctune/usage.jsonl` for the dashboard. If you already had a status line, it is kept and its output shown first. `--uninstall` restores it.
- **Value**: `cctune plan --name Max --usd 100` makes the dashboard compare this month's API-equivalent usage with what you pay. It also estimates how many API dollars 1% of each window is worth.
- **Limit hits**: requests blocked by a 5-hour or weekly limit are read from the transcripts, so this history goes back as far as your transcripts do.

## How "weighted tokens" work

Dollar figures come from `pricing.py`. The waste heuristics use relative weights (default: input 1.0, cache write 2.0, cache read 0.05, output 5.0, calibrated to Opus 5.5 with 1-hour cache writes). Change them with `weights` in `~/.cctune/config.json`.

Avoidable cost is a **heuristic upper bound**. Per tool result, it is the tokens written to cache plus the tokens re-read on every later turn until compaction, counted when that result was a redundant re-read or a duplicate of another agent's read. For oversize dumps, only the part over ~4k tokens counts.

## Roadmap

- Benchmark harness: run task × config × N seeds in worktrees and plot the Pareto frontier of success vs cost.
- Record config hashes per run, so the dashboard can mark when a workflow's prompts changed.
- Contextual-bandit model routing per agent role.
- More detectors: dead-end exploration, retry loops, cache-breaking config changes.

## Contributing

Contributions are welcome, especially new waste detectors, live hook rules and the benchmark harness. See [CONTRIBUTING.md](CONTRIBUTING.md). The key rules: stdlib only, the hook must never hurt the agent, measure before claiming savings, and nothing leaves the user's machine.

## License

Apache-2.0
