#!/usr/bin/env python3
"""Foreground limit: a turn talks to the user, it does not grind in front of them.

The problem. A thread's agent did long
foreground work INSIDE the conversational turn: edits, test suites, builds.
The thread went silent for many minutes and the user's messages got no
answer. A conversational turn must never do that work itself. The prompt
already said to detach long work. Prose loses to prose

Rule (``TurnBudget.check``):

* The budget clock starts at the turn's FIRST tool call. It measures wall
  clock from then, not the sum of tool durations, because what the user feels
  is silence: model think time between tool calls is silence too. It also
  needs no PostToolUse pairing, which a denied or crashed call would break.
* For the first ``NEO_TURN_FOREGROUND_BUDGET_S`` seconds (default 60)
  everything is allowed.
* After that, a tool call is refused unless it is:
  - a HAND-OFF: ``neo detach launch|status|rearm ...`` (or
    ``tools/detach.py``), which is unlimited because it is the way out;
  - META: ``TodoWrite`` / ``ToolSearch``, which are instant and do no work;
  - a PANE STEP: ONE quick ``neo pane status|read|screenshot|goto|click|type|
    key|act|vault-*`` call (or ``tools/neo_pane.py ...``). A single
    look at / poke of the requester's browser is how a conversational turn
    answers "what's on my pane"; it costs no grace call. Its timeout is
    ALWAYS clamped to ``PANE_STEP_MAX_S`` (45s), before or after the budget,
    so one step can never become foreground grinding. ``neo pane run`` and
    ``neo pane pilot`` (a browser SEQUENCE as a background job) are HAND-OFFs;
  - a short READ-ONLY STATUS CHECK, at most ``NEO_TURN_FOREGROUND_GRACE_CALLS``
    of them (default 6) after the budget is spent. The allowlist is ``Read``
    (already capped by ``bounded_reads``) and ``Glob``, plus a Bash command
    built only from ``cat head tail ls wc pwd date ps pgrep stat`` (no
    ``tail -f``) and ``git status|log|rev-parse|branch``, optionally prefixed
    by ``cd DIR &&``. There are no pipes, redirects, ``;``, ``&``, ``||`` or
    command substitution, so nothing can be smuggled in after the allowed
    command.
  Everything else is refused: Edit, Write, Grep, WebFetch, MCP tools,
  foreground subagents, and any other Bash command. Writing the reply is not a
  tool call, so it is always possible.
* NEVER LOSE WRITTEN CONTENT (a refused save once lost a fully written
  file). Two rules:
  - a ``Write`` / ``Edit`` / ``MultiEdit`` (agent_loop: ``write_file`` /
    ``edit_file``) whose target resolves INSIDE the turn workspace is allowed
    past the budget, up to ``NEO_TURN_FOREGROUND_SAVE_CALLS`` (default 4) per
    turn. That is the hand-off: the script a detached worker will run has to
    be written somewhere. (Until this, the refusal said "put the steps in a
    script" while refusing the Write that would create it.)
  - every OTHER refused write-type call (outside the workspace, allowance
    spent, ``NotebookEdit``) has its full input saved VERBATIM before the
    refusal returns: a Write's content to ``<workspace>/.neo-rescued/
    <utc>-<n>-<basename>``, an edit's input to a ``.json`` beside it
    (:func:`rescue`). The refusal names the saved path, the original target,
    and the exact detach command that applies it (``cp`` for a Write,
    ``neo/core/rescued_apply.py`` for an edit).
* The refusal LEADS with one unmistakable line ("REFUSED: foreground limit
  ..."), names the tool and what did or did not happen to the target, then
  tells the model to hand the rest of the work to a detached worker and
  reply to the user now. Each turn keeps a report (:meth:`TurnBudget.
  turn_report`: refusals, rescued files, detach launches) that the post-turn
  epilogue (``neo.core.turn_epilogue``) turns into a visible note when a turn
  ends refused with nothing handed off.
* A Bash call that is ALLOWED gets its timeout clamped
  (:meth:`TurnBudget.clamp_timeout_s`) to what is left of the budget, never
  below ``NEO_TURN_FOREGROUND_CLAMP_FLOOR_S`` (15s). A smaller timeout is
  never raised, and a call with no timeout is treated as the tool default of
  120s. Hand-offs and background calls are not clamped. On the SDK path the
  PreToolUse hook returns ``updatedInput`` (verified honoured by the bundled
  CLI 2.1.332, SDK 0.2.189) and a PostToolUseFailure hook tells the model
  that a clamped call timed out BECAUSE of the limit (:func:`clamp_note`).

It applies to every conversational turn, super admins included (Avery is the
one who hit it). Batch runs with no human waiting, such as scheduled
automations and inbox triage, wrap their ``runner.run`` in :func:`exempt`.
``NEO_TURN_FOREGROUND_BUDGET_S=0`` turns it off everywhere.

Fail OPEN: an internal error in the timer or the classifier allows the call
and logs at ERROR. A bug here must never brick turns.

Installed in two places, with one source of truth (this module):

* Claude/SDK turns: ``neo.core.engine.build_claude_options`` adds a
  PreToolUse hook (:func:`hook_callback`). A persistent session reuses its
  hooks across turns, so ``neo.web.neo_session`` calls
  :meth:`TurnBudget.start_turn` whenever it opens a turn.
* Non-Claude turns: ``neo.core.agent_loop._run_tool_loop`` calls
  :meth:`TurnBudget.check` before every tool call.
"""
from __future__ import annotations

