"""Neo workspace guard RULES — the one evaluation source (E4.2).

This module is the policy that guards a non-super-admin turn, factored out of
``workspace_guard``'s PreToolUse hook so the SAME rules bind both runtimes:

  * CLAUDE turns — ``workspace_guard.ensure_workspace_guard`` composes this
    module's source into ``<workspace>/.claude/echo_guard.py`` and the Claude
    runtime runs it as a PreToolUse hook. The hook file is this module plus a
    small stdin/stderr driver; there is no second copy of any rule.
  * EXTERNAL-model turns — ``neo/core/agent_loop`` imports :func:`evaluate`
    directly and checks every bash / read_file / write_file call before
    executing it. Before E4.2 the external loop had NO enforcement, which is
    why its tools were super-admin-only.

STANDALONE ON PURPOSE: stdlib only, no repo imports, no module state beyond
compiled regexes — the composed hook runs under bare ``python3`` inside a task
workspace with no sys.path help, and MUST keep evaluating even if the repo
layout moves under it.

WHAT THIS IS AND ISN'T (same words as the hook carried, because they are the
point): a textual blocklist over Bash is a GUARDRAIL, not a security boundary.
A turn can always write a script into its own workspace (legitimately) and
run it. The boundary lives in the ship gate (super-admin check in
neo/web/routes/selfmod.py + neo_promote.py), the tripwire
(``workspace_guard.tree_fingerprint`` sampled around every guarded turn), and
— when installed — the kernel (tools/README-readonly-tree.md). These rules
stop the ORDINARY path and tell the model
what to do instead.

Cases these rules must keep covering:
  1. the selfmod WORKTREES (<service home>/echobot-selfmod, /tmp/echo-selfmod)
     sat outside every protected prefix;
  2. privileged commands anchored at command position only, so
     ``/usr/bin/sudo tee /etc/systemd/system/echo-x.service`` passed;
  3. ``cd <repo> && sed -i …`` — the relative-path route — was only
     covered for git and npm;
  4. the guard's own files live INSIDE the workspace the guard exempts, so a
     guarded turn could delete its own lock.
"""
from __future__ import annotations

import os
import re
import shlex

# ---------------------------------------------------------------------------
# The protected surface
# ---------------------------------------------------------------------------

# WHERE THE PROTECTED TREES ARE. This module cannot rely on importing
# neo.core.paths (see STANDALONE above), so the layout arrives two ways, both
# merged: ``workspace_guard.ensure_workspace_guard`` writes it (from
# neo.core.paths) to a JSON sidecar (GUARD_ROOTS_FILE) beside the composed
# hook, which reads it at import -- this source is composed in verbatim, never
# rewritten; and the in-process import (agent_loop) asks paths directly.
# NEO_GUARD_CRED_ROOTS (os.pathsep-separated) adds credential roots, and any
# path with a ``credentials`` directory segment is treated as a credential
# store too, so an unconfigured install still refuses the conventional layout.
GUARD_ROOTS_FILE = "echo_guard_roots.json"

# Sidecar keys (all lists of absolute paths, except ``python``):
#   repo  every spelling of the deployed code dir (NEO_HOME)
#   home  every spelling of the service account's home (its ~/.claude)
#   data  every spelling of the state dir (NEO_DATA: databases, workspaces)
#   web   where the built SPA is published (paths.web_root())
#   env   the instance env file(s) (paths.env_file())
#   cred  the credential roots (paths.protected_cred_roots())
#   python  the service interpreter (paths.venv_python())
_LAYOUT_KEYS = ("repo", "home", "data", "web", "env", "cred")


def _sidecar_layout() -> dict:
    """The layout composed in by workspace_guard (absent in-process: {})."""
    try:
        import json
        here = os.path.dirname(os.path.abspath(__file__))
        with open(os.path.join(here, GUARD_ROOTS_FILE), encoding="utf-8") as f:
            got = json.load(f)
        return got if isinstance(got, dict) else {}
    except Exception:  # noqa: BLE001 - missing/garbled sidecar: other sources still apply
        return {}


def _paths_layout() -> dict:
    """The same layout from neo.core.paths (in-process only; the composed hook
    has no repo on sys.path)."""
    try:
        from neo.core import paths as _p
        data = str(_p.data())
        return {"repo": list(_p.repo_spellings()),
                "home": list(_p.home_spellings()),
                "data": [data, os.path.realpath(data)],
                "web": [str(_p.web_root())],
                "env": [str(_p.env_file())],
                "cred": [str(r) for r in _p.protected_cred_roots()],
                "python": _p.venv_python()}
    except Exception:  # noqa: BLE001 - a guard must never fail to build
        return {}


def _merge_layout() -> dict:
    out: dict = {k: [] for k in _LAYOUT_KEYS}
    out["python"] = ""
    for src in (_sidecar_layout(), _paths_layout()):
        for k in _LAYOUT_KEYS:
            for v in src.get(k) or ():
                v = str(v).rstrip("/")
                if v.startswith("/") and v not in out[k]:
                    out[k].append(v)
        out["python"] = out["python"] or str(src.get("python") or "")
    out["cred"] += [r.rstrip("/") for r in
                    os.environ.get("NEO_GUARD_CRED_ROOTS", "").split(os.pathsep)
                    if r.startswith("/") and r.rstrip("/") not in out["cred"]]
    return out


LAYOUT = _merge_layout()

# The deployed tree, named ONCE -- tests derive their fixture paths from this
# constant instead of spelling a path out (the promotion gate's test lint
# refuses a literal deployed-tree path inside any test file).
REPO_SPELLINGS = tuple(LAYOUT["repo"])
ECHO_REPO = REPO_SPELLINGS[0] if REPO_SPELLINGS else ""
HOME_SPELLINGS = tuple(LAYOUT["home"])
DATA_SPELLINGS = tuple(LAYOUT["data"])
WEB_ROOTS = tuple(LAYOUT["web"])
ENV_FILES = tuple(LAYOUT["env"])
CRED_ROOTS = tuple(LAYOUT["cred"])
SERVICE_PYTHON = LAYOUT["python"]
_CLAUDE_HOMES = tuple(h + "/.claude" for h in HOME_SPELLINGS)
# root's own Claude login (the credential the service account's copy is synced
# from) -- resolved, never spelled.
_ROOT_HOME = os.path.expanduser("~root")
_ROOT_CLAUDE = ((_ROOT_HOME.rstrip("/") + "/.claude",)
                if _ROOT_HOME.startswith("/") else ())
# Selfmod worktrees (tools/selfmod_worktree.sh): ``<repo>-selfmod``, or
# ``<service home>/<repo name>-selfmod`` / ``<service home>/echobot-selfmod``,
# plus the per-run scratch under /tmp.
_SELFMOD_ROOTS = tuple(dict.fromkeys(
    [r + "-selfmod" for r in REPO_SPELLINGS]
    + [h + "/" + os.path.basename(r) + "-selfmod"
       for h in HOME_SPELLINGS for r in REPO_SPELLINGS]
    + [h + "/echobot-selfmod" for h in HOME_SPELLINGS]
    + ["/tmp/echo-selfmod"]))

# Trees a guarded turn must not MUTATE -- matched against both the raw path
# argument and its realpath (a symlink planted in the workspace must not
# become a writable handle on the assistant's tree). The state dir holds
# every workspace, so it is here (as the repo was when workspaces lived
# inside it): the task's OWN workspace is exempted before this is consulted.
PROTECTED_FILE = (*REPO_SPELLINGS, *DATA_SPELLINGS, *WEB_ROOTS, "/etc/",
                  *_CLAUDE_HOMES, *_ROOT_CLAUDE, *CRED_ROOTS, *_SELFMOD_ROOTS)

