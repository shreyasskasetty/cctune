"""Work out which files a tool call reads or writes.

Shared by the transcript parser and the live hook, so both use one definition.
Shell commands are tokenized, not pattern-matched: a heredoc that writes a file,
`grep "cat foo.py"` or `cat a > b` must not count as reading a file into context.
When a command can't be understood, it is reported as neither a read nor pure.
Stdlib only; the hook imports this file directly.
"""

import os
import re
import shlex

CHARS_PER_TOKEN = 2.5  # measured on real transcripts (tool results: median 2.5, p10-p90 2.1-2.9)
EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
MEDIA = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".pdf", ".ico", ".bmp"}

_PUNCT = "();<>|&\n"
_HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1")
_DUMP = {"cat", "nl", "bat", "less", "more"}
_SLICE = {"head", "tail"}
_PASS = {"cat", "nl", "tee"}  # filters that let everything through
# commands without side effects: a line made only of these can be judged as "just a read"
_PURE = _DUMP | _SLICE | {
    "sed", "cd", "echo", "printf", "ls", "pwd", "wc", "grep", "egrep", "fgrep", "rg", "sort", "uniq", "cut",
    "tr", "true", "awk", "jq", "file", "stat", "basename", "dirname", "column", "test", "[",
}


def norm(p, cwd):
    p = os.path.expanduser(p)
    if not os.path.isabs(p) and cwd:
        p = os.path.join(cwd, p)
    return os.path.normpath(p)


def _strip_heredocs(cmd):
    out, end = [], []
    for line in cmd.split("\n"):
        if end:
            if line.strip() == end[0]:
                end.pop(0)
            continue
        if line.lstrip().startswith("#"):
            continue
        end = [m.group(2) for m in _HEREDOC.finditer(line.replace("<<<", "   "))]
        out.append(_HEREDOC.sub(" ", line) if end else line)
    return "\n".join(out)


def _pipelines(cmd):
    """[[(argv, [(op, target)]), ...], ...]: one list of commands per pipeline."""
    lex = shlex.shlex(_strip_heredocs(cmd).replace("\\\n", " "), posix=True, punctuation_chars=_PUNCT)
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    toks = list(lex)
    pipes, cur, argv, redir = [], [], [], []

    def end_cmd():
        nonlocal argv, redir
        if argv or redir:
            cur.append((argv, redir))
        argv, redir = [], []

    i = 0
    while i < len(toks):
        t = toks[i]
        if t and all(c in _PUNCT for c in t):
            if ">" in t or "<" in t:
                fd = argv.pop() if argv and argv[-1] in ("1", "2") else ""
                target = toks[i + 1] if i + 1 < len(toks) else ""
                redir.append((fd + t, target))
                i += 2
                continue
            end_cmd()
            if t not in ("|", "|&"):
                if cur:
                    pipes.append(cur)
                cur = []
        else:
            argv.append(t)
        i += 1
    end_cmd()
    if cur:
        pipes.append(cur)
    return pipes


def _files(args, value_opts=""):
    """Positional arguments, skipping options and the values of `value_opts`."""
    out, skip = [], False
    for a in args:
        if skip:
            skip = False
        elif a.startswith("-") and len(a) > 1:
            skip = len(a) == 2 and a[1] in value_opts
        elif not re.fullmatch(r"\+\d+", a):
            out.append(a)
    return out


def _known(p):
    return p and p != "-" and not re.search(r"[$`*?{}]", p) and not p.startswith("/dev/")


def _bash(cmd, cwd):
    reads, writes, pure = [], [], True
    for pipe in _pipelines(cmd):
        for n, (argv, redir) in enumerate(pipe):
            argv = list(argv)
            while argv and re.match(r"[A-Za-z_]\w*=", argv[0]):
                argv.pop(0)
            to_file = False
            for op, target in redir:
                if ">" in op and not op.endswith("&") and _known(target):
                    writes.append(norm(target, cwd))
                    to_file = to_file or not op.startswith("2")
            if not argv:
                continue
            name, args = os.path.basename(argv[0]), argv[1:]
            if name not in _PURE:
                pure = False
            if name == "cd" and args:
                if not _known(args[0]):
                    return [], writes, False
                cwd = norm(args[0], cwd)
                continue
            if name == "tee":
                writes += [norm(p, cwd) for p in _files(args) if _known(p)]
            files, whole = [], False
            if name in _DUMP:
                files, whole = _files(args), True
            elif name in _SLICE:
                files = _files(args, "nc")
            elif name == "sed":
                script_opt = any(a in ("-e", "-f") for a in args)
                pos = _files(args, "ef")
                files = pos if script_opt else pos[1:]
                if any(re.match(r"-[a-zA-Z]*i|--in-place", a) for a in args):
                    writes += [norm(p, cwd) for p in files if _known(p)]
                    pure = False
                    files = []
                whole = not any(re.match(r"-[a-zA-Z]*n", a) for a in args)
            if n or to_file:  # reads its input from a pipe, or its output never reaches the context
                continue
            if whole and any((not a or os.path.basename(a[0]) not in _PASS) for a, _ in pipe[1:]):
                whole = False
            reads += [(norm(p, cwd), whole) for p in files if _known(p)]
    return reads, writes, pure and not writes


def classify(tool, inp, cwd):
    """What a tool call touches, or None for tools that don't touch files.

    paths: files read into context      whole: the subset read without a range or filter
    writes: files changed               sig:   identity of the call, to spot repeats
    pure:  only reads, so running it again gives the same output unless a file changed
    """
    if tool in EDIT_TOOLS:
        p = inp.get("file_path") or inp.get("notebook_path")
        return {"paths": [], "whole": [], "writes": [norm(p, cwd)], "sig": None, "pure": False} if p else None
    if tool == "Read":
        p = inp.get("file_path")
        if not p:
            return None
        p = norm(p, cwd)
        ranged = any(inp.get(k) is not None for k in ("offset", "limit", "pages"))
        whole = not ranged and os.path.splitext(p)[1].lower() not in MEDIA
        return {"paths": [p], "whole": [p] if whole else [], "writes": [], "pure": True,
                "sig": f"Read|{p}|{inp.get('offset')}|{inp.get('limit')}|{inp.get('pages')}"}
    if tool == "Bash":
        cmd = (inp.get("command") or "").strip()
        try:
            reads, writes, pure = _bash(cmd, cwd)
        except ValueError:  # unbalanced quotes
            reads, writes, pure = [], [], False
        return {"paths": list(dict.fromkeys(p for p, _ in reads)),
                "whole": list(dict.fromkeys(p for p, w in reads if w)),
                "writes": writes, "pure": pure, "sig": f"Bash|{cwd}|{cmd}"}
    return None