import contextlib
import contextvars
import itertools
import json
import logging
import os
import shlex
import threading
import time
from typing import Any, Callable, Iterator, Optional

log = logging.getLogger("foreground_budget")

BUDGET_SETTING = "TURN_FOREGROUND_BUDGET_S"      # NEO_* first, legacy ECHO_*
GRACE_SETTING = "TURN_FOREGROUND_GRACE_CALLS"
IDLE_RESET_SETTING = "TURN_FOREGROUND_IDLE_RESET_S"
CLAMP_FLOOR_SETTING = "TURN_FOREGROUND_CLAMP_FLOOR_S"
SAVE_SETTING = "TURN_FOREGROUND_SAVE_CALLS"
DEFAULT_SAVE_CALLS = 4
RESCUE_DIRNAME = ".neo-rescued"
DEFAULT_BUDGET_S = 60.0
DEFAULT_GRACE_CALLS = 6
# Backstop for a persistent session whose turn boundary was missed (say, the
# CLI ran a trailing steer as its own turn). With no tool call for this long,
# the next call starts a fresh budget instead of inheriting a stale one.
DEFAULT_IDLE_RESET_S = 600.0
# TIMEOUT CLAMP (item 2 of the t3710 follow-ups): a Bash call that IS allowed
# gets its timeout capped at what is left of the budget, so one long
# foreground command cannot outlive the limit. Never below this floor, so a
# call made at second 59 still gets a fair chance to finish a quick check.
DEFAULT_CLAMP_FLOOR_S = 15.0
# What the tools do when no timeout is given (Claude Bash: 120000 ms; the
# agent_loop's bash: timeout_sec 120). Both cap at 600s.
DEFAULT_TOOL_TIMEOUT_S = 120.0
MAX_TOOL_TIMEOUT_S = 600.0

LOG_NAME = "foreground-budget.log"

# Tool vocabulary. Claude names, plus the agent_loop's lower-case names.
_META_TOOLS = frozenset({"TodoWrite", "ToolSearch"})
_READ_TOOLS = frozenset({"Read", "Glob", "read_file", "glob"})
_BASH_TOOLS = frozenset({"Bash", "bash"})
# Write-type tools: allowed past the budget inside the workspace (a small
# allowance), and RESCUED (input saved verbatim) whenever refused.
_WRITE_TOOLS = frozenset({"Write", "write_file"})
_EDIT_TOOLS = frozenset({"Edit", "MultiEdit", "edit_file"})
_NOTEBOOK_TOOLS = frozenset({"NotebookEdit"})
_SAVE_TOOLS = _WRITE_TOOLS | _EDIT_TOOLS | _NOTEBOOK_TOOLS

_STATUS_BINARIES = frozenset({"cat", "head", "tail", "ls", "wc", "pwd", "date",
                              "ps", "pgrep", "stat"})
_GIT_STATUS_SUBCOMMANDS = frozenset({"status", "log", "rev-parse", "branch"})
_DETACH_OPS = frozenset({"launch", "status", "rearm", "startcheck"})
_FOLLOW_FLAGS = ("-f", "-F", "--follow", "--retry")
# `neo pane`: single steps are PANE, sequences are HANDOFF.
_PANE_STEP_OPS = frozenset({"status", "read", "screenshot", "goto", "click", "type", "scroll",
                            "key", "act", "download", "vault-list", "vault-fill", "vault-card-fill",
                            "vault-signin", "vault-otp"})
_PANE_BACKGROUND_OPS = frozenset({"run", "pilot"})
# `neo vm` mirrors it: one VM step is a PANE step (the CLI caps
# itself at 40s); `neo vm pilot` is a background run.
_VM_STEP_OPS = frozenset({"status", "ensure", "tabs", "new-tab", "switch", "close", "screenshot",
                          "goto", "click", "type", "key", "scroll", "move", "drag", "lease",
                          "unlease", "handoff", "vault-fill", "vault-otp"})
_VM_BACKGROUND_OPS = frozenset({"pilot"})
PANE_STEP_MAX_S = 45.0

HANDOFF = "handoff"
META = "meta"
PANE = "pane"
STATUS = "status"
WORK = "work"

# --------------------------------------------------------------------------- #
# Exemption for batch runs (no human waiting)                                 #
# --------------------------------------------------------------------------- #

_EXEMPT: contextvars.ContextVar[Optional[str]] = contextvars.ContextVar(
    "neo_foreground_budget_exempt", default=None)


@contextlib.contextmanager
def exempt(reason: str) -> Iterator[None]:
    """Run the enclosed turn with NO foreground limit. Use this only for runs
    with no human waiting on the thread: scheduled automations and inbox
    triage. The decision is read when the turn's options are built, which
    happens synchronously inside ``runner.run``, so a ``with`` around that
    call covers it."""
    tok = _EXEMPT.set(reason or "exempt")
    try:
        yield
    finally:
        _EXEMPT.reset(tok)


def exempt_reason() -> Optional[str]:
    try:
        return _EXEMPT.get()
    except Exception:  # noqa: BLE001
        return None


# --------------------------------------------------------------------------- #
# Config                                                                       #
# --------------------------------------------------------------------------- #

def _setting(name: str, default: str) -> str:
    from neo.core.config import setting  # stdlib-only: cannot fail to import
    return setting(name, default)