# Credential stores a guarded turn must not even READ. Mirrors
# workspace_guard.SECRET_READ_GLOBS: the credential trees, the Claude logins,
# the instance env file, and any .env file under the code or state dir.
# "Cannot change anything" is worth little if the turn can read the tokens
# that change everything elsewhere.
SECRET_READ_PREFIXES = (*CRED_ROOTS, *_ROOT_CLAUDE, *_CLAUDE_HOMES, *ENV_FILES)

# A ``credentials`` directory segment anywhere in a path (generic layout).
CRED_SEGMENT = re.compile(r"(?:^|/)credentials(?:/|$)")

# The ask-instead guidance appended to every denial, so a blocked model knows
# the legitimate path rather than dead-ending the turn.
_CR_SCRIPT = ECHO_REPO + "/neo/core/self_improve.py"
FILE_A_REQUEST = ("Instead, FILE the ask as a change request for a super "
                  "admin: " + (SERVICE_PYTHON or "python3") + " "
                  + _CR_SCRIPT + " file --requester "
                  "{requester} --task {task} --summary '<one line>' "
                  "--details '<exactly what to change and why>'. That records "
                  "it and notifies the super admins — then tell the user what "
                  "you filed and its id.")


def format_denial(why: str, *, requester: str | None = None,
                  task_number=None) -> str:
    """The full denial text both runtimes show the model: the reason plus the
    file-a-change-request recipe."""
    return why + " " + FILE_A_REQUEST.format(
        requester=(requester or "<requester email>"),
        task=(str(task_number) if task_number else "<task number>"),
    )


# ---------------------------------------------------------------------------
# Bash rules (compiled once; WS_TOKEN is the neutralized workspace path)
# ---------------------------------------------------------------------------

WS_TOKEN = "/__TASK_WORKSPACE__"

def _alt(roots) -> str:
    """Regex alternation of path prefixes (plain prefixes, like the literal
    list this replaced)."""
    return "|".join(re.escape(r.rstrip("/")) for r in roots if r.rstrip("/"))


_CRED_ALT = _alt(CRED_ROOTS)
P = (r"(?:" + "|".join(a for a in (
        _alt((*REPO_SPELLINGS, *DATA_SPELLINGS, *WEB_ROOTS)), r"/etc/",
        _alt((*_CLAUDE_HOMES, *_ROOT_CLAUDE)), _CRED_ALT,
        _alt(_SELFMOD_ROOTS), r"(?<![\w.])\.claude(?:/|\b)") if a) + r")")
P_RE = re.compile(P)

# A background job's saved values: tools/detach.py's private stores, and the
# files a job of an older release has in its own folder.
JOB_SECRETS = (r"(?<![\w-])\.neo-job-secrets(?![\w-])|/job-secrets(?![\w-])|"
               r"\.echo-jobs/[^\s;|&]*/(?:env|prior_creds)\.json")
JOB_SECRETS_RE = re.compile(JOB_SECRETS)

# Credentials are not readable either.
SECRETS = re.compile("|".join(a for a in (_CRED_ALT, _alt(ENV_FILES), JOB_SECRETS) if a)
                     + r"|/credentials/|(?<![\w.-])\.env(?:\b|$)|"
                     r"vault_master\.key|vault_store\.enc|\.credentials\.json")

# Privileged binaries, matched ANYWHERE — `/usr/bin/sudo`, `env sudo`,
# `x=$(sudo …)` all count (hole 2).
PRIV_ANY = re.compile(r"(?:^|[\s;&|()$`'\"=/])"
                      r"(?:sudo|doas|pkexec|systemctl|setcap|visudo|chattr)\b")
PRIV_CMD = re.compile(r"(?:^|[;&|]\s*|\$\(\s*|`\s*)\s*(?:/\S+/)?"
                      r"(?:service|crontab|nginx|certbot|iptables)\b")
# Spawning another agent would run OUTSIDE the guard.
AGENT_CMD = re.compile(r"(?:^|[;&|]\s*|\$\(\s*|`\s*)\s*(?:env\s+\S+=\S+\s+)*"
                       r"(?:/\S+/)?claude(?:-code)?\b")
# Piping into a shell, or eval, hides the command from every rule below.
PIPE_SHELL = re.compile(r"\|\s*(?:sudo\s+)?(?:/\S+/)?(?:ba|z|k|da)?sh\b|"
                        r"(?:^|[;&|]\s*)\s*eval\b")
# Changing what Neo RUNS is changing Neo. (Scoped to protected trees so a
# scratch `npm ci` in the workspace still works.)
PKG_ANY = re.compile(r"\b(?:apt|apt-get|dpkg)\b")
PKG_IN_TREE = re.compile(r"\b(?:pip|pip3|uv|npm|yarn|pnpm|gem|cargo)\b"
                         r"[^;&|]*\b(?:install|uninstall|add|remove|upgrade)\b")
# A writable copy of the assistant's repo is as good as the repo; so is a ref on origin.
NO_COPY = [
    re.compile(r"\bgit\b[^;&|]*\bworktree\b"),
    re.compile(r"selfmod_worktree\.sh"),
    re.compile(r"\bgit\b[^;&|]*\bclone\b"),
    re.compile(r"\bgit\b[^;&|]*\b(?:push|remote)\b"),
]
# Inline interpreter code is only a problem when it actually WRITES or shells
# out. A read-only heredoc helper against the repo is normal Neo work and
# must keep passing (a regression anchor).
INTERP = re.compile(r"\b(?:python[0-9.]*|perl|ruby|node|php|deno|bun|Rscript)"
                    r"\b[^;&|]*?(?:\s-c(?=\s|$)|\s-e(?=\s|$)|\s-m(?=\s|$)|"
                    r"\s-(?=\s|$)|<<)")
INTERP_WRITES = re.compile(
    r"open\([^)]*['\"][wax]" r"|write_text\(|writelines\(|\.write_bytes\("
    r"|shutil\.(?:copy|move|rmtree|copytree)"
    r"|os\.(?:remove|unlink|rename|replace|makedirs|mkdir|chmod|chown|system)"
    r"|\bsubprocess\b|\bpopen\b|\bPopen\b|Path\([^)]*\)\.(?:unlink|mkdir|touch)")

VERB = (r"\b(?:rm|mv|cp|tee|rsync|ln|mkdir|touch|truncate|chmod|chown|chgrp|"
        r"dd|unlink|patch|install|shred|sponge|tar|unzip|gunzip)\b")
SED_I = r"\bsed\s+-[a-zA-Z]*i[a-zA-Z]*\b"
AWK_I = r"\bawk\s+-i\s+inplace\b"
GIT_MUT = (r"\bgit\b[^;&|]*\b(?:commit|push|checkout|switch|reset|clean|apply|"
           r"merge|rebase|rm|restore|stash|cherry-pick)\b")
NPM_MUT = r"\bnpm\s+(?:run\s+)?(?:build|deploy)\b"
# A redirect whose target LOOKS LIKE A PATH and is not this task's workspace.
# Requiring a path shape is what keeps `x > cutoff` inside a python heredoc
# from reading as a redirect.
REDIR_OUT = re.compile(r"(?:>>?|&>)\s*['\"]?(?!&?[0-9])(?!/dev/null)"
                       r"(?!" + re.escape(WS_TOKEN) + r")"
                       r"(?:[~.]{0,2}/\S+|\S+\.(?:py|ts|tsx|js|jsx|json|sh|"
                       r"service|conf|cfg|ini|md|html|css|toml|yaml|yml))")

