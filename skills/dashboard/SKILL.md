---
name: dashboard
description: Start the local cctune dashboard that shows sessions, per-agent cost, waste findings, workflow trends and plan usage.
argument-hint: "[port]"
disable-model-invocation: true
allowed-tools: Bash(${CLAUDE_PLUGIN_ROOT}/scripts/cctune:*), Bash(curl -s http://127.0.0.1:*)
---

# Start the cctune dashboard

Port: $ARGUMENTS (default 8765).

1. Check whether it is already running: `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:<port>/api/data?days=1`.
   If that prints 200, just give the user the link.
2. Otherwise start it in the background: `"${CLAUDE_PLUGIN_ROOT}/scripts/cctune" serve --port <port>`.
   It binds to 127.0.0.1 only and reads local transcripts.
3. Give the user `http://127.0.0.1:<port>`. A single session opens with `?session=<id>`.