def _float_setting(name: str, default: float) -> float:
    raw = (_setting(name, "") or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        log.error("foreground budget: %s=%r is not a number; using %s",
                  name, raw, default)
        return default
    return v if v == v else default  # NaN → default


def budget_seconds() -> float:
    """The configured budget in seconds; 0 or less means off."""
    return _float_setting(BUDGET_SETTING, DEFAULT_BUDGET_S)


def grace_calls() -> int:
    return max(0, int(_float_setting(GRACE_SETTING, float(DEFAULT_GRACE_CALLS))))


def idle_reset_seconds() -> float:
    return _float_setting(IDLE_RESET_SETTING, DEFAULT_IDLE_RESET_S)


def save_calls() -> int:
    """Workspace writes allowed past the budget per turn (the hand-off)."""
    return max(0, int(_float_setting(SAVE_SETTING, float(DEFAULT_SAVE_CALLS))))


def clamp_floor_seconds() -> float:
    return max(1.0, _float_setting(CLAMP_FLOOR_SETTING, DEFAULT_CLAMP_FLOOR_S))


def enabled() -> bool:
    """On for this turn: a positive budget and not inside :func:`exempt`."""
    try:
        return budget_seconds() > 0 and exempt_reason() is None
    except Exception:  # noqa: BLE001
        log.exception("foreground budget: enabled() failed; failing OPEN (off)")
        return False


# --------------------------------------------------------------------------- #
# Classification                                                              #
# --------------------------------------------------------------------------- #

def _split_command(cmd: str) -> Optional[list[str]]:
    """Split a shell command on UNQUOTED ``&&`` into segments. Returns None
    when the command contains anything that could run more than the visible
    command: an unquoted ``; | & < > ( )`` or newline, a ``$(`` or backtick
    outside single quotes, or an unbalanced quote."""
    segs: list[str] = []
    cur: list[str] = []
    q: Optional[str] = None
    i, n = 0, len(cmd)
    while i < n:
        c = cmd[i]
        if q == "'":
            cur.append(c)
            if c == "'":
                q = None
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            if cmd[i + 1] == "\n":
                return None
            cur.append(cmd[i:i + 2])
            i += 2
            continue
        if c == "`" or (c == "$" and i + 1 < n and cmd[i + 1] == "("):
            return None
        if q == '"':
            cur.append(c)
            if c == '"':
                q = None
            i += 1
            continue
        if c in ("'", '"'):
            q = c
            cur.append(c)
            i += 1
            continue
        if c == "&" and i + 1 < n and cmd[i + 1] == "&":
            segs.append("".join(cur))
            cur = []
            i += 2
            continue
        if c in ";|&<>()\n\r":
            return None
        cur.append(c)
        i += 1
    if q is not None:
        return None
    segs.append("".join(cur))
    out = []
    for s in segs:
        try:
            argv = shlex.split(s)
        except ValueError:
            return None
        if not argv:
            return None  # "a && && b" or a trailing &&
        out.append(argv)
    return out  # type: ignore[return-value]


def _base(tok: str) -> str:
    return tok.rsplit("/", 1)[-1]


def _is_detach(argv: list[str]) -> bool:
    """``neo detach <op>``, ``.../tools/neo_cli.py detach <op>``, or
    ``[python3] .../tools/detach.py <op>`` with op launch|status|rearm."""
    a = list(argv)
    if a and _base(a[0]).startswith("python"):
        a = a[1:]
    if len(a) >= 3 and (_base(a[0]) == "neo" or a[0].endswith("tools/neo_cli.py")) \
            and a[1] == "detach":
        return a[2] in _DETACH_OPS
    if len(a) >= 2 and (a[0] == "detach.py" or a[0].endswith("tools/detach.py")):
        return a[1] in _DETACH_OPS
    return False


def _pane_op(argv: list[str]) -> Optional[str]:
    """``"step"`` / ``"background"`` for ``neo pane <op>`` / ``neo vm <op>``,
    ``.../tools/neo_cli.py pane <op>`` or ``[python] .../tools/neo_pane.py
    <op>``; None for anything else (incl. ``neo pane --help``)."""
    a = list(argv)
    if a and _base(a[0]).startswith("python"):
        a = a[1:]
    op = None
    steps, background = _PANE_STEP_OPS, _PANE_BACKGROUND_OPS
    if len(a) >= 3 and (_base(a[0]) == "neo" or a[0].endswith("tools/neo_cli.py")) \
            and a[1] in ("pane", "vm"):
        op = a[2]
        if a[1] == "vm":
            steps, background = _VM_STEP_OPS, _VM_BACKGROUND_OPS
    elif len(a) >= 2 and (a[0] == "neo_pane.py" or a[0].endswith("tools/neo_pane.py")):
        op = a[1]
    elif len(a) >= 2 and (a[0] == "neo_vm.py" or a[0].endswith("tools/neo_vm.py")):
        op = a[1]
        steps, background = _VM_STEP_OPS, _VM_BACKGROUND_OPS
    if op in steps:
        return "step"
    if op in background:
        return "background"
    return None


def _is_status_argv(argv: list[str]) -> bool:
    b = _base(argv[0])
    if b == "git":
        rest = [t for t in argv[1:] if not t.startswith("-")]
        # "git -C dir status" → skip -C's value
        if len(argv) >= 3 and argv[1] == "-C":
            rest = [t for t in argv[3:] if not t.startswith("-")]
        return bool(rest) and rest[0] in _GIT_STATUS_SUBCOMMANDS
    if b not in _STATUS_BINARIES:
        return False
    if b == "tail" and any(t in _FOLLOW_FLAGS or (t.startswith("-") and not t.startswith("--")
                                                  and ("f" in t[1:] or "F" in t[1:]))
                           for t in argv[1:]):
        return False
    return True


def classify(tool_name: str, tool_input: Any) -> str:
    """HANDOFF | META | PANE | STATUS | WORK for one tool call. Raises on garbage
    (the caller fails open)."""
    name = str(tool_name or "")
    if name in _META_TOOLS:
        return META
    if name in _READ_TOOLS:
        return STATUS
    if name in _BASH_TOOLS:
        ti = tool_input if isinstance(tool_input, dict) else {}
        cmd = str(ti.get("command") or "").strip()
        if not cmd:
            return WORK
        segs = _split_command(cmd)
        if not segs:
            return WORK
        *lead, last = segs
        # Leading segments may only be "cd DIR".
        if any(not (s[0] == "cd" and len(s) <= 2) for s in lead):
            return WORK
        if _is_detach(last):
            return HANDOFF
        pane = _pane_op(last)
        if pane == "background":
            return HANDOFF
        if pane == "step":
            return PANE
        if last[0] == "cd" and len(last) <= 2:
            return STATUS
        return STATUS if _is_status_argv(last) else WORK
    return WORK


# --------------------------------------------------------------------------- #
# The per-turn budget                                                          #
# --------------------------------------------------------------------------- #

def _launcher() -> str:
    try:
        from neo.core import detach_guard
        return detach_guard.LAUNCHER
    except Exception:  # noqa: BLE001
        return "tools/detach.py"


def _q(path: Any) -> str:
    return shlex.quote(str(path))


def _helper_path() -> str:
    """Absolute path of the stdlib-only apply helper (this tree's)."""
    import os
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), "rescued_apply.py")