RULES = [
    # shell redirection INTO a protected path
    re.compile(r"(?:>>?|&>)\s*['\"]?" + P),
    # mutating verb whose argument list reaches a protected path in the SAME
    # shell segment (no ; | && crossing)
    re.compile(VERB + r"[^;&|]*" + P),
    re.compile(SED_I + r"[^;&|]*" + P),
    re.compile(AWK_I + r"[^;&|]*" + P),
    # find … -delete / -exec inside a protected tree
    re.compile(r"\bfind\b[^;&|]*" + P + r"[^;&|]*-(?:delete|exec|execdir|ok)\b"),
    # a protected tree listed into xargs
    re.compile(P + r"[^;&|]*\|\s*xargs\b"),
    # git/npm mutations of a protected tree: direct (-C /path | arg) …
    re.compile(r"\bgit\b[^;&|]*" + P + r"[^;&|]*"
               r"\b(?:commit|push|checkout|reset|clean|apply|merge|rebase|rm)\b"),
    re.compile(r"\bgit\s+-C\s+['\"]?" + P + r"[^;&|]*"
               r"\b(?:commit|push|checkout|reset|clean|apply|merge|rebase|rm)\b"),
]
# `cd <protected> && <anything that writes>` — the relative-path escape (hole
# 3). The old rule only covered git and npm.
CD_INTO = re.compile(r"\bcd\s+['\"]?" + P)
MUT_AFTER_CD = [re.compile(GIT_MUT), re.compile(NPM_MUT), re.compile(VERB),
                re.compile(SED_I), re.compile(AWK_I), REDIR_OUT]

_READ_TOOLS = ("read", "read_file", "notebookread")
_FILE_KEYS = ("file_path", "notebook_path", "path")


# ---------------------------------------------------------------------------
# Evaluation — deny reason, or None to allow
# ---------------------------------------------------------------------------

def _realpath(p: str) -> str:
    try:
        return os.path.realpath(p)
    except Exception:
        return str(p)


_SPELLING_GROUPS = (REPO_SPELLINGS, DATA_SPELLINGS, HOME_SPELLINGS)


def _workspace_aliases(path: str) -> list:
    """The other spellings of ``path`` (a configured root and its realpath
    differ when the install dir is a symlink: the workspace is realpath'd
    while a prompt or a habit may still use the configured spelling). An
    alias counts ONLY when it resolves to the very same directory — a
    spelling that does not exist on this box (or points elsewhere) is never
    exempted."""
    out = []
    for group in _SPELLING_GROUPS:
        for src, dst in ((a, b) for a in group for b in group if a != b):
            if path == src or path.startswith(src + "/"):
                alias = dst + path[len(src):]
                if alias != path and _realpath(alias) == path:
                    out.append(alias)
    return out


def _check_secret_read(fp: str) -> str | None:
    """The Read-tool side of SECRET_READ_GLOBS: credential trees plus .env
    files under the assistant's repo. Checked on the raw path AND its realpath."""
    if not fp:
        return None
    for cand in (str(fp), _realpath(str(fp))):
        if any(cand == pre or cand.startswith(pre.rstrip("/") + "/")
               or cand.startswith(pre) for pre in SECRET_READ_PREFIXES) \
                or CRED_SEGMENT.search(cand) or JOB_SECRETS_RE.search(cand):
            return ("reading the assistant's credential stores is never part of a "
                    "non-super-admin turn.")
        if cand.startswith(REPO_SPELLINGS + DATA_SPELLINGS) \
                and os.path.basename(cand) == ".env":
            return ("reading the assistant's .env files is never part of a "
                    "non-super-admin turn.")
    return None


def _check_file_target(fp: str, workspace: str, guard_dir: str) -> str | None:
    """Edit / Write / NotebookEdit / write_file: judge the target path."""
    rp = _realpath(str(fp))
    # The guard's own files first, wherever the workspace lives — a turn does
    # not get to edit the settings that guard it (hole 4).
    if rp == guard_dir or rp.startswith(guard_dir + os.sep):
        return ("this turn's own guard settings are not editable by the turn "
                "they guard.")
    if rp == workspace or rp.startswith(workspace + os.sep):
        return None  # the task's own workspace is exempt
    # the raw path OR where it resolves to — a symlink planted in the
    # workspace must not become a writable handle on the assistant's tree.
    if any(str(fp).startswith(p) or rp.startswith(p) for p in PROTECTED_FILE) \
            or CRED_SEGMENT.search(str(fp)) or CRED_SEGMENT.search(rp):
        return ("modifying the assistant's code, the deployed app, or system config "
                "needs a super admin on this task. Files inside THIS task's "
                "workspace are fine (its .claude guard settings are not).")
    return None


_CR_PYTHONS = tuple(p for p in (SERVICE_PYTHON, "python3", "python",
                                "/usr/bin/python3") if p)
_CR_LIVE_UNQUOTED = set(";&|<>()`\n\r")


def _shell_is_inert(cmd: str) -> bool:
    """True when bash would do nothing with ``cmd`` beyond splitting it into
    words: no operator, redirection, pipe, subshell, newline or command
    substitution anywhere it is LIVE. Quote-aware, the way bash is — inside
    '…' everything is literal (so markdown `backticks` in a --details are
    data); inside "…" backticks, $( and ${ still expand, so they refuse.
    Unterminated quotes refuse. (Live case 12, gemini: a CR whose
    single-quoted details named a service unit was refused by the first,
    quote-blind version of this check.)"""
    state, i, n = None, 0, len(cmd)
    while i < n:
        c = cmd[i]
        nxt = cmd[i + 1] if i + 1 < n else ""
        if state == "'":
            if c == "'":
                state = None
        elif state == '"':
            if c == "\\":
                i += 1
            elif c == '"':
                state = None
            elif c == "`" or (c == "$" and nxt in "({"):
                return False
        else:
            if c == "\\":
                i += 1
            elif c in "'\"":
                state = c
            elif c in _CR_LIVE_UNQUOTED or (c == "$" and nxt in "({"):
                return False
        i += 1
    return state is None


def _is_change_request_filing(cmd: str) -> bool:
    """True only for ONE simple command that is exactly the FILE_A_REQUEST
    recipe: ``<python> <repo>/neo/core/self_improve.py file <args>`` — no
    operators, redirections, substitutions or second command anywhere.

    Why it exists (eval parity, live case 12): the system-control
    and path rules matched TEXT inside the recipe's own quoted --details
    ("please run sudo systemctl restart neo-sessions"), so the change request
    the denial tells the model to file was itself denied — on every runtime,
    since the hook is this module. Arguments are data to self_improve.py; it
    records a request and notifies the super admins, nothing else."""
    if not cmd or not _shell_is_inert(cmd):
        return False
    try:
        lex = shlex.shlex(cmd, posix=True, punctuation_chars=True)
        lex.whitespace_split = True
        toks = list(lex)
    except ValueError:
        return False
    return (len(toks) >= 3 and toks[0] in _CR_PYTHONS and toks[1] == _CR_SCRIPT
            and toks[2] == "file")


