"""A turn does not start a second Claude from its own shell.

Every Claude that Neo starts gets the two send guards on its command line
(``spawn_options.guard_settings``). One that a turn starts itself in Bash does
not: it runs without them, and ``--bare`` or ``CLAUDE_CODE_SAFE_MODE`` turns
hooks off altogether. ``neo detach launch`` is the way that adds them, so this
PreToolUse check refuses the direct start and names that way.

This stops the mistake, NOT a turn that is set on it: it reads the text of one
command. A script file, a copy of the program under another name or a name put
together by the shell gets past it. Same shape as ``detach_guard``; an error or a
command it cannot read lets the command run. ``NEO_CLAUDE_START_GUARD=0``
in Neo's settings turns it off.
"""
from __future__ import annotations

import bisect
import os
import re
import shlex
from pathlib import Path
from typing import Any, Optional

ENV_FLAG = "NEO_CLAUDE_START_GUARD"
LOG_NAME = "claude-start-guard.log"
REASON = (
    "A Claude started from here runs without the checks that ask the person before an "
    "email or a shared post goes out. Use instead: neo detach launch <short-name> -- "
    "claude -p '<prompt>' ... (a script that calls plain `claude` is fine there too): the "
    "job gets those checks, its cost is recorded, and this thread wakes when it ends. "
    "For work that finishes inside this turn, a foreground subagent also works."
)

_SEPARATORS = "();<>|&`"
_KEYWORDS = {"coproc", "if", "then", "else", "elif", "while", "until", "do", "{", "!"}
_ASSIGNS = re.compile(r"[A-Za-z_]\w*\+?=")
_SHELLS = {"sh", "bash", "dash", "zsh", "ksh"}
# Programs that run the command given to them, and their options that take a value.
_WRAPPERS = {
    "env": {"-u", "--unset", "-C", "--chdir"}, "nice": {"-n", "--adjustment"},
    "ionice": {"-c", "-n", "--class", "--classdata"},
    "timeout": {"-k", "-s", "--kill-after", "--signal"}, "exec": {"-a"},
    "xargs": {"-I", "-n", "-P", "-L", "-d", "-a", "-s", "-E", "--max-args", "--max-procs"},
    "stdbuf": {"-i", "-o", "-e"}, "sudo": {"-u", "-g", "--user", "--group"}, "npx": {"-p", "--package"},
    "time": {"-f", "-o", "--format", "--output"},
    "flock": {"-w", "-E", "--timeout", "--conflict-exit-code"},
    "parallel": {"-j", "--jobs", "-a", "--arg-file", "-I", "--joblog", "--timeout", "--retries"},
    "watch": {"-n", "--interval"}, "screen": {"-S", "-t", "-c", "-Logfile", "-s", "-e", "-h", "-p", "-T"},
    "unbuffer": set(), "nohup": set(), "setsid": set(), "command": set(), "builtin": set(), "bunx": set(),
}
_HEREDOC = re.compile(r"""(?<!<)<<-?(?!<)[ \t]*(?:'([^'\n]+)'|"([^"\n]+)"|\\?([\w.-]+))""")
# A quoted piece, an escaped letter or a comment, so that a # or $( is read where it counts.
_PIECES = re.compile(r"""\\.|"(?:\\.|[^"\\])*"|'[^']*'|(?:^|(?<=[\s;&|(]))#[^\n]*""", re.S)
_ARRAY = re.compile(r"[A-Za-z_]\w*\+?=")
_QUOTED = "\ue000("                      # a "$(" in single quotes: only text, unless a shell gets it
_TICK, _MARK = "\ue001", "\ue002"        # the same for a "`"; a quoted separator (grep ";")
_EXECS = {"-exec", "-execdir", "-ok", "-okdir"}
_NO_SESSION = {"-v", "--version", "-h", "--help"}
# Subcommands that start no session of their own, besides job_cost's.
_NO_START = {"completion", "project", "daemon", "logs", "attach", "stop", "auto-mode"}
_TAKE_VALUE = {"--settings", "--model", "--permission-mode", "--setting-sources",
               "--mcp-config", "--plugin-dir"}
_OLD_SCREEN = {"-ls", "-list", "-wipe", "-X"}


def enabled(env: Optional[dict] = None) -> bool:
    e = os.environ if env is None else env
    return str(e.get(ENV_FLAG) or "1").strip().lower() not in ("0", "off", "false", "no")


def _is_claude(word: str) -> bool:
    return (os.path.basename(word).split("@")[0] == "claude" or word.startswith("@anthropic-ai/claude-code")
            or re.search(r"/claude/versions/[^/]+$", word) is not None)


