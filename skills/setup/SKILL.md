---
name: setup
description: Set up the optional parts of cctune - the status line that records plan usage (5-hour and weekly limits) for the dashboard, and the plan price used to compare API-equivalent value with what the user pays.
argument-hint: "[statusline | plan <name> <usd-per-month>]"
disable-model-invocation: true
allowed-tools: Bash(${CLAUDE_PLUGIN_ROOT}/scripts/cctune:*)
---

# cctune setup

Requested: $ARGUMENTS

The plugin already registers the live hook. Two parts need a settings change or a value from the user:

1. **Status line.** Show the user what will change with
   `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" install-statusline --print`, and ask before running
   `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" install-statusline`. It edits `~/.claude/settings.json` (a backup is
   written next to it) and wraps any status line already there. Plan usage only appears on Pro/Max plans,
   after the first response of a session. Undo with `install-statusline --uninstall`.
2. **Plan price.** Ask which plan they are on and its monthly price, then run
   `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" plan --name <name> --usd <price>`.

If `cctune install-hooks` was used before installing the plugin, the hook is registered twice. That is
harmless (each tool call is handled once), but they can remove the settings copy with
`"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" install-hooks --uninstall`. Ask before running it.