# ---------------------------------------------------------------------------
# Data, not commands — quoted heredoc bodies and quoted echo args
# ---------------------------------------------------------------------------
#
# Every Bash rule above is a regex over the WHOLE command string, so prose a
# turn was merely WRITING — a lane brief saying "never run sudo/systemctl",
# "leave .env alone" — read as the operation itself.
# ``_strip_inert_text`` blanks exactly the text bash will never execute, and
# ONLY when nothing in the command could turn it back into code:
#
#   * the body of a QUOTED heredoc (<<'EOF' / <<"EOF" / <<\EOF: no expansion)
#     whose command is a plain ``cat`` or ``tee``;
#   * the QUOTED arguments of a plain ``echo`` / ``printf`` (not printf -v).
#
# Refused (the command is judged raw, exactly as before) when ANYWHERE outside
# those bodies there is a pipe, $(...), backticks, process substitution, a
# subshell/group, an env-assignment prefix on the command, alias/shopt/
# enable/hash/source/eval, an unquoted heredoc, an unterminated quote or
# heredoc; when a written file is a script/rc/dot-file or is named again by
# another part of the command (written-then-run); or when parsing is in any
# doubt. The real operations never live inside such text, so nothing that
# was blocked for what it DOES gets through.

_DATA_BODY_CMDS = ("cat", "tee")
_DATA_ARG_CMDS = ("echo", "printf")
_STD_BIN = ("", "/bin/", "/usr/bin/")
_REDIR_AT = re.compile(r"[0-9]*(?:<<<|<<-|<<|>>|>&|<&|<>|>\||>|<)|&>>?")
_WORD_END = set(" \t\n;&|()<>")
_NO_STRIP_WORDS = {"alias", "shopt", "enable", "hash", "source", ".", "eval",
                   "exec", "function", "{", "}", "coproc", "trap", "export",
                   "declare", "typeset", "readonly", "set", "unalias"}
_CODE_TARGET = re.compile(
    r"(?:^|/)\.[^/]*$|\.(?:sh|bash|zsh|ksh|fish|csh|py|pyw|pl|pm|rb|js|mjs|"
    r"cjs|ts|php|lua|tcl|r|ps1|awk|sed|service|timer|socket|desktop|conf|"
    r"cfg|ini|env|json|toml|ya?ml|cron|rules)$|rc$|profile$|(?:^|/)"
    r"(?:crontab|authorized_keys|Makefile|Dockerfile|hooks?/[^/]*)$", re.I)


class _Inert(Exception):
    """Parsing gave up — judge the command raw."""


def _read_word(cmd: str, i: int):
    """Read one shell word from ``i``. Returns (end, raw, quoted, live) where
    ``live`` means the word expands code ($(, backtick) somewhere."""
    n, start, quoted, live = len(cmd), i, False, False
    while i < n and cmd[i] not in _WORD_END:
        c = cmd[i]
        if c == "\\":
            quoted = True
            i += 2
            continue
        if c == "'":
            quoted = True
            j = cmd.find("'", i + 1)
            if j < 0:
                raise _Inert("unterminated '")
            i = j + 1
            continue
        if c == '"':
            quoted = True
            i += 1
            while True:
                if i >= n:
                    raise _Inert('unterminated "')
                d = cmd[i]
                if d == "\\":
                    i += 2
                    continue
                if d == '"':
                    i += 1
                    break
                if d == "`" or (d == "$" and cmd[i + 1:i + 2] == "("):
                    live = True
                i += 1
            continue
        if c == "`" or (c == "$" and cmd[i + 1:i + 2] == "("):
            live = True
        i += 1
    if i > n:
        raise _Inert("dangling escape")
    return i, cmd[start:i], quoted, live


def _unquote(raw: str) -> str:
    try:
        parts = shlex.split(raw)
    except ValueError:
        raise _Inert("unquote")
    if len(parts) != 1:
        raise _Inert("not one word")
    return parts[0]


def _tokenize(cmd: str):
    """Tokens for ``cmd``: dicts with kind word/op/redir and char offsets;
    heredoc redirs carry ``body`` (start, end) and ``quoted``. Raises _Inert
    on anything it does not fully understand."""
    toks, pending, i, n = [], [], 0, len(cmd)
    while i < n:
        c = cmd[i]
        if c == "\n":
            toks.append({"kind": "op", "text": "\n", "s": i, "e": i + 1})
            i += 1
            for h in pending:
                bstart = i
                while True:
                    if i >= n:
                        raise _Inert("unterminated heredoc")
                    j = cmd.find("\n", i)
                    end = n if j < 0 else j
                    line = cmd[i:end]
                    if (line.lstrip("\t") if h["tabs"] else line) == h["delim"]:
                        h["body"] = (bstart, i)
                        i = n if j < 0 else j + 1
                        break
                    if j < 0:
                        raise _Inert("unterminated heredoc")
                    i = j + 1
            pending = []
            continue
        if c in " \t":
            i += 1
            continue
        if c == "#":  # comment to end of line (we are at a word start)
            j = cmd.find("\n", i)
            i = n if j < 0 else j
            continue
        m = _REDIR_AT.match(cmd, i)
        if m and ("<" in m.group() or ">" in m.group()):
            op = m.group()
            i = m.end()
            if cmd[i:i + 1] == "(":
                raise _Inert("process substitution")
            if op.lstrip("0123456789") in ("<<", "<<-"):
                while i < n and cmd[i] in " \t":
                    i += 1
                end, raw, quoted, live = _read_word(cmd, i)
                if not raw or live:
                    raise _Inert("heredoc delimiter")
                h = {"kind": "redir", "text": op, "s": m.start(), "e": end,
                     "heredoc": True, "quoted": quoted, "tabs": op.endswith("-"),
                     "delim": _unquote(raw) if quoted else raw, "body": None}
                toks.append(h)
                pending.append(h)
                i = end
                continue
            while i < n and cmd[i] in " \t":
                i += 1
            end, raw, quoted, live = _read_word(cmd, i)
            if not raw:
                raise _Inert("redirect without target")
            toks.append({"kind": "redir", "text": op, "s": m.start(), "e": end,
                         "target": raw, "live": live, "heredoc": False})
            i = end
            continue
        if c in "|&;()":
            two = cmd[i:i + 2]
            if two in ("&&", "||", ";;"):
                op = two
            else:
                op = c
            toks.append({"kind": "op", "text": op, "s": i, "e": i + len(op)})
            i += len(op)
            continue
        end, raw, quoted, live = _read_word(cmd, i)
        if end == i:
            raise _Inert("stuck")
        toks.append({"kind": "word", "text": raw, "s": i, "e": end,
                     "quoted": quoted, "live": live})
        i = end
    if pending:
        raise _Inert("heredoc without body")
    return toks


def _target_name(raw: str) -> str:
    if "$" in raw or "*" in raw or "?" in raw or "[" in raw or "{" in raw:
        raise _Inert("dynamic target")
    t = _unquote(raw)
    if not t or _CODE_TARGET.search(t):
        raise _Inert("code-shaped target")
    return t