def _without_heredocs(text: str) -> str:
    """``text`` less the bodies of its here-documents (one pass: commands can be long)."""
    lines = text.split("\n")
    ends: dict[str, list[int]] = {}
    for n, line in enumerate(lines):
        ends.setdefault(line.strip(), []).append(n)
    out, n = [], 0
    while n < len(lines):
        out.append(_HEREDOC.sub(" ", lines[n]))
        for m in _HEREDOC.finditer(lines[n]):
            at = ends.get((m[1] or m[2] or m[3]).strip(), [])
            k = bisect.bisect_right(at, n)
            if k < len(at):
                n = at[k]
        n += 1
    return "\n".join(out)


def _piece(m: re.Match) -> str:
    text = m[0]
    if text[0] == "#":
        return ""
    inner = text[1:] if text[0] == "\\" else text[1:-1]
    # Not ")" in double quotes: it may close a "$(" whose own quotes were read as the end.
    if inner and not inner.strip(_SEPARATORS if text[0] != '"' else ";|&<>("):
        return _MARK
    if text[0] == "'":
        return text.replace("$(", _QUOTED).replace("`", _TICK)
    return text.replace("\\$(", _QUOTED).replace("\\`", _TICK)


def _tokens(lex: shlex.shlex):
    try:
        yield from lex
    except ValueError:                   # a quote left open, as in "$(claude -p "it's")"
        yield lex.token


def _commands(text: str):
    """What stands between separators in ``text``: (its words, may it be a command)."""
    text = _PIECES.sub(_piece, _without_heredocs(text.replace("\\\n", " "))).replace("\n", " ; ")
    lex = shlex.shlex(text, posix=True, punctuation_chars=_SEPARATORS)
    lex.commenters = ""
    lex.whitespace_split = True
    words: list[str] = []
    skip = False                         # the next word is the file of a redirection
    inside: list[tuple[str, list[str]]] = []   # open brackets, and the words before each
    pattern = test = False               # between "in" or ";;" and ")" of a case; in [[ ]]

    def part():
        top = inside[-1][0] if inside else ""
        return words, not (pattern or top == "names" or test and top != "sub")

    for tok in _tokens(lex):
        if not tok or tok.strip(_SEPARATORS):
            if skip:
                skip = False
                continue
            words.append(tok)
            test = tok == "[[" or test and tok != "]]"
            continue
        skip = False
        for n, c in enumerate(tok):
            if c in "<>":
                if not skip and words and words[-1].isdigit():
                    words.pop()          # the 2 of "2>file"
                skip = True
            elif skip and c in "&|" and tok[n - 1] == ">":
                continue                 # ">&" and ">|"
            elif c == "(" or c == "`" and not (inside and inside[-1][0] == "`"):
                if c == "(" and words[:1] == ["case"] and words[2:] == ["in"]:
                    yield part()         # "case x in (a) ...": the bracket is the pattern's
                    words, pattern = [], True
                last = words[-1] if words else ""
                kind = ("`" if c == "`" else "sub" if last[-1:] == "$" or skip
                        else "names" if _ARRAY.fullmatch(last) or test or last[-1:] in ("@", "?", "*", "+")
                        or last == "!" and not set(words) <= _KEYWORDS else "group")
                inside.append((kind, [] if tok[n:n + 2] == "()" else words))   # "f() {"
                words, skip = [], False
            elif c in ")`" and inside:
                yield part()
                words = inside.pop()[1]  # "$(date) claude": still the words of one command
                pattern = False
            else:
                if words[:1] == ["esac"]:
                    pattern = False
                yield part()
                if c == ")":
                    pattern = False
                elif words[:1] == ["case"] and "in" in words[2:3] or tok[n:n + 2] == ";;":
                    pattern = True
                words, skip = [], False
    yield part()


def _to_bracket(text: str) -> str:
    """``text`` up to the ")" that closes a "$(" just before it."""
    depth = 1
    for m in re.finditer(r'''\\.|"(?:\\.|[^"\\])*"|'[^']*'|[()]''', text, re.S):
        if m[0] in "()":
            depth += 1 if m[0] == "(" else -1
            if not depth:
                return text[:m.start()]
    return text                          # quotes inside it cut the word short: all there is