def refusal_text(elapsed: float, budget: float, grace_left: int, *,
                 grace_spent: bool = False, tool: str = "",
                 saves_left: Optional[int] = None) -> str:
    """The refusal for a non-write call. LEADS with one unmistakable line
    naming the tool, so neither the model nor a person reading the
    transcript can mistake it for a run."""
    what = f"{tool} did not run" if tool else "this call did not run"
    head = (
        f"REFUSED (foreground limit, {int(budget)}s): {what}. "
        f"This turn has been doing tool work for {int(elapsed)}s "
        "(NEO_TURN_FOREGROUND_BUDGET_S). The user is waiting in this thread "
        "and gets no answer while you work in the foreground. "
    )
    if grace_spent:
        head += "You have also used all your read-only status checks. "
    if saves_left is None:
        try:
            saves_left = save_calls()
        except Exception:  # noqa: BLE001
            saves_left = DEFAULT_SAVE_CALLS
    if saves_left > 0:
        script = (
            "For multi-step work (edits + tests + commit), write the steps to a "
            "script INSIDE this turn's workspace (Write/Edit inside the "
            f"workspace is still allowed: {saves_left} call(s) left) and launch "
            "that. "
        )
    else:
        script = (
            "For multi-step work, launch an existing script, or pass the steps "
            "inline: `neo detach launch <name> -- bash -c '<steps>'` (the "
            "workspace-write allowance for this turn is used up). "
        )
    return head + (
        "Do NOT retry this call or work around it. Instead: "
        "(1) hand the rest of the work to a detached worker: "
        "`neo detach launch <short-name> -- <command ...>` "
        f"(same as `python3 {_launcher()} launch ...`). " + script +
        "The job runs outside this turn and wakes "
        "this thread with a new turn when it finishes. "
        "(2) Then reply to the user NOW: what is done, what is QUEUED (it is "
        "not 'running' until `neo detach status <name>` shows alive), and "
        "what comes next. "
        "Browser work: a sequence (sign-in, card swap, several clicks) is a "
        "background job: `neo pane run <script>` or `neo pane pilot \"<goal>\"`; "
        "one quick `neo pane status|read|screenshot|act ...` step is still allowed. "
        "Still allowed: `neo detach launch|status|rearm`, `neo pane <one step>`, "
        f"{grace_left} more short read-only check(s) (Read, Glob, "
        "cat/head/tail/ls/wc/ps, git status/log), and your reply."
    )


def save_refusal_text(tool: str, target: str, rescued: Optional[str], *,
                      why: str, elapsed: float, budget: float,
                      error: str = "", seq: int = 0) -> str:
    """The refusal for a write-type call. Leads with what happened to the
    target and where the content went, then the exact command that applies
    it from a detached worker."""
    tgt = target or "(no target path given)"
    if rescued:
        kind = "content" if tool in _WRITE_TOOLS else "edit (the full tool input)"
        head = (f"REFUSED (foreground limit, {int(budget)}s): {tool} did not run. "
                f"Nothing was written to {tgt}. Your full {kind} is SAVED at "
                f"{rescued} - it is not lost. ")
        job = f"apply-rescued-{seq or 1}"
        if tool in _WRITE_TOOLS:
            apply_cmd = (f"neo detach launch {job} -- python3 {_q(_helper_path())} "
                         f"{_q(rescued)} {_q(tgt)}")
            alt = f" (or plain `cp {_q(rescued)} {_q(tgt)}` inside a detached job)"
        else:
            apply_cmd = f"neo detach launch {job} -- python3 {_q(_helper_path())} {_q(rescued)}"
            alt = ""
        body = (f"Why: {why}. Apply it from a detached worker, do NOT retry the "
                f"{tool} call: `{apply_cmd}`{alt}. ")
    else:
        head = (f"REFUSED (foreground limit, {int(budget)}s): {tool} did not run. "
                f"Nothing was written to {tgt}, and saving a copy FAILED"
                f"{' (' + error + ')' if error else ''}: the content exists only in "
                "this tool call. ")
        body = (f"Why: {why}. Put it in a detached job instead of retrying here. ")
    return head + body + (
        f"This turn has done {int(elapsed)}s of tool work and the user is waiting. "
        "Then reply to the user NOW: say this hit the foreground limit, what was "
        "saved where, and what is QUEUED (not 'running' until `neo detach status "
        "<name>` shows alive)."
    )