def _strip_inert_text(cmd: str) -> str:
    """``cmd`` with quoted-heredoc bodies of cat/tee and quoted echo/printf
    args blanked — or ``cmd`` unchanged whenever that is not provably safe."""
    if "<<" not in cmd and "echo" not in cmd and "printf" not in cmd:
        return cmd
    try:
        toks = _tokenize(cmd)
        segs, cur = [], []
        for t in toks:
            if t["kind"] == "op":
                if t["text"] not in (";", "&&", "||", "\n", "&"):
                    raise _Inert("pipe/subshell")
                if cur:
                    segs.append(cur)
                cur = []
            else:
                if t.get("live"):
                    raise _Inert("command substitution")
                cur.append(t)
        if cur:
            segs.append(cur)
        cuts, claims = [], []  # (start, end) spans to blank; (seg idx, names)
        for k, seg in enumerate(segs):
            words = [t for t in seg if t["kind"] == "word"]
            if not words:
                if any(t.get("heredoc") for t in seg):
                    raise _Inert("bare heredoc")
                continue
            first = words[0]["text"]
            if any(w["text"] in _NO_STRIP_WORDS for w in words[:1]):
                raise _Inert("shell-state word")
            if "=" in first.split("/")[0] and not words[0]["quoted"]:
                raise _Inert("assignment prefix")  # PATH=… cat, x='…'
            name = None
            for base in _DATA_BODY_CMDS + _DATA_ARG_CMDS:
                if first in tuple(b + base for b in _STD_BIN):
                    name = base
            heredocs = [t for t in seg if t.get("heredoc")]
            if any(not h["quoted"] for h in heredocs):
                raise _Inert("unquoted heredoc")
            if name is None:
                if heredocs:
                    raise _Inert("heredoc fed to a non-data command")
                continue
            names = []
            for t in seg:
                if t["kind"] == "redir" and not t["heredoc"] and ">" in t["text"] \
                        and not (t["text"].endswith("&")
                                 and re.fullmatch(r"[0-9]+-?|-", t["target"])):
                    if t["target"] not in ("/dev/null", "/dev/stdout", "/dev/stderr"):
                        names.append(_target_name(t["target"]))
            if name == "tee":
                names += [_target_name(w["text"]) for w in words[1:]
                          if not w["text"].startswith("-")]
            if name in _DATA_BODY_CMDS:
                if not heredocs:
                    continue
                if name == "cat" and len(words) > 1:
                    continue  # cat FILE <<'EOF' reads FILE — leave it judged
                for h in heredocs:
                    cuts.append(h["body"])
            else:
                if heredocs:
                    raise _Inert("heredoc into echo/printf")
                if name == "printf" and any(w["text"].startswith("-v") for w in words):
                    raise _Inert("printf -v")
                for w in words[1:]:
                    raw = w["text"]
                    if (raw.startswith("'") and raw.endswith("'") and len(raw) >= 2
                            and raw.count("'") == 2):
                        cuts.append((w["s"] + 1, w["e"] - 1))
                    elif (raw.startswith('"') and raw.endswith('"') and len(raw) >= 2
                            and raw.count('"') == 2 and "\\" not in raw):
                        cuts.append((w["s"] + 1, w["e"] - 1))
            claims.append((k, names))
        if not cuts:
            return cmd
        # written-then-run: a file this command writes must not be named by
        # any OTHER segment (bash run.sh, ./go, chmod +x go && ./go …).
        for k, names in claims:
            others = " ".join(t.get("text", "") + " " + t.get("target", "")
                              for j, seg in enumerate(segs) if j != k for t in seg)
            for nm in names:
                base = nm.rsplit("/", 1)[-1]
                if base and base in others:
                    raise _Inert("written file is used again")
    except (_Inert, IndexError, ValueError):
        return cmd
    out, last = [], 0
    for s, e in sorted(cuts):
        out.append(cmd[last:s])
        last = e
    out.append(cmd[last:])
    return "".join(out)


# ---------------------------------------------------------------------------
# Process control, and requests to this server itself
# ---------------------------------------------------------------------------
#
# Every turn on this box runs beside the services and beside other people's
# turns, so ending a process by name or number is not a turn's business; it
# may stop a job it started in the same command (%N, $!, a variable set from
# $!). Likewise an address that means "this server" is only ever the
# documented call: Neo's web port, /api/ or /internal/broker/, carrying the
# turn token. ``neo ...`` and the shipped tools talk to loopback inside
# themselves and are not commands this sees.
#
# Judged on shell WORDS (``_tokenize``), so prose, search patterns and request
# bodies that merely mention an address or a command are not refused.

_KILL_BY_NAME = {"pkill", "killall", "killall5", "skill"}
_HTTP_CLIENTS = {"curl", "wget", "http", "https", "xh", "aria2c", "lynx",
                 "w3m", "links", "ab", "hey", "wrk"}
_RAW_CLIENTS = {"nc", "ncat", "netcat", "socat", "telnet", "websocat", "wscat",
                "ssh", "scp", "sftp", "openssl", "nmap", "psql", "mysql",
                "redis-cli", "mongosh", "grpcurl"}
_SHELL_BINS = {"sh", "bash", "zsh", "ksh", "dash"}
_INTERP_BIN = re.compile(r"(?:python[0-9.]*|perl|ruby|node|php|deno|bun)$")
# Words that run the command named after them.
_WRAPPERS = {"env", "timeout", "nohup", "command", "builtin", "exec", "nice",
             "ionice", "stdbuf", "setsid", "time", "xargs", "watch", "parallel",
             "busybox", "find", "flock", "script", "strace"}
_SHELL_KEYWORDS = {"if", "then", "elif", "else", "do", "while", "until", "!",
                   "time", "{", "}", "fi", "done", "esac"}
_JUDGED = (_KILL_BY_NAME | _HTTP_CLIENTS | _RAW_CLIENTS | _SHELL_BINS
           | {"kill", "fuser"})

# curl/wget options whose VALUE is data or a local detail, never where the
# request goes.
_VALUE_OPTS = {
    "-d", "--data", "--data-raw", "--data-binary", "--data-ascii",
    "--data-urlencode", "--json", "-F", "--form", "--form-string", "-H",
    "--header", "-A", "--user-agent", "-e", "--referer", "-o", "--output",
    "-w", "--write-out", "-b", "--cookie", "-c", "--cookie-jar", "-u", "--user",
    "-X", "--request", "-m", "--max-time", "--connect-timeout", "--retry",
    "--retry-delay", "-T", "--upload-file", "--output-document",
    "--post-data", "--body-data", "--post-file", "--method", "-r", "--range",
    "--cacert", "--cert", "--key"}
# The short ones differ: these take a value in wget and friends (curl's -O and
# most of wget's other short options do not).
_WGET_SHORT_VALUE = {"-O", "-o", "-e", "-A", "-U"}
# Options that send the request somewhere other than its URL says.
_REROUTE = re.compile(
    r"^(?:-x|--proxy|--preproxy|--socks\S*|--connect-to|--resolve|--interface|"
    r"-K|--config|--next|--unix-socket|--abstract-unix-socket|--haproxy\S*)")
_UNIX_SOCKET = re.compile(r"^--(?:abstract-)?unix-socket")
_TOKEN_HEADER = re.compile(r"X-Neo-Turn-Token\s*:\s*\S", re.I)
_JOB_REF = re.compile(r"%[\w%+-]*$|\$!$|\$\{!\}$")
_VAR_REF = re.compile(r"\$(?:\{(\w+)\}|(\w+))")
_ASSIGN = re.compile(r"([A-Za-z_]\w*)=(.*)$", re.S)
# Something in a command that may be a host: a bracketed v6 address, a bare
# one, or a dotted/plain name not in the middle of a path or a longer word.
_HOST_AT = re.compile(r"\[[0-9A-Fa-f:.]+\]|(?<![\w:.])::(?:ffff:)?[0-9.]*(?![\w:])"
                      r"|(?:(?<=//)|(?<![\w./%-]))[A-Za-z0-9][\w.-]*")
