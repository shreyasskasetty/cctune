# Privacy

cctune runs on your machine. It has no server, account, analytics or telemetry, and its code makes no network requests.

**What it reads:** the transcripts Claude Code keeps in `~/.claude/projects`. They hold your prompts, code and command output. `cctune` also reads your Claude Code settings when you install its hook or status line, and skill files' locations to tell you where to make a change.

**What it writes:** its settings, a cache of results, change notes, hook events and plan-usage samples, in `~/.cctune`. These can include session titles, first prompts, file paths and shortened commands. Delete the folder to remove them. The install commands edit `~/.claude/settings.json` after making a backup.

**The dashboard** listens on `127.0.0.1` only.

**Skills** such as `/cctune:analyze` run inside Claude Code, so the results they read become part of your conversation with Claude, like any other command output.

**Sharing** happens only if you do it. `cctune report --share` and `cctune serve --share` leave out names, titles, paths, prompts and code. They keep costs, counts, dates and standard model names; the report also keeps estimated plan limit sizes and how often you hit them. Read the result before you post it.

Installing or updating cctune downloads it from GitHub.
