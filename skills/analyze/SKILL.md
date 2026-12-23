---
name: analyze
description: Analyze Claude Code token use and cost from local session transcripts. Use when the user asks why a session or workflow is expensive or slow, how many tokens or dollars a session, subagent or skill used, where tokens are wasted, how their agents work together, or asks to profile, audit or review their Claude Code usage or multi-agent setup.
argument-hint: "[session-id-prefix | workflow-name]"
allowed-tools: Bash(${CLAUDE_PLUGIN_ROOT}/scripts/cctune:*)
---

# Analyze token use with cctune

cctune reads the transcripts under `~/.claude/projects` locally. Nothing leaves the machine.
Run it as `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune"` (Python 3.9+, stdlib only).

Argument: $ARGUMENTS

## Steps

0. **No session or workflow named?** Run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" report` and summarize it: what was
   spent, the first change to make, and what the agent map shows. With a workflow name, add `--workflow <name>`. Stop
   there unless the user wants one session in detail.
1. **Find the session.** Run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" scan --days 7 --limit 20`.
   The first column is the session id prefix; `*` marks sessions active in the last 5 minutes.
   If the argument looks like an id prefix, use it. If it names a workflow (a slash-command skill),
   pick that workflow's sessions. Otherwise use the session the user described, or the most expensive recent one.
2. **Break it down.** Run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" session <id-prefix>`. It prints cost per
   agent and findings in three groups. Keep them apart when you report:
   - *Measured waste*, money spent twice. `cache_rebuild`: cached context was written again, usually because an
     agent or the conversation sat idle past its cache lifetime (5 minutes for subagents, 1 hour for the main
     conversation). `reread`: content that was already in context.
   - *Possible savings*, upper bounds. `oversize`: large whole-file reads or outputs. `cross_dup`: lines another
     agent had already read. The agent may have needed them.
   - *Worth knowing*, overlapping with the above. `context_bloat`: context above 150k. `base_context`: start-up
     context from tools, skills and MCP servers. `transcript_read`, `tool_errors`.
3. **For a repeated workflow**, run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" suggest --workflow <name>` for ranked
   config changes across its recent runs.
4. **Report** in a few lines: total API-equivalent cost, which agents dominate, the top 3 waste sources with
   their cost, and the concrete change for each (which skill or agent file, and what to change).
   Dollar figures are API-equivalent prices; on a Pro/Max plan they show relative weight, not a bill.

If the user doubts the totals, run `cctune verify`, which compares them with Claude Code's own records.

Don't edit any skill, agent or settings file here. Offer `/cctune:tune <workflow>` to apply the changes.
