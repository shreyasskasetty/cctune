---
name: mode
description: Show or change how the cctune live hook behaves - off, shadow (log only), advise (hint after wasteful reads) or enforce (block a wasteful read once).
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
- `advise`: calls run normally; after a reread, a whole read of a big file, a transcript read, a huge
  command output or a message to a large subagent with an expired cache, the agent gets a one-line hint.
- `enforce`: rereads, whole reads of files over about 6k tokens, and messages to large idle subagents are denied once with a reason; an identical
  retry always goes through, so the agent keeps the final say.

Suggest moving one step at a time and checking the dashboard's "Live hook activity" table in between.