def clamp_note(cap_s: float) -> str:
    """Told to the model when a call whose timeout we clamped timed out."""
    return (
        f"Cut short by the foreground limit: this command's timeout was capped "
        f"at {int(cap_s)}s because the turn's foreground budget "
        "(NEO_TURN_FOREGROUND_BUDGET_S) was nearly spent. It did NOT fail on "
        "its own. Do NOT rerun it in the foreground. Hand it to a detached "
        "worker: `neo detach launch <short-name> -- <command ...>` "
        f"(same as `python3 {_launcher()} launch ...`). Then reply to the "
        "user NOW: what is done, what is QUEUED (not 'running' until `neo "
        "detach status <name>` shows alive), and what comes next."
    )


def _given_timeout_s(tool_name: str, ti: dict) -> Optional[float]:
    """The timeout this call asked for, in seconds (None = tool default).
    Claude's Bash takes ``timeout`` in ms; the agent_loop's bash takes
    ``timeout_sec``."""
    key, scale = (("timeout", 1000.0) if tool_name == "Bash"
                  else ("timeout_sec", 1.0))
    raw = ti.get(key)
    if raw is None or raw == "":
        return None
    try:
        v = float(raw) / scale
    except (TypeError, ValueError):
        return None
    return v if v > 0 and v == v else None


# --------------------------------------------------------------------------- #
# Rescue: a refused write never loses its content                             #
# --------------------------------------------------------------------------- #

_RESCUE_SEQ = itertools.count(1)
_LAUNCH_VALUE_FLAGS = frozenset({"--cwd", "--check-in-min", "--wait-start"})
_REPORT_MAX = 50


def target_path(tool_name: str, tool_input: Any, workspace: Any = None) -> str:
    """The absolute path a write-type call targets, or "" when it names none.
    Relative paths (the agent_loop's ``path``) resolve against the workspace.
    Never raises."""
    try:
        ti = tool_input if isinstance(tool_input, dict) else {}
        raw = (ti.get("file_path") or ti.get("notebook_path") or ti.get("path") or "")
        raw = str(raw).strip()
        if not raw:
            return ""
        raw = os.path.expanduser(raw)
        if not os.path.isabs(raw):
            raw = os.path.join(str(workspace or os.getcwd()), raw)
        return os.path.normpath(raw)
    except Exception:  # noqa: BLE001
        return ""


def inside_workspace(path: str, workspace: Any) -> bool:
    """True when ``path`` (after symlinks) lies inside ``workspace``. A
    symlink that leads out of the workspace is outside. Never raises."""
    try:
        if not path or not workspace:
            return False
        root = os.path.realpath(str(workspace))
        cand = os.path.realpath(path)
        return os.path.commonpath([root, cand]) == root
    except Exception:  # noqa: BLE001
        return False


def _rescue_dirs(workspace: Any) -> list:
    dirs = []
    if workspace:
        dirs.append(os.path.join(str(workspace), RESCUE_DIRNAME))
    try:
        dirs.append(os.path.join(os.path.expanduser("~"), ".echo-jobs", "rescued"))
    except Exception:  # noqa: BLE001
        pass
    try:
        import tempfile
        dirs.append(os.path.join(tempfile.gettempdir(), f"neo-rescued-{os.getuid()}"))
    except Exception:  # noqa: BLE001
        pass
    return dirs