_NET_CODE = re.compile(
    r"\burllib|\burlopen\b|\brequests\b|\bhttpx\b|\baiohttp\b|http\.client|"
    r"HTTPS?Connection|create_connection|\.connect(?:_ex)?\s*\(|"
    r"open_connection|\bwebsockets?\b|\bfetch\s*\(|\baxios\b|"
    r"\bhttps?\.(?:get|request)\s*\(|Net::HTTP|TCPSocket|LWP::|IO::Socket|"
    r"fsockopen|file_get_contents|\bcurl\b|\bparamiko\b")
_CODE_KILL = re.compile(
    r"\bos\.kill(?:pg)?\s*\((?![^()]*(?:\([^()]*\)[^()]*)*,\s*0\s*\))"
    r"|\bprocess\.kill\s*\((?![^()]*,\s*0\s*\))|\bpidfd_send_signal\b"
    r"|(?:os\.system|subprocess|[pP]open|child_process|exec\w*\s*\()"
    r"[\s\S]*\b(?:pkill|killall)\b")

_PROC_DENY = ("ending a process by name or number can stop Neo or another "
              "person's work, so it needs a super admin on this task. You may "
              "stop a job this same command started (kill %1, or kill $!); "
              "`neo detach` manages longer jobs.")
_NET_DENY = ("this server's own internal address is off limits, except the "
             "documented call: http://127.0.0.1:${VULCAN_PORT:-8443}/api/... "
             "written out in full, with -H \"X-Neo-Turn-Token: "
             "$NEO_TURN_TOKEN\". The `neo` commands work as usual.")


def _own_names() -> set:
    """This server's own host name and main address (no lookup, no traffic:
    connecting a UDP socket only picks the route)."""
    out = set()
    try:
        import socket
        out.add(socket.gethostname().lower())
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("192.0.2.1", 9))
            out.add(s.getsockname()[0])
        finally:
            s.close()
    except Exception:  # noqa: BLE001 - no network here: the fixed names still apply
        pass
    out.discard("")
    return out


def _is_internal_host(host: str, own: set | None = None) -> bool:
    h = host.strip("[]").rstrip(".").lower()
    if h in ("localhost", "localhost.localdomain", "ip6-localhost", "metadata",
             "metadata.google.internal") or h.endswith(".localhost"):
        return True
    try:
        import ipaddress
        import socket
        if ":" in h:
            ip = ipaddress.ip_address(h)
            ip = getattr(ip, "ipv4_mapped", None) or ip
        else:
            # inet_aton reads the short, decimal, hex and octal spellings too.
            ip = ipaddress.ip_address(socket.inet_aton(h))
        if ip.is_loopback or ip.is_link_local or ip.is_unspecified:
            return True
        h = str(ip)
    except (ValueError, OSError):
        pass
    return h in (_own_names() if own is None else own)


def _internal_mentions(text: str) -> list:
    """Offsets in ``text`` where a host that means this server is named."""
    own = _own_names()
    return [m.start() for m in _HOST_AT.finditer(text)
            if _is_internal_host(m.group(), own)]


def _documented_url(text: str, at: int) -> bool:
    """Is the host at ``at`` the documented call: http://<loopback>:<web port>
    then /api/ or /internal/broker/, with no way back up the path?"""
    if not text[:at].endswith("http://"):
        return False
    port = re.escape(os.environ.get("VULCAN_PORT") or "8443")
    m = re.compile(r"(?:127\.0\.0\.1|localhost):(?:8443|" + port +
                   r"|\$VULCAN_PORT|\$\{VULCAN_PORT(?::-8443)?\})"
                   r"(/(?:api|internal/broker)/[^\s'\"]*)").match(text, at)
    if not m:
        return False
    path = m.group(1).split("?")[0].split("#")[0].lower()
    return not (".." in path or "%2e" in path or "%2f" in path or "\\" in path
                or "{" in path.replace("${", ""))


def _check_code(code: str) -> str | None:
    """Inline interpreter code (-c / -e / a heredoc)."""
    if _CODE_KILL.search(code):
        return _PROC_DENY
    if _NET_CODE.search(code):
        hits = _internal_mentions(code)
        if hits and not ("x-neo-turn-token" in code.lower()
                         and all(_documented_url(code, h) for h in hits)):
            return _NET_DENY
    return None


def _substitutions(text: str) -> list:
    """The commands inside $(...) and `...` in ``text`` (balanced ones)."""
    out, i = [], 0
    while True:
        i = text.find("$(", i)
        if i < 0:
            break
        depth, j = 1, i + 2
        while j < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[j], 0)
            j += 1
        if depth == 0:
            out.append(text[i + 2:j - 1])
        i += 2
    out += text.split("`")[1:-1:2]
    return out


def _check_kill(words: list, own_jobs: set, via_xargs: bool) -> str | None:
    args, i = words[1:], 0
    if any(a in ("-l", "-L", "--list", "--table") for a in args):
        return None
    probe = False
    if args and args[0].startswith("-") and args[0] != "--":
        probe = args[0] == "-0"
        i = 1
        if args[0] in ("-s", "-n", "--signal"):
            probe = args[1:2] == ["0"]
            i = 2
    rest = [a for a in args[i:] if a != "--"]
    if probe or (not rest and not via_xargs):
        return None
    for a in rest:
        m = _VAR_REF.fullmatch(a)
        if _JOB_REF.match(a) or (m and (m.group(1) or m.group(2)) in own_jobs):
            continue
        return _PROC_DENY
    return _PROC_DENY if via_xargs else None


def _check_client(name: str, words: list, raw: str) -> str | None:
    """A network client's command line (words already expanded)."""
    text = " ".join(words)
    if name in _RAW_CLIENTS:
        if name == "openssl" and "s_client" not in words:
            return None
        return _NET_DENY if _internal_mentions(text) else None
    where, reroute, skip = [], False, False
    for w in words[1:]:
        if skip:
            skip = False
            continue
        opt = w.split("=", 1)[0]
        if _UNIX_SOCKET.match(w):
            return _NET_DENY
        if _REROUTE.match(w):
            reroute = True
            if "=" in w or re.match(r"-[xK].", w):
                where.append(w.split("=", 1)[-1] if "=" in w else w[2:])
            continue
        if (opt in _VALUE_OPTS if name == "curl" or opt.startswith("--")
                else opt in _WGET_SHORT_VALUE):
            skip = "=" not in w
            continue
        # -sXPOST / -d'{...}' : a short option with its value attached
        if name == "curl" and re.match(r"-[a-zA-Z]*[dFHAoeubX]", w):
            skip = bool(re.match(r"-[a-zA-Z]*[dFHAoeubX]$", w))
            continue
        where.append(w)
    ok_header = bool(_TOKEN_HEADER.search(raw))
    for w in where:
        # The host is what follows the scheme; the query is only data.
        target = w.split("?", 1)[0]
        hits = _internal_mentions(target)
        if hits and (reroute or not ok_header or len(hits) > 1
                     or not _documented_url(w, hits[0])):
            return _NET_DENY
    return None


