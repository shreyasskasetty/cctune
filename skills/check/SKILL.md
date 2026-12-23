---
name: check
description: Check whether a multi-agent workflow run fits in what is left of the user's Claude plan limits (5-hour and weekly). Use before starting a large run, or when the user asks whether they have enough usage left, or how to avoid hitting their limit.
argument-hint: "[workflow-name]"
allowed-tools: Bash(${CLAUDE_PLUGIN_ROOT}/scripts/cctune:*)
---

# Does this run fit in my limits?

Run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" check <workflow>` (leave the name out to use the most common workflow).

1. Give the answer first, then what is left and what a run usually needs. Keep the ranges: the limit sizes are estimates.
2. If it doesn't fit, suggest waiting for the reset it prints, or splitting the work at a natural phase boundary.
3. If it might not fit, suggest that each agent save handoff notes to its own file as it goes, so work can continue in
   fresh agents after a pause. Waking large idle agents after a pause writes their whole context to the cache again.
4. If usage is unknown, suggest `/cctune:setup` for the status line, or `/usage`.

Don't start, stop or postpone any work yourself.
