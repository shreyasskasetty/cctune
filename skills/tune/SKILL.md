---
name: tune
description: Apply cctune's token-saving suggestions to a multi-agent workflow's skill and subagent files, after the user approves each change. Use when the user asks to make a workflow, skill or set of subagents cheaper or more token-efficient without losing accuracy.
argument-hint: "<workflow-name>"
disable-model-invocation: true
allowed-tools: Bash(${CLAUDE_PLUGIN_ROOT}/scripts/cctune:*), Read, Grep, Glob
---

# Tune a workflow with cctune

Workflow: $ARGUMENTS (if empty, run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" scan --days 30` and ask which one).

1. Run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" suggest --workflow <name> --last 12`. It prints a prompt with the
   workflow's per-agent cost, the waste it measured and ranked suggestions (shared context packs, splitting big
   files, splitting phases, handoff files instead of transcripts, model routing).
2. Find the workflow's files: `.claude/skills/<name>/SKILL.md`, the subagents it launches in `.claude/agents/`,
   and the shared docs they all read (for example a PATTERNS.md). Read only the parts you need.
3. For each suggestion, propose the smallest edit that addresses it and say what the pattern costs today, using
   the measured numbers. Amounts marked "upper bound" are not promised savings, and suggestions can overlap. Keep anything that protects accuracy: required checks, review steps, test runs.
   Treat model routing (a cheaper model for a role) as a trade-off and flag it as one.
4. Ask the user before editing any file, and list the files you plan to change. Make only the approved edits.
5. After editing, record the change: `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" mark "<what changed>" --workflow <name>`.
   Tell the user to run `cctune compare --workflow <name>` (or open the dashboard) after about 5 more runs. It shows
   cost next to quality signals. Fewer runs than that prove nothing, because tasks differ in size.