def _write_rescue(d: str, fname: str, data: bytes, *, shared: bool) -> str:
    """Create ``d/fname`` (O_EXCL) without ever following a symlink.

    The hook runs as Neo's service user while an isolated turn's own user can
    write the workspace, so a planted ``.neo-rescued -> <somewhere>`` symlink
    must not steer a privileged write: the directory is
    opened O_NOFOLLOW|O_DIRECTORY, must be OURS and not writable by group or
    others, and the file is created relative to that fd. Inside the workspace
    the modes are 0770/0660 so the workspace's default ACL still grants the
    turn's user read access (an ACL mask follows the create mode); every
    fallback location is 0700/0600. Raises on any failure."""
    dmode, fmode = (0o770, 0o660) if shared else (0o700, 0o600)
    try:
        os.mkdir(d, dmode)
    except FileExistsError:
        pass
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    dfd = os.open(d, flags)
    try:
        st = os.fstat(dfd)
        if st.st_uid != os.geteuid():
            raise PermissionError(f"{d} is not owned by uid {os.geteuid()}")
        if st.st_mode & 0o002 or (not shared and st.st_mode & 0o020):
            raise PermissionError(f"{d} is writable by others")
        fd = os.open(fname, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_NOFOLLOW", 0), fmode, dir_fd=dfd)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
    finally:
        os.close(dfd)
    return os.path.join(d, fname)


def rescue(tool_name: str, tool_input: Any, workspace: Any = None,
           target: str = "") -> tuple:
    """Save a refused write-type call's input VERBATIM. Returns
    ``(path, seq, error)``; ``path`` is None only when every location failed.
    A Write's content goes to ``<utc>-<n>-<basename>`` as raw text; anything
    else (an edit, or a Write with no string content) goes to a ``.json``
    holding ``{"tool", "target", "input", "rescued_at"}``. Files are 0660 in
    the workspace (its ACL grants the turn user), 0600 elsewhere.
    Never raises."""
    seq = 0
    try:
        seq = next(_RESCUE_SEQ)
        ti = tool_input if isinstance(tool_input, dict) else {"raw": tool_input}
        target = target or target_path(tool_name, ti, workspace)
        base = os.path.basename(target) or "untitled"
        base = "".join(c if (c.isalnum() or c in "._-") else "_" for c in base)[:80] or "untitled"
        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        content = ti.get("content") if str(tool_name) in _WRITE_TOOLS else None
        if isinstance(content, str):
            data = content.encode("utf-8", "surrogatepass")
            fname = f"{stamp}-{seq}-{base}"
        else:
            data = json.dumps({"tool": str(tool_name), "target": target, "input": ti,
                               "rescued_at": int(time.time())},
                              indent=2, default=str).encode("utf-8", "surrogatepass")
            fname = f"{stamp}-{seq}-{base}.json"
    except Exception as e:  # noqa: BLE001
        log.exception("foreground budget: rescue prep failed tool=%s", tool_name)
        return None, seq, f"{type(e).__name__}: {e}"
    errors = []
    ws_dir = os.path.join(str(workspace), RESCUE_DIRNAME) if workspace else None
    for d in _rescue_dirs(workspace):
        in_ws = d == ws_dir
        try:
            path = _write_rescue(d, fname, data, shared=in_ws)
            return path, seq, ""
        except Exception as e:  # noqa: BLE001 - try the next location
            errors.append(f"{d}: {type(e).__name__}: {e}")
    log.error("foreground budget: RESCUE FAILED tool=%s target=%s errors=%s",
              tool_name, target, errors)
    return None, seq, "; ".join(errors)[:300]


def launch_name(tool_name: str, tool_input: Any) -> Optional[str]:
    """The job name of a ``neo detach launch <name>`` / ``detach.py launch
    <name>`` Bash call, else None. Never raises."""
    try:
        if str(tool_name or "") not in _BASH_TOOLS:
            return None
        ti = tool_input if isinstance(tool_input, dict) else {}
        segs = _split_command(str(ti.get("command") or "").strip())
        if not segs:
            return None
        a = list(segs[-1])
        if a and _base(a[0]).startswith("python"):
            a = a[1:]
        if len(a) >= 3 and (_base(a[0]) == "neo" or a[0].endswith("tools/neo_cli.py")) \
                and a[1] == "detach":
            a = a[2:]
        elif len(a) >= 2 and (a[0] == "detach.py" or a[0].endswith("tools/detach.py")):
            a = a[1:]
        else:
            return None
        if not a or a[0] != "launch":
            return None
        rest = a[1:]
        i = 0
        while i < len(rest):
            tok = rest[i]
            if tok == "--":
                return None
            if tok in _LAUNCH_VALUE_FLAGS:
                i += 2
                continue
            if tok.startswith("-"):
                i += 1
                continue
            return tok
        return None
    except Exception:  # noqa: BLE001
        return None


class TurnBudget:
    """Foreground-time accounting for ONE conversation, reset per turn.

    Thread-safe: SDK hooks may fire from the SDK's own tasks while the
    session layer resets the turn from another."""

    def __init__(self, *, budget_s: Optional[float] = None,
                 grace: Optional[int] = None,
                 idle_reset_s: Optional[float] = None,
                 clock: Callable[[], float] = time.monotonic,
                 label: str = "",
                 workspace: Any = None,
                 saves: Optional[int] = None) -> None:
        self._budget_override = budget_s
        self._save_override = saves
        self._grace_override = grace
        self._idle_override = idle_reset_s
        self._clock = clock
        self.label = label
        self.workspace = workspace
        self._lock = threading.Lock()
        self._first: Optional[float] = None
        self._last: Optional[float] = None
        self._grace_used = 0
        self._saves_used = 0
        self.refusals = 0
        self._events: list = []      # this turn's refusals (tool/target/rescued)
        self._launches: list = []    # detach job names launched this turn
        self._first_wall: Optional[float] = None  # wall clock of this turn's first call

    # Config is read per call so an operator change lands on the next tool
    # call (settings are cached upstream; reading is cheap).
    def _budget(self) -> float:
        return budget_seconds() if self._budget_override is None else self._budget_override

    def _grace(self) -> int:
        return grace_calls() if self._grace_override is None else self._grace_override

    def _idle(self) -> float:
        return idle_reset_seconds() if self._idle_override is None else self._idle_override

    def _save(self) -> int:
        return save_calls() if self._save_override is None else self._save_override

    def turn_report(self) -> dict:
        """What this turn's limit did: ``{"refusals": int, "events": [{tool,
        target, rescued, error}], "launches": [job names], "budget_s"}``.
        Read it BEFORE :meth:`start_turn` resets it. Never raises."""
        try:
            with self._lock:
                return {"refusals": self.refusals,
                        "events": [dict(e) for e in self._events],
                        "launches": list(self._launches),
                        # Wall clock of the turn's first tool call: scopes the
                        # detach runner's own launch records to THIS turn.
                        "first_at": self._first_wall,
                        "budget_s": self._budget()}
        except Exception:  # noqa: BLE001
            log.exception("foreground budget: turn_report failed label=%s", self.label)
            return {"refusals": 0, "events": [], "launches": [], "budget_s": 0}

    def start_turn(self) -> None:
        """A new turn opened: a fresh budget. Never raises."""
        try:
            with self._lock:
                self._first = None
                self._last = None
                self._grace_used = 0
                self._saves_used = 0
                self.refusals = 0
                self._events = []
                self._launches = []
                self._first_wall = None
        except Exception:  # noqa: BLE001
            log.exception("foreground budget: start_turn failed label=%s", self.label)

    def elapsed(self) -> float:
        with self._lock:
            return 0.0 if self._first is None else self._clock() - self._first

    def check(self, tool_name: str, tool_input: Any) -> Optional[str]:
        """A refusal reason, or None to allow. Never raises: any internal
        error allows the call and logs at ERROR (fail OPEN)."""
        try:
            budget = self._budget()
            if budget <= 0:
                return None
            with self._lock:
                now = self._clock()
                idle = self._idle()
                if (self._last is not None and idle > 0
                        and now - self._last > idle):
                    log.warning("foreground budget: %.0fs without a tool call — "
                                "treating as a new turn label=%s",
                                now - self._last, self.label)
                    self._first = None
                    self._grace_used = 0
                    self._saves_used = 0
                    self.refusals = 0
                    self._events = []
                    self._launches = []
                    self._first_wall = None
                if self._first is None:
                    self._first = now
                    self._first_wall = time.time()
                self._last = now
                elapsed = now - self._first
                # Only a call that IS the hand-off counts as one: a refused
                # `make && neo detach launch x` launched nothing (review).
                launched = (launch_name(tool_name, tool_input)
                            if classify(tool_name, tool_input) == HANDOFF else None)
                if launched and len(self._launches) < _REPORT_MAX:
                    self._launches.append(launched)
                if elapsed < budget:
                    return None
                kind = classify(tool_name, tool_input)
                if kind in (HANDOFF, META, PANE):
                    return None
                grace = self._grace()
                if kind == STATUS and self._grace_used < grace:
                    self._grace_used += 1
                    return None
                name = str(tool_name or "")
                save_tool = name in _SAVE_TOOLS
                target = inside = None
                if save_tool:
                    target = target_path(name, tool_input, self.workspace)
                    inside = inside_workspace(target, self.workspace)
                    saves = self._save()
                    # THE HAND-OFF IS WRITABLE: a script / notes file inside
                    # the workspace, up to the allowance (not notebooks).
                    if (inside and name not in _NOTEBOOK_TOOLS
                            and self._saves_used < saves):
                        self._saves_used += 1
                        log.info("foreground budget: allowing workspace %s past "
                                 "the budget (%d/%d) label=%s", name,
                                 self._saves_used, saves, self.label)
                        return None
                    if name in _NOTEBOOK_TOOLS:
                        why_save = "notebook edits are not allowed past the limit"
                    elif not inside:
                        why_save = (f"the target is outside this turn's workspace "
                                    f"({self.workspace or 'unknown'}); only writes "
                                    "inside it are allowed past the limit")
                    else:
                        why_save = (f"the {saves} workspace write(s) allowed past the "
                                    "limit this turn are used up")
                self.refusals += 1
                n = self.refusals
                grace_left = max(0, grace - self._grace_used)
                saves_left = max(0, self._save() - self._saves_used)
                spent = kind == STATUS
            if n == 1:
                log.warning("foreground budget: REFUSING tool=%s after %.0fs "
                            "(budget %.0fs) label=%s", tool_name, elapsed,
                            budget, self.label)
            else:
                log.info("foreground budget: refused tool=%s (#%d this turn) "
                         "label=%s", tool_name, n, self.label)
            if save_tool:
                # Save FIRST, then refuse: the content must survive the refusal.
                rescued, seq, err = rescue(name, tool_input, self.workspace, target or "")
                self._record(name, target or "", rescued, err, kind=kind)
                _log_refusal(self.workspace, tool_name, elapsed,
                             target=target or "", rescued=rescued or "")
                return save_refusal_text(name, target or "", rescued, why=why_save,
                                         elapsed=elapsed, budget=budget,
                                         error=err, seq=seq)
            self._record(name, "", None, "", kind=kind)
            _log_refusal(self.workspace, tool_name, elapsed)
            return refusal_text(elapsed, budget, grace_left, grace_spent=spent,
                                tool=name, saves_left=saves_left)
        except Exception:  # noqa: BLE001 — fail OPEN, loudly
            log.exception("foreground budget: check failed tool=%s label=%s — "
                          "ALLOWING (fail open)", tool_name, self.label)
            return None


    def _record(self, tool: str, target: str, rescued: Optional[str], error: str,
                *, kind: str = WORK) -> None:
        try:
            with self._lock:
                if len(self._events) < _REPORT_MAX:
                    self._events.append({"tool": tool, "target": target,
                                         "rescued": rescued, "error": error,
                                         "kind": kind})
        except Exception:  # noqa: BLE001
            pass

    def clamp_timeout_s(self, tool_name: str, tool_input: Any) -> Optional[float]:
        """The timeout (seconds) to impose on an ALLOWED Bash call so it ends
        when the budget does, or None to leave it alone. Call it after
        :meth:`check` allowed the call (the clock is running by then).
        Never raises (fail OPEN: None)."""
        try:
            name = str(tool_name or "")
            if name not in _BASH_TOOLS:
                return None
            ti = tool_input if isinstance(tool_input, dict) else {}
            if ti.get("run_in_background") not in (None, False, "", 0, "false"):
                return None  # not foreground (and the detach guard owns it)
            budget = self._budget()
            if budget <= 0:
                return None
            kind = classify(name, ti)
            if kind == HANDOFF:
                return None  # the way out is never cut short
            with self._lock:
                first = self._first
                elapsed = 0.0 if first is None else self._clock() - first
            if kind == PANE:
                # One pane step: at most 45s, always (budget left or not).
                cap = PANE_STEP_MAX_S
            elif first is None:
                return None
            else:
                cap = max(budget - elapsed, clamp_floor_seconds())
            given = _given_timeout_s(name, ti)
            effective = min(given if given is not None else DEFAULT_TOOL_TIMEOUT_S,
                            MAX_TOOL_TIMEOUT_S)
            if effective <= cap:
                return None  # never RAISE a smaller timeout
            cap = float(int(cap)) if cap >= 1 else 1.0
            log.info("foreground budget: clamping tool=%s timeout %.0fs -> %.0fs "
                     "(elapsed %.0fs of %.0fs) label=%s", name, effective, cap,
                     elapsed, budget, self.label)
            return cap
        except Exception:  # noqa: BLE001 — fail OPEN
            log.exception("foreground budget: clamp failed tool=%s label=%s — "
                          "not clamping", tool_name, self.label)
            return None


# One-turn budgets by workspace, so the runner can read the report after the
# turn without threading the object through every layer. Bounded; take()
# removes the entry so a later turn never reads a stale report.
_TURN_BUDGETS: dict = {}
_TURN_BUDGETS_LOCK = threading.Lock()
_TURN_BUDGETS_MAX = 256


def register_turn_budget(workspace: Any, budget: "TurnBudget") -> None:
    try:
        with _TURN_BUDGETS_LOCK:
            if len(_TURN_BUDGETS) >= _TURN_BUDGETS_MAX:
                _TURN_BUDGETS.clear()
            _TURN_BUDGETS[os.path.realpath(str(workspace))] = budget
    except Exception:  # noqa: BLE001
        pass


def take_turn_budget(workspace: Any) -> Optional["TurnBudget"]:
    try:
        with _TURN_BUDGETS_LOCK:
            return _TURN_BUDGETS.pop(os.path.realpath(str(workspace)), None)
    except Exception:  # noqa: BLE001
        return None


def clamped_input(tool_name: str, tool_input: dict, cap_s: float) -> dict:
    """``tool_input`` with its timeout set to ``cap_s`` in the tool's unit."""
    out = dict(tool_input)
    if tool_name == "Bash":
        out["timeout"] = int(cap_s * 1000)
    else:
        out["timeout_sec"] = int(cap_s)
    return out


def looks_timed_out(text: Any) -> bool:
    return "timed out" in str(text or "").lower()


def _log_refusal(workspace: Any, tool_name: str, elapsed: float, *,
                 target: str = "", rescued: str = "") -> None:
    """One line per refusal in <workspace>/.claude/foreground-budget.log:
    ``epoch<TAB>tool<TAB>elapsed[<TAB>target<TAB>rescued]``. Never raises."""
    try:
        if not workspace:
            return
        from pathlib import Path
        d = Path(workspace) / ".claude"
        d.mkdir(parents=True, exist_ok=True)
        extra = ""
        if target or rescued:
            extra = f"\t{target}\t{rescued or 'RESCUE-FAILED'}"
        with open(d / LOG_NAME, "a", encoding="utf-8") as f:
            f.write(f"{int(time.time())}\t{tool_name}\t{int(elapsed)}{extra}\n")
    except Exception:  # noqa: BLE001
        pass


def hook_callback(budget: TurnBudget, clamped: Optional[dict] = None):
    """SDK PreToolUse hook: deny with the refusal; or, for an allowed Bash
    call, return ``updatedInput`` with the timeout clamped to the remaining
    budget (no ``permissionDecision``, so no other guard is bypassed); or {}
    to leave the call alone. ``clamped`` (shared with
    :func:`failure_hook_callback`) records tool_use_id → cap. Every error
    returns {} (fail OPEN)."""
    async def _on_pre_tool_use(input_data: Any, tool_use_id: Any, context: Any) -> dict:
        try:
            data = input_data if isinstance(input_data, dict) else {}
            name = str(data.get("tool_name") or "")
            ti = data.get("tool_input") or {}
            why = budget.check(name, ti)
            if why:
                return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                               "permissionDecision": "deny",
                                               "permissionDecisionReason": why}}
            cap = budget.clamp_timeout_s(name, ti)
            if cap is None or not isinstance(ti, dict):
                return {}
            if clamped is not None:
                tid = tool_use_id or data.get("tool_use_id")
                if tid:
                    if len(clamped) > 256:  # bounded: ids whose call never failed
                        clamped.clear()
                    clamped[str(tid)] = cap
            return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                           "updatedInput": clamped_input(name, ti, cap)}}
        except Exception:  # noqa: BLE001
            log.exception("foreground budget: hook failed — allowing")
            return {}

    return _on_pre_tool_use


def failure_hook_callback(clamped: dict):
    """SDK PostToolUseFailure hook: when a call whose timeout we clamped
    timed out, tell the model it was the foreground limit (the CLI's own
    result only says "Command timed out after Ns"). PreToolUse
    additionalContext does NOT reach the model on CLI 2.1.332; this does.
    Never raises."""
    async def _on_failure(input_data: Any, tool_use_id: Any, context: Any) -> dict:
        try:
            data = input_data if isinstance(input_data, dict) else {}
            tid = str(tool_use_id or data.get("tool_use_id") or "")
            cap = clamped.pop(tid, None)
            if cap is None or not looks_timed_out(data.get("error")):
                return {}
            return {"hookSpecificOutput": {"hookEventName": "PostToolUseFailure",
                                           "additionalContext": clamp_note(cap)}}
        except Exception:  # noqa: BLE001
            log.exception("foreground budget: failure hook failed")
            return {}

    return _on_failure
