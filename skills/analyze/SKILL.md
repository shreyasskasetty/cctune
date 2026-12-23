---
name: analyze
description: Analyze Claude Code token use and cost from local session transcripts. Use when the user asks why a session or workflow is expensive or slow, how many tokens or dollars a session, subagent or skill used, where tokens are wasted, or asks to profile, audit or review their Claude Code usage.
argument-hint: "[session-id-prefix | workflow-name]"
allowed-tools: Bash(${CLAUDE_PLUGIN_ROOT}/scripts/cctune:*)
---

# Analyze token use with cctune

cctune reads the transcripts under `~/.claude/projects` locally. Nothing leaves the machine.
Run it as `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune"` (Python 3.9+, stdlib only).

Argument: $ARGUMENTS

## Steps

1. **Find the session.** Run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" scan --days 7 --limit 20`.
   The first column is the session id prefix; `*` marks sessions active in the last 5 minutes.
   If the argument looks like an id prefix, use it. If it names a workflow (a slash-command skill),
   pick that workflow's sessions. Otherwise use the session the user described, or the most expensive recent one.
2. **Break it down.** Run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" session <id-prefix>`. It prints cost per
   agent (main plus each subagent), peak context, the avoidable share, and findings:
   - `context_bloat`: context grew past ~150k; every later turn re-reads all of it from cache.
   - `reread`: the same file read again with no change in between.
   - `oversize`: a single tool result far larger than needed (whole-file reads, unfiltered logs).
   - `cross_dup`: several subagents read the same files, each paying for them.
   - `transcript_read`: an agent read a raw `.jsonl` transcript.
   - `tool_errors`: repeated failing tool calls.
3. **For a repeated workflow**, run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" suggest --workflow <name>` for ranked
   config changes across its recent runs.
4. **Report** in a few lines: total API-equivalent cost, which agents dominate, the top 3 waste sources with
   their estimated saving, and the concrete change for each (which skill or agent file, and what to change).
   Dollar figures are API-equivalent prices; on a Pro/Max plan they show relative weight, not a bill.

Don't edit any skill, agent or settings file here. Offer `/cctune:tune <workflow>` to apply the changes.