def _starts_claude(words: list[str], depth: int) -> bool:
    i = 0
    while i < len(words) and (words[i] in _KEYWORDS or _ASSIGNS.match(words[i])):
        i += 1
    if words[i:i + 1] == ["function"]:   # "function f { claude; }"
        return _starts_claude(words[i + 2:], depth)
    if i >= len(words):
        return False
    word, rest = words[i], words[i + 1:]
    name = os.path.basename(word)
    if _is_claude(word):
        from neo.core.job_cost import _SUBCOMMANDS
        while rest and rest[0] in {"--debug", "--verbose", *_TAKE_VALUE}:
            rest = rest[2 if rest[0] in _TAKE_VALUE else 1:]
        return not (_NO_SESSION & set(rest) or rest and rest[0] in _SUBCOMMANDS | _NO_START)
    if name in _SHELLS:
        for n, w in enumerate(rest):
            if re.fullmatch(r"-[a-zA-Z]*c[a-zA-Z]*", w):
                return any(_text_starts_claude(t, depth + 1) for t in rest[n + 1:n + 2])
            if not w.startswith("-") and rest[n - 1:n] not in (["-o"], ["-O"]):
                return False
        return False
    if name == "eval":
        return _text_starts_claude(" ".join(rest), depth + 1)
    if name == "find":
        at = [n for n, w in enumerate(rest) if w in _EXECS] + [len(rest)]
        return any(_starts_claude(rest[a + 1:b], depth) for a, b in zip(at, at[1:]))
    if name in _WRAPPERS:
        n = 0
        letters: set[str] = set()        # screen's options so far
        named = False
        lock = name == "flock"           # its first plain word is the lock file
        while n < len(rest):
            w = rest[n]
            if name == "command" and w in ("-v", "-V"):
                return False             # only asks where a program is
            if name == "screen" and w in _OLD_SCREEN:
                return False
            if name == "screen" and re.fullmatch(r"-[a-zA-Z]+", w) and w not in _WRAPPERS[name]:
                letters |= set(w[1:])
                named = named or w.endswith("S")
                n += 2 if w.endswith("S") else 1
                continue
            if name == "screen" and w == "-S":
                named = True
            if name == "screen" and not w.startswith("-") and "m" not in letters:
                if letters & set("rx") or letters & set("dD") and "R" not in letters:
                    return False         # goes back to a session; the word is its name
                if "R" in letters and not named:
                    n, named = n + 1, True      # the same, but starts one if there is none
                    continue
            if lock is False and name == "flock" and w in ("-c", "--command"):
                return any(_text_starts_claude(t, depth + 1) for t in rest[n + 1:n + 2])
            if w in _WRAPPERS[name]:
                n += 2
            elif w.startswith("-") or _ASSIGNS.match(w) or re.fullmatch(r"\d+(\.\d+)?[smhd]?", w):
                n += 1
            elif lock:
                n, lock = n + 1, False
            elif name in ("watch", "parallel"):      # these give their words to a shell
                return _text_starts_claude(" ".join(rest[n:]), depth + 1)
            else:
                return _starts_claude(rest[n:], depth)
    return False


def _text_starts_claude(text: str, depth: int = 0) -> bool:
    if depth > 4 or "claude" not in text:
        return False
    text = text.replace(_QUOTED, "$(").replace(_TICK, "`")
    for words, command in _commands(text):
        if command and _starts_claude(words, depth):
            return True
        for w in words:                  # "$(claude -p ...)" and `claude` inside double quotes
            outside, done = "", 0
            while (at := w.find("$(", done)) >= 0:
                inner = _to_bracket(w[at + 2:])
                if _text_starts_claude(inner, depth + 1):
                    return True
                outside, done = outside + w[done:at], at + 2 + len(inner)
            if any(_text_starts_claude(t, depth + 1) for t in (outside + w[done:]).split("`")[1:-1:2]):
                return True
    return False


def evaluate(tool_name: str, tool_input: dict | None, *,
             env: Optional[dict] = None) -> Optional[str]:
    """A denial reason, or None to allow. Never raises."""
    try:
        if tool_name != "Bash" or not isinstance(tool_input, dict) or not enabled(env):
            return None
        return REASON if _text_starts_claude(str(tool_input.get("command") or "")) else None
    except Exception:  # noqa: BLE001 -- a command this cannot read runs
        return None


def hook_callback(workspace: str | Path | None):
    """SDK PreToolUse hook: deny with a reason, or {} to leave it alone."""
    async def _on_pre_tool_use(input_data: Any, tool_use_id: Any, context: Any) -> dict:
        data = input_data if isinstance(input_data, dict) else {}
        why = evaluate(str(data.get("tool_name") or ""), data.get("tool_input"))
        if not why:
            return {}
        try:
            import time
            d = Path(workspace or "") / ".claude"
            if workspace and d.is_dir():
                with open(d / LOG_NAME, "a", encoding="utf-8") as f:
                    f.write(f"{int(time.time())}\tBash\n")
        except OSError:
            pass
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                       "permissionDecision": "deny",
                                       "permissionDecisionReason": why}}

    return _on_pre_tool_use