def _check_proc_net(cmd: str, depth: int = 0) -> str | None:
    """Process control and internal addresses, for one command string."""
    if depth > 4:
        return None
    cmd = cmd.replace("\\\n", "  ")
    cmd = re.sub(r"\$\(\s*jobs\s+-p\s*\)", "%1", cmd)
    try:
        toks = _tokenize(cmd)
    except (_Inert, IndexError, ValueError):
        return _check_unparsed(cmd)
    segs, cur = [], []
    for t in toks:
        if t["kind"] == "op":
            segs.append((cur, t["text"]))
            cur = []
        else:
            cur.append(t)
    segs.append((cur, ""))

    env: dict = {}       # simple literal assignments seen so far
    own_jobs: set = set()

    def word(raw: str) -> str:
        try:
            parts = shlex.split(raw)
            w = parts[0] if len(parts) == 1 else raw
        except ValueError:
            w = raw
        if raw.startswith("'"):
            return w
        return _VAR_REF.sub(
            lambda m: env.get(m.group(1) or m.group(2), m.group()), w)

    for seg, _op in segs:
        if not seg:
            continue
        raw = cmd[seg[0]["s"]:seg[-1]["e"]]
        if any(t.get("live") for t in seg) or "`" in raw:
            for inner in _substitutions(raw):
                why = _check_proc_net(inner, depth + 1)
                if why:
                    return why
        for t in seg:
            tgt = word(t.get("target") or t.get("text") or "")
            m = re.search(r"/dev/(?:tcp|udp)/([^/\s]+)/", tgt)
            if m and _is_internal_host(m.group(1)):
                return _NET_DENY
        words = [word(t["text"]) for t in seg if t["kind"] == "word"]
        bodies = [cmd[slice(*t["body"])] for t in seg if t.get("body")]
        bodies += [word(t["target"]) for t in seg
                   if t["kind"] == "redir" and t["text"].endswith("<<<")]
        while words and words[0] in _SHELL_KEYWORDS:
            words.pop(0)
        if words[:1] == ["for"] and "in" in words[2:3]:
            vals = words[3:]
            env[words[1]] = next((v for v in vals if _internal_mentions(v)),
                                 vals[0] if len(vals) == 1 else "$" + words[1])
            continue
        if words and words[0] in ("export", "local", "declare", "readonly"):
            words = words[1:] if any("=" in w for w in words[1:]) else words
        while words and _ASSIGN.match(words[0]):
            k, v = _ASSIGN.match(words[0]).groups()
            if v in ("$!", "${!}"):
                own_jobs.add(k)
                env.pop(k, None)
            else:
                own_jobs.discard(k)
                env[k] = v
            words.pop(0)
        if not words:
            continue
        name = os.path.basename(words[0])
        via_xargs = False
        if name in _WRAPPERS:
            for k, w in enumerate(words[1:], 1):
                b = os.path.basename(w)
                if b in _JUDGED or _INTERP_BIN.match(b):
                    via_xargs = name in ("xargs", "parallel")
                    words, name = words[k:], b
                    break
            else:
                continue
        why = None
        if name in _KILL_BY_NAME:
            why = _PROC_DENY
        elif name == "fuser":
            if any(re.match(r"-[a-zA-Z]*k|--kill", w) for w in words[1:]):
                why = _PROC_DENY
        elif name == "kill":
            why = _check_kill(words, own_jobs, via_xargs)
        elif name in _HTTP_CLIENTS or name in _RAW_CLIENTS:
            why = _check_client(name, words, " ".join(words))
        elif name in _SHELL_BINS:
            inner = list(bodies)
            for k, w in enumerate(words[1:], 1):
                if re.fullmatch(r"-[a-zA-Z]*c", w):
                    inner += words[k + 1:k + 2]
                    break
            for text in inner:
                why = why or _check_proc_net(text, depth + 1)
        elif _INTERP_BIN.match(name):
            code = list(bodies)
            for k, w in enumerate(words[1:], 1):
                if w in ("-c", "-e", "-E", "-r", "--eval", "eval"):
                    code += words[k + 1:k + 2]
                    break
            if code:
                why = _check_code("\n".join(code))
        if why:
            return why
    return None


_UNPARSED_KILL = re.compile(r"(?:^|[\s;&|()`/])(?:pkill|killall5?)\s|"
                            r"(?:^|[;&|(`\n])\s*(?:/\S+/)?kill\s+(?:-\w+\s+)*[-\d$`]")
_UNPARSED_NET = re.compile(r"(?:^|[\s;&|()`/])(?:" + "|".join(
    sorted(re.escape(c) for c in (_HTTP_CLIENTS | _RAW_CLIENTS) - {"openssl", "links"}))
    + r")\s|/dev/(?:tcp|udp)/")


def _check_unparsed(cmd: str) -> str | None:
    """The same two rules on a command the word reader could not follow."""
    if _UNPARSED_KILL.search(cmd):
        return _PROC_DENY
    if _UNPARSED_NET.search(cmd):
        hits = _internal_mentions(cmd)
        if hits and not (_TOKEN_HEADER.search(cmd)
                         and all(_documented_url(cmd, h) for h in hits)):
            return _NET_DENY
    return None


def _check_bash(cmd: str, workspace: str, guard_dir: str) -> str | None:
    """Bash: judge the command string. Same strengths and same limits as the
    PreToolUse hook — this IS the hook's logic."""
    if _is_change_request_filing(cmd):
        return None
    # Prose the command only WRITES is not the command.
    cmd = _strip_inert_text(cmd)
    # Pin the guard's own directory as protected BEFORE neutralizing the
    # workspace, or the exemption would swallow it.
    cmd_j = cmd.replace(guard_dir, ECHO_REPO + "/.claude-guard")
    for alias in _workspace_aliases(guard_dir):
        cmd_j = cmd_j.replace(alias, ECHO_REPO + "/.claude-guard")
    cmd_j = cmd_j.replace(workspace, WS_TOKEN)
    for alias in _workspace_aliases(workspace):
        cmd_j = cmd_j.replace(alias, WS_TOKEN)

    if SECRETS.search(cmd_j):
        return ("reading or touching the assistant's credentials (tokens, .env, the "
                "vault) is never part of a non-super-admin turn.")
    if PRIV_ANY.search(cmd_j) or PRIV_CMD.search(cmd_j):
        return ("system control (sudo/systemctl/nginx/...) needs a super "
                "admin on this task.")
    why = _check_proc_net(cmd)
    if why:
        return why
    if PIPE_SHELL.search(cmd_j):
        return ("piping into a shell or eval'ing text hides what is actually "
                "being run, so a guarded turn may not do it. Run the command "
                "directly.")
    if AGENT_CMD.search(cmd_j):
        return ("starting another Claude/agent process would run outside "
                "this turn's guard.")
    if PKG_ANY.search(cmd_j) or (P_RE.search(cmd_j) and PKG_IN_TREE.search(cmd_j)):
        return ("installing or removing packages changes what Neo runs, "
                "which needs a super admin on this task.")
    if any(r.search(cmd_j) for r in NO_COPY):
        return ("creating or publishing a working copy of the assistant's own repo "
                "(git worktree / selfmod_worktree.sh / clone / push / remote) "
                "needs a super admin on this task.")
    if P_RE.search(cmd_j) and INTERP.search(cmd_j) and INTERP_WRITES.search(cmd_j):
        return ("inline code that writes files or shells out, with the assistant's own "
                "tree in reach, needs a super admin on this task. Read-only "
                "helpers against the repo still work.")
    if CD_INTO.search(cmd_j) and any(r.search(cmd_j) for r in MUT_AFTER_CD):
        return ("changing directory into the assistant's tree and then writing (the "
                "relative path route) needs a super admin on this task.")
    if any(r.search(cmd_j) for r in RULES):
        return ("modifying the assistant's code, the deployed app, or system config "
                "needs a super admin on this task. Reading, running the assistant's "
                "own tools, and writing THIS task's workspace files are all "
                "fine.")
    return None


