---
name: mode
description: Show or change how the cctune live hook behaves - off, shadow (log only), advise (hint after wasteful reads, block waking a large idle subagent once) or enforce (block a wasteful read once).
argument-hint: "[off|shadow|advise|enforce]"
disable-model-invocation: true
allowed-tools: Bash(${CLAUDE_PLUGIN_ROOT}/scripts/cctune mode*)
---

# cctune hook mode

Requested: $ARGUMENTS

- No argument: run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" mode` and explain the current mode in one line.
- Otherwise run `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" mode <mode>`. It applies from the next tool call.

Modes:
- `off`: the hook does nothing.
- `shadow` (default): logs what it would have done; agents see nothing.
- `advise`: calls run normally; after a reread, a whole read of a big file, a transcript read, or a huge
  command output, the agent gets a one-line hint. One exception: a message to a large subagent with an expired
  cache is denied once, because after the call the cost is already paid. An identical retry goes through.
- `enforce`: rereads, whole reads of files over about 6k tokens, and messages to large idle subagents are denied once with a reason; an identical
  retry always goes through, so the agent keeps the final say.

Suggest moving one step at a time and checking the dashboard's "Live hook activity" table in between.