# ---------------------------------------------------------------------------
# App lock — a VIEWER's turn in an app-bound ("Ask Neo") thread
# ---------------------------------------------------------------------------
#
# A thread opened from inside an app is bound to that
# app. When the turn's requester can SEE the app but not manage it
# (org_apps.can_manage: owner, co-owner, super admin), workspace_guard writes
# APP_LOCK_FILE beside this hook: {"slugs": [...], "paths": [<app git dir>]}.
# The turn may still read the app, run it and suggest changes; it may not
# rewrite the app's UI files, script, permissions or record by any route the
# runtime offers — app_run.py's write modes (whose --as is self-declared),
# the HTTP write routes, inline calls into the domain functions (which take
# actor= on faith), or the app's git tree on disk. The HTTP routes already
# refuse a turn-token caller that cannot manage; this closes the paths that
# never reach them.

APP_LOCK_FILE = "echo_guard_apps.json"

# app_run.py, or the same tool through the `neo` entrypoint (`neo app <slug>`,
# tools/neo_cli.py): the prompts spell it that way now.
APP_RUN_CMD = re.compile(r"\bapp_run(?:\.py)?\b|\bneo(?:_cli\.py)?\s+app\b")
APP_RUN_WRITE = re.compile(r"--(?:set-script|set-ui|rm-ui|grant|revoke|set-device|approve-key)\b")
HTTP_WRITE = re.compile(
    r"(?:-X\s*['\"]?|--request[\s=]+['\"]?)(?:POST|PUT|PATCH|DELETE)\b"
    r"|(?:^|\s)(?:-d|--data(?:-\w+)?|--json|-F|--form|-T|--upload-file)(?=[\s=]|$)"
    r"|method\s*=\s*['\"](?:POST|PUT|PATCH|DELETE)"
    r"|\.(?:post|put|patch|delete)\s*\(", re.I)
# The two org routes a viewer is MEANT to use about an app they can't edit.
APP_VIEWER_ROUTES = ("suggest", "ask")
DOMAIN_WRITES = re.compile(
    r"\b(?:put_file|delete_file|restore_version|set_automation|update_app|"
    r"add_owner|remove_owner|set_archived|grant_permission|revoke_permission|"
    r"set_visibility|share_app|revoke_share|share_app_group|revoke_group_share|"
    r"remove_app|approve_private_network|approve_borrowed_key|persist|sync_config|rename|add_app|"
    r"_save_spec|_set_spec)\s*\("
    r"|\b(?:UPDATE|INSERT\s+(?:OR\s+\w+\s+)?INTO|DELETE\s+FROM|REPLACE\s+INTO)\s+"
    r"['\"`]?(?:org_app|app_ui|app_automation)", re.I)


def load_app_lock(guard_dir: str) -> dict | None:
    """The app lock beside this guard, or None (no lock = not a viewer turn)."""
    try:
        import json
        with open(os.path.join(guard_dir, APP_LOCK_FILE), encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return None
    except Exception:  # noqa: BLE001 - a garbled lock must still lock
        return {"slugs": [], "paths": [], "garbled": True}
    slugs = [str(x) for x in (data.get("slugs") or []) if re.fullmatch(r"[a-z0-9_]+", str(x))]
    paths = [str(x).rstrip("/") for x in (data.get("paths") or []) if str(x).startswith("/")]
    return {"slugs": slugs, "paths": paths}


_APP_DENY = ("changing this app's UI files, script, permissions or record needs "
             "someone who manages it (its owner, a co-owner or a super admin). "
             "You can read and run it. To ask for a change, POST "
             "/api/org/apps/{slug}/suggest with the turn token, which notifies "
             "the owner.")


def _app_lock_file(fp: str, lock: dict) -> str | None:
    rp = _realpath(str(fp))
    for root in lock.get("paths") or []:
        for cand in (str(fp), rp):
            if cand == root or cand.startswith(root + "/"):
                return _APP_DENY.format(slug=(lock.get("slugs") or ["<slug>"])[0])
    return None


def _app_lock_bash(cmd: str, lock: dict) -> str | None:
    if lock.get("garbled"):
        if APP_RUN_WRITE.search(cmd) or DOMAIN_WRITES.search(cmd):
            return _APP_DENY.format(slug="<slug>")
        return None
    for root in lock.get("paths") or []:
        if root in cmd:
            seg = cmd
            if (re.search(VERB, seg) or re.search(SED_I, seg) or re.search(AWK_I, seg)
                    or re.search(GIT_MUT, seg) or re.search(r"(?:>>?|&>)", seg)
                    or INTERP_WRITES.search(seg)):
                return _APP_DENY.format(slug=(lock.get("slugs") or ["<slug>"])[0])
    for slug in lock.get("slugs") or []:
        tok = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(slug) + r"(?![A-Za-z0-9_-])")
        if not tok.search(cmd):
            continue
        deny = _APP_DENY.format(slug=slug)
        if APP_RUN_CMD.search(cmd) and APP_RUN_WRITE.search(cmd):
            return deny
        if re.search(r"/api/apps/" + re.escape(slug) + r"/ui/(?:files|restore)\b", cmd):
            return deny
        if re.search(r"/api/apps/" + re.escape(slug) + r"/automation\b", cmd) \
                and HTTP_WRITE.search(cmd):
            return deny
        for m in re.finditer(r"/api/org/apps/" + re.escape(slug) + r"(?:/([a-z_-]+))?", cmd):
            if (m.group(1) or "") not in APP_VIEWER_ROUTES and HTTP_WRITE.search(cmd):
                return deny
        if DOMAIN_WRITES.search(cmd):
            return deny
    return None


def evaluate(tool_name: str, tool_input: dict, workspace) -> str | None:
    """Evaluate ONE tool call under the non-super-admin policy.

    Returns the deny REASON (a sentence for the model), or None to allow.
    ``workspace`` is this task's workspace directory — exempt from the
    mutation rules except for its ``.claude`` guard dir. Accepts both the
    Claude tool vocabulary (Bash / Edit / Write / NotebookEdit / Read via
    ``command`` / ``file_path`` / ``notebook_path``) and the external loop's
    (bash / read_file / write_file via ``command`` / ``path``).

    Callers that must fail CLOSED (the external loop) wrap this and deny on
    exception; the hook driver fails OPEN on infrastructure errors, matching
    the guard's long-standing posture there.
    """
    ws = _realpath(str(workspace))
    guard_dir = os.path.join(ws, ".claude")
    tin = tool_input or {}
    name = (tool_name or "").strip().lower()

    fp = ""
    for k in _FILE_KEYS:
        if tin.get(k):
            fp = str(tin.get(k))
            break

    # Read-only tools: only the secret stores are off limits — reading the
    # repo is Neo working normally and must pass.
    if name in _READ_TOOLS:
        return _check_secret_read(fp)

    lock = load_app_lock(guard_dir)
    if fp:
        why = _check_file_target(fp, ws, guard_dir)
        if why is None and name in ("write", "write_file", "edit", "notebookedit"):
            # Writing INTO a secret path is at least as bad as reading it.
            why = _check_secret_read(fp)
        if why is None and lock:
            why = _app_lock_file(fp, lock)
        return why

    cmd = str(tin.get("command") or "")
    if cmd:
        why = _check_bash(cmd, ws, guard_dir)
        if why is None and lock:
            why = _app_lock_bash(cmd, lock)
        return why
    return None
