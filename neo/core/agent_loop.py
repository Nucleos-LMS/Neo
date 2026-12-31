"""Tool loop for non-Claude providers — the agent around the completion.

A GPT-pinned thread used to receive the
full Neo system prompt — browser runs, owned wrappers, selfmod flow — but
execute as ONE chat-completions call (``providers.run_external``): text in,
text out, no tool loop. A model without tools must not claim to start work it
has no mechanism to perform.

Two fixes live here, and the split matters:

1. HONESTY, always on. An external turn that runs WITHOUT tools gets a scope
   note appended to its system prompt saying exactly that: answer from
   context, emit cards, or say the task needs a Claude model — never claim to
   start background work. Unconditional, because the gap it patches is the
   model's self-image, which is wrong on every tool-less turn.

2. TOOLS, on by default and guard-enforced (``ECHO_EXTERNAL_TOOLS=0`` is the
   kill switch). The turn runs a native function-calling loop with a working set equivalent to
   a Claude turn's: ``bash`` in the task workspace with the turn's own env
   (principal + task number via ``engine._turn_env``, so the owned wrappers
   resolve the right person), plus precision file tools around it. Neo's
   capability layer is bash-reachable — every wrapper recipe in the prompt is
   a ``python - <<'PY'`` heredoc — so one bash tool carries the whole owned
   stack with no per-service adapters.

   PRECISION TOOLS (Neo loop P1 — parity matrix rows 1–3):
   - ``read_file`` pages by LINE (``offset``/``limit``, Claude Code Read
     semantics) instead of a hard 50,000-char cut, and a partial result SAYS
     it is partial and names the offset that continues it.
   - ``edit_file`` is exact old-string → new-string replacement, and
     ``write_file`` over an EXISTING file, both refuse unless this turn
     read_file'd that exact path (and nothing changed it since). A model
     rewriting a 2,000-line file from memory is the data-loss edge this
     closes; every refusal is the tool RESULT with the fix in it, so the
     model adapts instead of dead-ending (same philosophy as guard denials).
   - ``grep`` / ``glob``: structured, deterministic (sorted walk), capped
     search in pure python. Both prune the credential stores from the walk
     and route through the same guard gate as every other tool.

   GUARD PARITY (E4.2 — closes the gap this docstring used to
   document): on Claude turns, ``workspace_guard`` writes deny rules + a
   PreToolUse hook that the Claude runtime enforces. This loop now enforces
   the SAME policy itself: a non-super-admin requester gets tools, but every
   tool call (bash, and every file/search tool) is first evaluated by
   ``guard_rules.evaluate`` — the module the hook is literally composed from,
   so there is one rule source — and a denial comes back as the tool RESULT
   so the model can adapt (file a change request) instead of dead-ending.
   Enforcement is per-call and fails CLOSED: an evaluation error denies that
   call. Super admins run without these text rules. The rules
   are a guardrail; the boundary is the Linux account: every tool call, a
   super admin's too, runs as the requester's own account (turn_user), and a
   turn that cannot have one is refused.

   The POLICY decision (``tool_policy``) fails CLOSED to tool-less: no flag,
   no user, no store, an unknown email, or an unreadable users table all mean
   NO tools at all — a requester whose role cannot be established gets the
   honesty note, not a guarded loop.

Transport reuses ``providers``' spec + key resolution — same
OpenAI-compatible endpoints, same BYOK precedence. Steps STREAM (SSE, P1):
text is released into ``stream_drain.TurnAccumulator`` one paragraph block at
a time while the model writes — the same unit the Claude path emits, so
delivery downstream is identical — and any stream failure re-runs that step
as the blocking POST (``ECHO_EXTERNAL_STREAM=0`` forces blocking everywhere).
"""
from __future__ import annotations

import json
import logging
import os
from neo.core import safe_files
from neo.core.config import setting
import re
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable, Optional
from neo.core.branding import assistant_name as _brand

log = logging.getLogger("agent_loop")

# Appended to the system prompt of every TOOL-LESS external turn. Without
# this text the model inherits a prompt written for an agent
# and role-plays one.
NO_TOOLS_NOTE = """

=== EXECUTION SCOPE — READ BEFORE PROMISING ANYTHING ===
This turn runs as a SINGLE completion with NO TOOLS: no shell, no browser,
no file access, no wrappers, no background processes. Capabilities described
above as tool recipes (Bash snippets, browser runs, API wrappers) are NOT
available on this execution path. Therefore:
1. NEVER say you are "starting", "working on", or "running" anything — when
   this reply ends, nothing continues. There is no background work.
2. Answer from the conversation context you have, and/or emit DRAFT_CARD /
   CONNECT_CARD markers (those ARE parsed and rendered from your text).
3. If the ask genuinely needs tools (reading mail/calendars, running code,
   browsing, measuring, editing files), say plainly that this thread is
   pinned to a model without tool access yet, and that the requester should
   run it on a Claude-backed thread or switch this thread's model.
"""

# Appended when the loop IS armed, so the model knows its real working set
# (which is narrower than the Claude runtime the main prompt describes).
TOOLS_NOTE = """

=== EXECUTION SCOPE — NATIVE TOOLS ACTIVE ===
You have exactly six tools this turn — the names below, not the Claude
runtime's (there is no Read/Edit/Agent/ToolSearch here):
- bash: runs in the task workspace with this turn's env — the owned wrapper
  recipes above work verbatim.
- read_file: reads a text file by line; long files come back in pages
  (offset/limit) and a partial page says how to get the rest.
- edit_file: exact old_string → new_string replacement. Prefer it to
  rewriting a file.
- write_file: creates a file, or overwrites one.
- grep: regex search over file contents; glob: find files by name pattern.
edit_file, and write_file on a file that already exists, are refused unless
you read_file'd that exact path earlier in this turn — read first, then edit.
SPEED — every step is a full model round trip (seconds each): when calls do
not depend on each other's output, make them ALL in the same response (they
run in that one step). Call a tool or file you were pointed at directly;
don't spend a step listing, --help-ing or cat-ing it first.
No claude.ai MCP connectors exist on this path —
use the owned Bash wrappers instead. Work stops when you stop calling tools:
there is no background process, so finish the work before your final answer,
and never claim progress you did not make with a tool call in this turn.
"""

# Appended (after TOOLS_NOTE) when the loop is armed for a NON-super-admin:
# the model must know the guard exists before its first blocked call, the
# same lesson as workspace_guard.GUARD_PREAMBLE.
from neo.core.paths import render_paths as _render_paths  # noqa: E402

GUARDED_TOOLS_NOTE = _render_paths("""
Your tools run under the self-mod guard: mutations aimed at Neo's own code
(<<REPO>> and any worktree of it), the deployed app, nginx/systemd
config, or credential stores are BLOCKED per call, and the block message says
what to do instead (file a change request). Work inside THIS task's workspace
— and read-only use of Neo's repo and tools — passes normally.
""")

# Appended (after TOOLS_NOTE) only when the in-turn fold is armed
# (ECHO_CONTEXT_COMPACT). Universal — every model gets the same words; the
# mechanism half is the fold marker naming the call to re-run. Without it,
# eval case 7 lost 4/8 folded facts on gpt-5.4 and nemotron:
# they answered from what was left instead of re-reading.
COMPACTION_NOTE = """
Older tool outputs in this turn may be ELIDED to fit the context budget; the
elision marker names the exact call it replaced. Your own messages are never
elided. So: when a tool result holds a fact you will need for the final
answer, restate that fact briefly in your message text before moving on — or
re-run the named call before quoting from it. Never fill in an elided result
from memory or leave a requested item out because its output was elided.
"""

# FOLD-AWARE FINISH — the enforcement half. The note above alone did not
# move gpt-5.4 (it never writes between calls, so it had nothing to restate,
# and answered 4/8 from what was left). A per-step tail notice was tried and
# REJECTED: it made gpt re-read mid-chain, the re-reads folded again, and it
# then FABRICATED codes. What works is asking at the one moment it matters:
# when the model tries to FINISH while some elided call was never re-run, its
# draft is held (that step runs blocking, so nothing was streamed) and it is
# asked ONCE to re-run those calls together — one step, which the fold's
# protected window keeps whole — then answer. Every model, same words.
ELIDED_NOTICE = (
    "[system check before your reply is delivered] The outputs of these "
    "calls were elided from your context to save space, so you could not see "
    "them while writing that draft:\n{calls}\nIf your reply depends on anything "
    "from them, re-run them now — all together, in one step — then write the "
    "complete reply. If it does not, send the same reply again. Never fill in "
    "an elided output from memory or silently leave requested items out.")


def _pending_elided(messages: list[dict]) -> list[str]:
    try:
        return _context_compact().pending_elided_calls(messages)
    except Exception:  # noqa: BLE001 — a notice never kills a turn
        return []


TOOLS_SCHEMA: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "bash",
            "description": (
                "Run a shell command in the task workspace. Use it for the "
                "owned wrapper recipes (python heredocs), file inspection, "
                "and any real work. Output is stdout+stderr, truncated."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout_sec": {
                        "type": "integer",
                        "description": "Seconds before the command is killed (default 120, max 600).",
                    },
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read a text file (path relative to the workspace, or "
                "absolute). Returns up to 2000 lines from the start by "
                "default; for long files pass offset/limit to page. A "
                "partial result ends with a note giving the offset that "
                "continues it. Reading a file is required before edit_file "
                "or overwriting it with write_file."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "offset": {
                        "type": "integer",
                        "description": "1-based line number to start reading from (default 1).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Number of lines to read (default and max 2000).",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": (
                "Replace an exact string in a file. old_string must match "
                "the file's text exactly (whitespace and indentation "
                "included) and be unique in the file unless replace_all is "
                "true. You must read_file this path earlier in the turn."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "old_string": {"type": "string", "description": "Exact text to replace."},
                    "new_string": {"type": "string", "description": "Replacement text (must differ)."},
                    "replace_all": {
                        "type": "boolean",
                        "description": "Replace every occurrence (default false).",
                    },
                },
                "required": ["path", "old_string", "new_string"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": (
                "Write a text file (path relative to the workspace, or "
                "absolute). Creates it, or overwrites it entirely — "
                "overwriting an existing file requires having read_file'd "
                "it this turn; prefer edit_file for changes."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep",
            "description": (
                "Search file contents with a regular expression (Python re "
                "syntax). Returns path:line: text matches, sorted by path, "
                "capped. Searches the workspace unless path is given."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string", "description": "Regex to search for."},
                    "path": {
                        "type": "string",
                        "description": "File or directory to search (default: the workspace).",
                    },
                    "glob": {
                        "type": "string",
                        "description": "Only search files whose name matches this glob, e.g. '*.py'.",
                    },
                    "ignore_case": {"type": "boolean", "description": "Case-insensitive match."},
                    "context": {
                        "type": "integer",
                        "description": "Lines of context around each match (default 0, max 10).",
                    },
                    "files_only": {
                        "type": "boolean",
                        "description": "Return only the paths of matching files.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum matches (or files) to return (default 100, max 500).",
                    },
                },
                "required": ["pattern"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "glob",
            "description": (
                "Find files by path pattern relative to path (default: the "
                "workspace). '*' stays within one directory; use '**/' to "
                "recurse, e.g. '**/*.py'. Returns paths sorted, capped."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {"type": "string"},
                    "path": {
                        "type": "string",
                        "description": "Directory to search from (default: the workspace).",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum paths to return (default 200, max 1000).",
                    },
                },
                "required": ["pattern"],
            },
        },
    },
]

# Credential stores no tool on any path should hand to a model verbatim.
# Defence-in-depth for the read/search tools (read_file, grep, glob) — bash
# parity with a super-admin Claude turn is policy-enforced, not
# mechanism-enforced, on both paths alike.
def _deny_read_prefixes() -> tuple:
    try:
        from neo.core.paths import protected_cred_roots
        roots = tuple(protected_cred_roots())
    except Exception:  # noqa: BLE001
        roots = ()
    try:
        from neo.core.paths import home_spellings
        homes = tuple(h + "/.claude" for h in home_spellings())
    except Exception:  # noqa: BLE001
        homes = ()
    root_home = os.path.expanduser("~root")
    root_claude = (root_home.rstrip("/") + "/.claude",) if root_home.startswith("/") else ()
    return tuple(dict.fromkeys(roots + root_claude + homes))


_DENY_READ_PREFIXES = _deny_read_prefixes()

_BASH_OUTPUT_CAP = 30_000
# read_file pages: Claude Code's Read shape — 2000 lines per call, long lines
# clipped — plus a char budget per page so one call can never flood the
# context. Whichever bound bites first ends the page, at a line boundary,
# and the page then says where to continue.
_READ_DEFAULT_LINES = 2000
_READ_LINE_CAP = 2000
_READ_PAGE_CHARS = 50_000
# grep / glob: deterministic, capped.
_SEARCH_OUTPUT_CAP = 30_000
_GREP_DEFAULT_RESULTS = 100
_GREP_MAX_RESULTS = 500
_GREP_MAX_CONTEXT = 10
_GLOB_DEFAULT_RESULTS = 200
_GLOB_MAX_RESULTS = 1000
_SEARCH_MAX_FILES = 20_000          # files visited per call
_SEARCH_MAX_FILE_BYTES = 2_000_000  # larger files are skipped by grep
_SEARCH_TIME_BUDGET = 20.0          # seconds per call
_SEARCH_SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv",
                               "venv", ".mypy_cache", ".pytest_cache"})


def _max_steps() -> int:
    """0 (the default) = NO step cap: the wall-clock deadline is the turn's
    real runaway bound, and it already counts across restarts. The cap used
    to default to 30 and ended interactive turns mid-work with a "say
    'continue'" message when the turn should simply have carried on.
    ``ECHO_EXTERNAL_MAX_STEPS=<n>`` remains as an explicit ops kill-valve."""
    try:
        return max(0, int(setting("EXTERNAL_MAX_STEPS", "0")))
    except ValueError:
        return 0


def _context_compact():
    """The F4 compaction module, imported lazily so this module keeps loading
    on a tree where it is absent (and so tests can monkeypatch the seam)."""
    try:
        from . import context_compact
    except ImportError:  # pragma: no cover — bare-module fallback
        import context_compact  # type: ignore
    return context_compact


# tool_policy verdicts. OPEN = super admin, tools unguarded (as on their
# Claude turns); GUARDED = known non-super-admin, tools with guard_rules
# evaluated on every call; None = no tools (the one-shot honesty path).
OPEN = "open"
GUARDED = "guarded"


def tool_policy(user: str | None, store: Any) -> Optional[str]:
    """How this external turn's tools run: OPEN, GUARDED, or None.

    Tools are ON BY DEFAULT (``ECHO_EXTERNAL_TOOLS=0`` is the kill switch):
    since the cutover the loop IS the default runtime, and a
    per-unit opt-in flag meant any worker spawned outside neo-sessions —
    the web app reaper's respawns, the Slack service — silently ran its turn
    TOOL-LESS (a respawned worker answered as
    a one-shot with no shell). Beyond the switch the verdict is the
    requester's role. Any doubt — no user, no store, an email the users
    table doesn't know, an unreadable store, an import failure — is None
    (tool-less), NOT a guarded loop: enforcement needs a policy to enforce,
    and a requester with no establishable role has none."""
    if setting("EXTERNAL_TOOLS", "1").strip().lower() in (
            "0", "false", "no", "off"):
        return None
    if not user or store is None:
        return None
    try:
        from neo.core.workspace_guard import SUPER_ADMIN_ROLES, requester_role
        role = requester_role(user, store)
    except Exception:  # noqa: BLE001 — fail closed
        return None
    if role is None:
        return None
    if role not in SUPER_ADMIN_ROLES:
        return GUARDED
    # allow_neo_mods off: a super admin's external turn is guarded too, the
    # same rule ensure_workspace_guard applies to Claude turns.
    try:
        from neo.core.workspace_guard import mods_allowed
        return OPEN if mods_allowed(store) else GUARDED
    except Exception:  # noqa: BLE001
        return GUARDED


def tools_enabled(user: str | None, store: Any) -> bool:
    """Back-compat boolean over :func:`tool_policy` (callers that only need
    armed-or-not). Fails closed with it."""
    return tool_policy(user, store) is not None


def _post_chat(spec: dict, key: str, payload: dict, timeout_sec: int) -> dict:
    """One non-streaming chat-completions POST. Module-level so tests inject a
    fake transport; raises urllib errors upward for the caller to classify.

    A spec with ``"dialect": "anthropic_messages"`` goes to the native
    Messages API instead (prompt caching — see neo/core/anthropic_messages)."""
    from neo.core import anthropic_messages as _am
    if _am.applies(spec):
        return _am.post(spec, key, payload, timeout_sec)
    req = urllib.request.Request(
        spec["base"].rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={
            **_auth_headers(spec, key),
            "Content-Type": "application/json",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


# The blocking transport as shipped. Streaming rides ONLY this one: when a
# caller (a test fake, a future proxy) has substituted ``_post_chat``, that
# substitute is the authority for the step and the SSE path must not bypass
# it — otherwise every mocked-provider test would quietly hit the network.
_STOCK_POST_CHAT = _post_chat


# --- step streaming (P1, parity-matrix row 4) --------------------------------
# A blocking step shows the user NOTHING for the full generation time. The
# step is streamed instead (``"stream": true`` — every OpenAI-compatible
# endpoint in providers.PROVIDERS supports it): text deltas are released into
# the TurnAccumulator as PARAGRAPH blocks while the model is still writing,
# tool-call fragments are reassembled by index, and the step returns the SAME
# response shape the blocking POST does, so the loop below is unchanged. Any
# setup / parse / disconnect failure rolls that step's text back out of the
# accumulator and re-runs the step blocking. ECHO_EXTERNAL_STREAM=0 is the
# kill switch (blocking everywhere); the loop itself stays behind
# ECHO_EXTERNAL_TOOLS — this is not a default flip of the loop.

class StreamIncomplete(Exception):
    """The SSE stream ended or broke before the step finished."""


def _stream_enabled() -> bool:
    return setting("EXTERNAL_STREAM", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _open_stream(spec: dict, key: str, payload: dict, timeout_sec: int):
    """Open one streaming chat-completions request; returns the response (an
    iterable of raw byte lines, usable as a context manager). Module-level so
    tests inject a fake SSE body."""
    req = urllib.request.Request(
        spec["base"].rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={
            **_auth_headers(spec, key),
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
        },
        method="POST",
    )
    return urllib.request.urlopen(req, timeout=timeout_sec)


def _sse_data(lines) -> Any:
    """Yield each SSE event's ``data`` payload (str), stdlib only. Per the SSE
    framing an event's ``data:`` lines join with newlines and a blank line
    dispatches it; comments (``:``) and other fields are ignored. A trailing
    event without its blank line is still dispatched at EOF."""
    buf: list[str] = []
    for raw in lines:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        line = line.rstrip("\r\n")
        if not line:
            if buf:
                yield "\n".join(buf)
                buf = []
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            v = line[5:]
            buf.append(v[1:] if v.startswith(" ") else v)
    if buf:
        yield "\n".join(buf)


def _merge_tool_delta(slots: dict, order: list, frag: dict) -> None:
    """Fold one streamed tool_calls fragment into ``slots`` (index → call).

    OpenAI streams a call as fragments sharing an ``index``: the first carries
    id/type/name, later ones carry slices of ``arguments`` to CONCATENATE.
    Providers that omit ``index`` are keyed by id (a new id is a new call; an
    id-less fragment continues the latest call)."""
    idx = frag.get("index")
    fid = frag.get("id")
    if idx is None:
        known = [i for i in order if fid and slots[i]["id"] == fid]
        if known:
            idx = known[0]
        elif fid or not order:
            idx = (max(order) + 1) if order else 0
        else:
            idx = order[-1]
    slot = slots.get(idx)
    if slot is None:
        slot = {"id": "", "type": "function",
                "function": {"name": "", "arguments": ""}}
        slots[idx] = slot
        order.append(idx)
    if fid and not slot["id"]:
        slot["id"] = fid
    if frag.get("type"):
        slot["type"] = frag["type"]
    # Provider-specific per-call fields ride along verbatim (Gemini's
    # ``extra_content.google.thought_signature`` must be echoed back on the
    # next request; the blocking path always kept it, the streamed one
    # dropped it until recently).
    for k, v in frag.items():
        if k not in ("index", "id", "type", "function") and v not in (None, "", {}):
            slot[k] = v
    fn = frag.get("function") or {}
    name = fn.get("name")
    if name and name != slot["function"]["name"]:
        slot["function"]["name"] += name  # whole-name repeats are not re-added
    if fn.get("arguments"):
        slot["function"]["arguments"] += fn["arguments"]


def _stream_chat(spec: dict, key: str, payload: dict, timeout_sec: int,
                 on_text: Callable[[str], None],
                 on_frame: Optional[Callable[[], None]] = None) -> dict:
    """One STREAMED step. Calls ``on_text`` with every content delta as it
    arrives and returns a body shaped exactly like the blocking response
    (``{"choices": [{"message": {...}, "finish_reason": …}]}``). Raises on any
    failure — HTTP error, malformed frame, an in-stream error object, or a
    stream that ends without ``[DONE]`` or a finish_reason — and the caller
    falls back to the blocking POST."""
    from neo.core import anthropic_messages as _am
    if _am.applies(spec):
        return _am.stream(spec, key, payload, timeout_sec, on_text,
                          on_frame=on_frame)
    from neo.core import providers as _p  # noqa: WPS433 — lazy: peers import us
    body = dict(payload)
    body["stream"] = True
    # Ask for the final usage chunk (OpenAI sends none on a stream unless
    # asked) — without it every streamed step ledgered UNPRICED. A provider
    # that rejects the field is remembered and this step retries without.
    body = _p.stream_body(spec, body)
    text: list[str] = []
    slots: dict = {}
    order: list = []
    finish = None
    done = False
    usage = None
    try:
        resp_cm = _open_stream(spec, key, body, timeout_sec)
    except urllib.error.HTTPError as he:
        detail = ""
        try:
            detail = he.read().decode("utf-8", "replace")[:600]
        except Exception:  # noqa: BLE001
            pass
        if not _p.stream_usage_rejected(spec, body, he.code, detail):
            raise
        body.pop("stream_options", None)
        resp_cm = _open_stream(spec, key, body, timeout_sec)
    with resp_cm as resp:
        for data in _sse_data(resp):
            if data.strip() == "[DONE]":
                done = True
                break
            evt = json.loads(data)  # a malformed frame raises → fallback
            if not isinstance(evt, dict):
                raise StreamIncomplete(f"non-object SSE frame: {data[:80]!r}")
            if evt.get("error"):
                raise StreamIncomplete(f"in-stream error: {str(evt['error'])[:200]}")
            if isinstance(evt.get("usage"), dict):
                usage = evt["usage"]
            for choice in evt.get("choices") or []:
                if choice.get("index", 0) not in (0, None):
                    continue
                delta = choice.get("delta") or {}
                chunk = delta.get("content")
                if on_frame is not None and (chunk or delta.get("tool_calls")):
                    on_frame()
                if chunk:
                    text.append(chunk)
                    on_text(chunk)
                for frag in delta.get("tool_calls") or []:
                    _merge_tool_delta(slots, order, frag)
                if choice.get("finish_reason"):
                    finish = choice["finish_reason"]
    if not done and finish is None:
        raise StreamIncomplete("stream ended before [DONE] / finish_reason")
    msg: dict = {"role": "assistant", "content": "".join(text) or None}
    calls = [slots[i] for i in sorted(order)]
    if calls:
        msg["tool_calls"] = calls
    out = {"choices": [{"message": msg, "finish_reason": finish}]}
    if usage is not None:
        out["usage"] = usage
    return out


def _open_marker(block: str) -> bool:
    """True when ``block`` opens a held marker ([DRAFT_CARD … etc.) whose
    bracket has not closed yet — splitting there would stream the marker's
    tail out as a plain beat, away from the pipeline that parses it."""
    from neo.core.stream_drain import HOLD_MARKERS
    for m in HOLD_MARKERS:
        at = block.rfind(m)
        if at >= 0 and block.count("[", at) > block.count("]", at):
            return True
    return False


class _BlockStreamer:
    """Token deltas in, accumulator BLOCKS out (one paragraph at a time).

    TurnAccumulator.add_text posts every call as its own chat message — it is
    fed one text BLOCK per call on the Claude path. Deltas are tokens, so they
    are buffered and released at each paragraph break (the providers.
    run_external lesson: feeding raw deltas posted 89 messages for one
    two-paragraph answer). The paragraphs rejoin with the accumulator's own
    "\\n\\n", so the turn's final text matches the blocking path's."""

    def __init__(self, acc: Any) -> None:
        self.acc = acc
        self.pending = ""
        self._mark = (len(acc.parts), len(acc.held))

    def feed(self, chunk: str) -> None:
        self.pending += chunk
        start = 0
        while True:
            i = self.pending.find("\n\n", start)
            if i < 0:
                return
            block = self.pending[:i]
            if _open_marker(block):
                start = i + 2  # keep the open marker whole; look further on
                continue
            self.acc.add_text(block)
            self.pending = self.pending[i + 2:]
            start = 0

    def flush(self) -> None:
        if self.pending.strip():
            self.acc.add_text(self.pending)
        self.pending = ""

    def rollback(self) -> int:
        """Drop this step's blocks from the accumulator (the step re-runs
        blocking). Returns how many had already POSTED as beats — those are
        on screen and cannot be recalled, which the caller logs."""
        n_parts, n_held = self._mark
        added = self.acc.parts[n_parts:]
        kept = self.acc.held[n_held:]
        del self.acc.parts[n_parts:]
        del self.acc.held[n_held:]
        self.pending = ""
        return max(0, len(added) - len(kept))


def _auth_headers(spec: dict, cred: Any) -> dict:
    """The request's auth headers from the router's credential (a Decision
    for Anthropic). Lazy import: providers imports this module's peers."""
    from neo.core import providers as _p  # noqa: WPS433
    return _p.auth_headers(spec, cred)


def _ledger_step(spec: dict, cred: Any, payload: dict, t0: float, *,
                 data: Optional[dict] = None, exc: Optional[BaseException] = None,
                 task_number: Optional[int] = None,
                 purpose: str = "neo_loop_step") -> None:
    """ONE ledger row per model SUBMISSION, on EVERY provider (a streamed
    attempt and its blocking fallback are two submissions, two rows).
    Claude rows go under the turn Decision's attempt id + a per-submission
    suffix, its payer and reason; other providers' rows carry the turn's
    payer (org, or ``byok:<email>`` for a member's own key). A submission
    that raised is ledgered UNPRICED unless it was a 4xx rejection (nothing
    generated); a response without usage is unpriced, never $0. The priced
    amount joins the task total in the same transaction, and the turn
    counts once (providers.turn_spend). Never raises.

    Previously, this returned early for every non-Anthropic spec while
    runner.py marked the result ``spend_ledgered`` — so a Gemini/GPT thread
    wrote no rows and its task cost stayed $0.00 / 0 turns."""
    try:
        import uuid
        from neo.core import providers as _p  # noqa: WPS433
        from neo.core import spawn_options  # noqa: WPS433
        if exc is not None:
            status = getattr(exc, "code", None) or getattr(exc, "status_code", None)
            if isinstance(status, int) and 400 <= status < 500:
                return
        dec = cred if isinstance(cred, spawn_options.Decision) else None
        usage = (data or {}).get("usage") if exc is None else None
        _p.ledger_call(
            spec, cred, model=str(payload.get("model") or ""), usage=usage,
            ms=int((time.monotonic() - t0) * 1000), task_number=task_number,
            purpose=purpose, engine="neo_loop",
            attempt_id=(f"{dec.attempt_id}:{uuid.uuid4().hex[:12]}" if dec else None))
    except Exception:  # noqa: BLE001
        log.warning("loop step not ledgered", exc_info=True)


def _chat_step(spec: dict, key: Any, payload: dict, timeout_sec: int,
               acc: Any, *, deadline: float, label: str = "",
               allow_stream: bool = True,
               clock: Any = None,
               task_number: Optional[int] = None) -> tuple[dict, bool]:
    """Run one step: streamed when enabled, else (or on ANY stream failure)
    the blocking POST. Returns ``(response, streamed)`` — ``streamed`` True
    means the step's text is ALREADY in ``acc`` and must not be added again.
    Blocking errors propagate exactly as before (the caller classifies).
    Every submission is ledgered (_ledger_step), the failed stream too.

    ``clock`` (a TurnClock) is stamped with the step's model time, its usage
    and the turn's first model token."""
    t0 = time.monotonic()
    try:
        data, streamed = _chat_step_inner(
            spec, key, payload, timeout_sec, acc, deadline=deadline,
            label=label, allow_stream=allow_stream, clock=clock,
            task_number=task_number)
    finally:
        if clock is not None:
            clock.add_model((time.monotonic() - t0) * 1000)
    if clock is not None:
        clock.mark("first_token")  # a blocking step's first byte is its end
        clock.add_usage((data or {}).get("usage"))
    return data, streamed


def _chat_step_inner(spec: dict, key: Any, payload: dict, timeout_sec: int,
                     acc: Any, *, deadline: float, label: str = "",
                     allow_stream: bool = True,
                     clock: Any = None,
                     task_number: Optional[int] = None) -> tuple[dict, bool]:
    if allow_stream and _stream_enabled() and _post_chat is _STOCK_POST_CHAT:
        streamer = _BlockStreamer(acc)
        on_frame = (lambda: clock.mark("first_token")) if clock is not None else None
        ts = time.monotonic()
        try:
            data = _stream_chat(spec, key, payload, timeout_sec, streamer.feed,
                                on_frame=on_frame)
        except Exception as e:  # noqa: BLE001 — every stream failure falls back
            _ledger_step(spec, key, payload, ts, exc=e, task_number=task_number)
            posted = streamer.rollback()
            log.warning(
                "step stream failed %s err=%s: %s — falling back to blocking "
                "for this step (beats already posted: %d)",
                label, type(e).__name__, str(e)[:200], posted)
            timeout_sec = max(1, min(int(deadline - time.time()), 300))
        else:
            _ledger_step(spec, key, payload, ts, data=data, task_number=task_number)
            streamer.flush()
            return data, True
    tp = time.monotonic()
    try:
        data = _post_chat(spec, key, payload, timeout_sec)
    except BaseException as e:
        _ledger_step(spec, key, payload, tp, exc=e, task_number=task_number)
        raise
    _ledger_step(spec, key, payload, tp, data=data, task_number=task_number)
    return data, False


# Claude credentials never reach a non-Claude turn's TOOL env:
# the model call carries its own key (providers.credential), so bash has
# no use for one, and when the org pays the router writes the real org key
# into ANTHROPIC_API_KEY. Blank, not popped: a script that loads a .env with
# python-dotenv skips a name already present, so "" also stops a re-read.
# The names come from the router (spawn_options.CREDENTIAL_ENV_NAMES): no
# module outside it names a Claude credential variable itself.


def _turn_env(user: str | None, store: Any, task_number: Optional[int],
              workspace: Optional[Path] = None) -> dict:
    """The env this turn's tool calls (bash) run with: the same builder a
    Claude turn uses (principal + task number + NEO_TURN_TOKEN, the turn-env
    allowlist for a member, signing secrets withheld for everyone), with
    every Claude credential blanked.

    When the router refuses (no seat, no org key) the env is STILL built by
    engine._turn_env, over a credential-free base: tool
    shells never receive server secrets or provider keys, and always carry
    the turn token. If the engine cannot be used at all, the fallback
    is the scrubbed, credential-free env with a best-effort principal stamp
    — never os.environ as is."""
    from neo.core import spawn_options
    try:
        from neo.core import engine
        env = engine._turn_env(requester=user, store=store, task_number=task_number,
                               workspace=workspace, refused_ok=True)
    except Exception:  # noqa: BLE001
        log.warning("turn env builder failed; using the scrubbed fallback",
                    exc_info=True)
        env = spawn_options.credential_free_env(os.environ)
        env = spawn_options.withhold_signing_secrets(env)
        env, _ = spawn_options.scrub_turn_env(env)
        try:
            from neo.core import turn_principal as _tp
            if task_number:
                env[_tp.ENV] = env[_tp.LEGACY_ENV] = _tp.mint(
                    int(task_number), (user or "").strip().lower() or None)
        except Exception:  # noqa: BLE001 — no token beats a wrong one
            pass
    env = dict(env)
    for name in spawn_options.CREDENTIAL_ENV_NAMES:
        env[name] = ""
    return env


def _exec_bash(args: dict, workspace: Path, env: dict) -> str:
    command = str(args.get("command") or "")
    if not command.strip():
        return "error: empty command"
    try:
        timeout = min(600, max(1, int(args.get("timeout_sec") or 120)))
    except (TypeError, ValueError):
        timeout = 120
    try:
        proc = subprocess.run(
            ["bash", "-lc", command], cwd=str(workspace), env=env,
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return f"error: command timed out after {timeout}s"
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"
    out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
    if len(out) > _BASH_OUTPUT_CAP:
        out = out[:_BASH_OUTPUT_CAP] + f"\n…[truncated at {_BASH_OUTPUT_CAP} chars]"
    return f"exit={proc.returncode}\n{out}"


def _resolve(path_str: str, workspace: Path) -> Path:
    p = Path(path_str)
    return p if p.is_absolute() else workspace / p


def _denied_read(path: Path) -> bool:
    """True when ``path`` resolves into a credential store. The read_file
    check verbatim (prefix match on the realpath), shared by grep/glob."""
    real = str(path.resolve())
    raw = str(path)
    # Configured roots, re-read per call so a Settings change applies at once.
    prefixes = _DENY_READ_PREFIXES + tuple(
        r for r in _deny_read_prefixes() if r not in _DENY_READ_PREFIXES)
    if any(real.startswith(pre) or raw.startswith(pre) for pre in prefixes):
        return True
    # Fail CLOSED on an unconfigured install: the conventional layout (a
    # ``credentials`` directory segment) and the well-known secret files are
    # refused even when no creds dir is configured -- the guard's own shapes.
    try:
        from neo.core import guard_rules as _gr
        return any(_gr.CRED_SEGMENT.search(x) or _gr.SECRETS.search(x)
                   for x in (real, raw))
    except Exception:  # noqa: BLE001 - lookup failure: refuse rather than leak
        return "credentials" in real or "credentials" in raw


_CRED_REFUSAL = "error: that path holds credentials and is refused on every surface"


def _truthy(v: Any) -> bool:
    """A JSON boolean, tolerating models that send "true"/"false" strings."""
    if isinstance(v, str):
        return v.strip().lower() in ("true", "1", "yes")
    return bool(v)


def _int_arg(args: dict, key: str, default: int, lo: int, hi: int) -> int:
    try:
        v = args.get(key)
        n = default if v is None or v == "" else int(v)
    except (TypeError, ValueError):
        n = default
    return min(hi, max(lo, n))


def _mtime(path: Path) -> Optional[int]:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _note_read(state: Optional[dict], path: Path) -> None:
    """Record that this turn has seen ``path``'s current contents."""
    if state is not None:
        state.setdefault("reads", {})[os.path.realpath(path)] = _mtime(path)


def _read_first_refusal(state: Optional[dict], path: Path, tool: str) -> Optional[str]:
    """The read-before-mutate rule (Claude Code's Edit/Write guard): None when
    this turn read_file'd ``path`` and nothing changed it since, else the
    refusal — phrased as the next step, because the model must adapt."""
    reads = (state or {}).get("reads") or {}
    real = os.path.realpath(path)
    if real not in reads:
        return (f"error: {tool} refused — you have not read {path} in this "
                f"turn. Call read_file on that path first, then retry the "
                f"{tool} with text copied from what you read.")
    if reads[real] != _mtime(path):
        return (f"error: {tool} refused — {path} changed after you read it "
                f"(another tool call or process wrote it). Call read_file on "
                f"it again, then retry.")
    return None


def _exec_read(args: dict, workspace: Path, state: Optional[dict] = None) -> str:
    path = _resolve(str(args.get("path") or ""), workspace)
    if _denied_read(path):
        return _CRED_REFUSAL
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"
    lines = text.splitlines(keepends=True)
    total = len(lines)
    if total == 0:
        _note_read(state, path)
        return "[file is empty]"
    start = _int_arg(args, "offset", 1, 1, 10**9)
    limit = _int_arg(args, "limit", _READ_DEFAULT_LINES, 1, _READ_DEFAULT_LINES)
    if start > total:
        return (f"error: offset {start} is past the end of {path} "
                f"({total} lines). Use an offset between 1 and {total}.")
    out: list[str] = []
    chars = 0
    clipped = 0
    end = start - 1
    for i in range(start - 1, min(total, start - 1 + limit)):
        line = lines[i]
        body = line.rstrip("\r\n")
        if len(body) > _READ_LINE_CAP:
            line = body[:_READ_LINE_CAP] + "…[line clipped]" + line[len(body):]
            clipped += 1
        if out and chars + len(line) > _READ_PAGE_CHARS:
            break  # char budget: end the page at a line boundary
        out.append(line)
        chars += len(line)
        end = i + 1
    _note_read(state, path)
    page = "".join(out)
    if start == 1 and end == total and not clipped:
        return page  # the whole file, verbatim
    notes = []
    if end < total:
        notes.append(f"partial: showing lines {start}-{end} of {total}. "
                     f"Call read_file with offset={end + 1} to continue.")
    elif start > 1:
        notes.append(f"showing lines {start}-{end} of {total} (end of file).")
    if clipped:
        notes.append(f"{clipped} line(s) longer than {_READ_LINE_CAP} chars "
                     f"were clipped; use bash (e.g. sed -n / cut) to see "
                     f"them whole.")
    if not page.endswith("\n"):
        page += "\n"
    return page + "…[" + " ".join(notes) + "]"


def _exec_write(args: dict, workspace: Path, state: Optional[dict] = None) -> str:
    path = _resolve(str(args.get("path") or ""), workspace)
    if path.exists() and not path.is_dir():
        refusal = _read_first_refusal(state, path, "write_file")
        if refusal is not None:
            return (refusal + " (Creating a NEW file needs no read; "
                    "overwriting an existing one does. Prefer edit_file "
                    "for changes.)")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(str(args.get("content") or ""), encoding="utf-8")
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"
    _note_read(state, path)  # the model knows exactly what is there now
    return f"wrote {path}"


def _line_of(text: str, idx: int) -> int:
    return text.count("\n", 0, idx) + 1


def _exec_edit(args: dict, workspace: Path, state: Optional[dict] = None) -> str:
    path = _resolve(str(args.get("path") or ""), workspace)
    old = args.get("old_string")
    new = args.get("new_string")
    if not isinstance(old, str) or not isinstance(new, str):
        return "error: edit_file needs old_string and new_string as strings."
    if not path.exists():
        return (f"error: {path} does not exist. edit_file changes an existing "
                f"file; use write_file to create a new one.")
    if path.is_dir():
        return f"error: {path} is a directory, not a file."
    if old == "":
        return ("error: old_string is empty. Copy the exact text to replace "
                "from read_file output (use write_file to create a file).")
    if old == new:
        return "error: old_string and new_string are identical — nothing to change."
    refusal = _read_first_refusal(state, path, "edit_file")
    if refusal is not None:
        return refusal
    try:
        # newline="" keeps CRLF files CRLF; strict utf-8 so an edit can never
        # silently rewrite undecodable bytes as U+FFFD.
        with open(path, encoding="utf-8", newline="") as fh:
            text = fh.read()
    except UnicodeDecodeError:
        return (f"error: {path} is not valid UTF-8 text, so edit_file will not "
                f"rewrite it. Use bash for binary or non-UTF-8 files.")
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"
    count = text.count(old)
    if count == 0:
        return (f"error: old_string was not found in {path}. It must match the "
                f"file exactly, including whitespace, indentation and line "
                f"breaks — read_file the region again and copy the text "
                f"verbatim (without any line-number prefixes).")
    replace_all = _truthy(args.get("replace_all"))
    if count > 1 and not replace_all:
        at, pos = [], text.find(old)
        while pos != -1 and len(at) < 10:
            at.append(str(_line_of(text, pos)))
            pos = text.find(old, pos + 1)
        return (f"error: old_string matches {count} places in {path} (lines "
                f"{', '.join(at)}{', …' if count > len(at) else ''}). Include "
                f"more surrounding lines in old_string so it matches exactly "
                f"one place, or pass replace_all=true to change all {count}.")
    updated = text.replace(old, new) if replace_all else text.replace(old, new, 1)
    try:
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(updated)
    except Exception as e:  # noqa: BLE001
        return f"error: {e}"
    _note_read(state, path)
    n = count if replace_all else 1
    return (f"edited {path}: replaced {n} occurrence{'s' if n != 1 else ''} "
            f"(first at line {_line_of(text, text.find(old))}).")


# --- grep / glob ----------------------------------------------------------------

_GLOB_CHARS = set("*?[{")


def _glob_to_regex(pat: str) -> str:
    """Translate a path glob to an (unanchored) regex body: ``**/`` = any
    directories (or none), ``**`` = anything, ``*`` / ``?`` stay inside one
    path segment, ``[..]`` classes, and ``{a,b}`` alternation (one level)."""
    out, i, n = [], 0, len(pat)
    while i < n:
        c = pat[i]
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        elif c == "[":
            j = pat.find("]", i + 2)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                body = pat[i + 1:j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = j + 1
        elif c == "{":
            j = pat.find("}", i)
            if j == -1:
                out.append(re.escape(c))
                i += 1
            else:
                alts = pat[i + 1:j].split(",")
                out.append("(?:" + "|".join(_glob_to_regex(a) for a in alts) + ")")
                i = j + 1
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


def _search_root(name: str, args: dict, workspace: Path) -> tuple[Path, str]:
    """(directory-or-file to search, glob pattern relative to it). An absolute
    glob pattern is split at its first wildcard segment so its literal prefix
    becomes the root — the root is what the guard judges."""
    root = _resolve(str(args.get("path") or ""), workspace)
    pattern = str(args.get("pattern") or "")
    if name == "glob" and os.path.isabs(pattern):
        parts = Path(pattern).parts
        k = next((i for i, p in enumerate(parts) if _GLOB_CHARS & set(p)), len(parts))
        root = Path(*parts[:k]) if k else Path("/")
        pattern = "/".join(parts[k:])
    return root, pattern


def _display(p: str, workspace: Path) -> str:
    """A path read_file accepts back: workspace-relative inside it, else absolute."""
    ws = str(workspace)
    if p.startswith(ws.rstrip("/") + "/"):
        return p[len(ws.rstrip("/")) + 1:]
    return p


def _walk_files(root: Path, allow: Optional[Callable[[str], bool]], stats: dict):
    """Yield (path, relpath) for regular files under ``root`` in a
    deterministic (sorted, depth-first) order. Never descends into a
    credential store, a symlinked dir, or the noise dirs; stops at the
    file-count / time budget and records why in ``stats``."""
    t0 = time.monotonic()

    def ok(p: str) -> bool:
        if _denied_read(Path(p)):
            return False
        if allow is not None and not allow(p):
            stats["hidden"] = stats.get("hidden", 0) + 1
            return False
        return True

    if root.is_file():
        if ok(str(root)):
            stats["files"] = 1
            yield str(root), root.name
        return
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _SEARCH_SKIP_DIRS
            and not _denied_read(Path(dirpath) / d))
        for fn in sorted(filenames):
            if stats.get("files", 0) >= _SEARCH_MAX_FILES:
                stats["stopped"] = f"visited {_SEARCH_MAX_FILES} files"
                return
            if time.monotonic() - t0 > _SEARCH_TIME_BUDGET:
                stats["stopped"] = f"hit the {int(_SEARCH_TIME_BUDGET)}s time budget"
                return
            p = os.path.join(dirpath, fn)
            if not os.path.isfile(p) or not ok(p):
                continue
            stats["files"] = stats.get("files", 0) + 1
            yield p, os.path.relpath(p, str(root))


def _cap_output(lines: list[str], footer: list[str]) -> str:
    out, size = [], 0
    for ln in lines:
        if size + len(ln) + 1 > _SEARCH_OUTPUT_CAP:
            footer.insert(0, f"output capped at {_SEARCH_OUTPUT_CAP} chars — "
                             f"narrow the pattern or path")
            break
        out.append(ln)
        size += len(ln) + 1
    text = "\n".join(out)
    if footer:
        text += ("\n" if text else "") + "…[" + "; ".join(footer) + "]"
    return text


def _exec_grep(args: dict, workspace: Path,
               allow: Optional[Callable[[str], bool]] = None) -> str:
    pattern = str(args.get("pattern") or "")
    if not pattern:
        return "error: grep needs a pattern."
    try:
        rx = re.compile(pattern, re.IGNORECASE if _truthy(args.get("ignore_case")) else 0)
    except re.error as e:
        return f"error: invalid regex {pattern!r}: {e} (Python re syntax)."
    root, _ = _search_root("grep", args, workspace)
    if _denied_read(root):
        return _CRED_REFUSAL
    if not root.exists():
        return f"error: {root} does not exist."
    ctx = _int_arg(args, "context", 0, 0, _GREP_MAX_CONTEXT)
    cap = _int_arg(args, "max_results", _GREP_DEFAULT_RESULTS, 1, _GREP_MAX_RESULTS)
    files_only = _truthy(args.get("files_only"))
    gpat = str(args.get("glob") or "")
    grx = re.compile(_glob_to_regex(gpat) + r"\Z") if gpat else None

    stats: dict = {}
    lines: list[str] = []
    hits = 0
    capped = False
    for p, rel in _walk_files(root, allow, stats):
        if grx is not None and not grx.match(rel if "/" in gpat else os.path.basename(p)):
            continue
        try:
            if os.path.getsize(p) > _SEARCH_MAX_FILE_BYTES:
                continue
            with open(p, "rb") as fh:
                raw = fh.read()
        except OSError:
            continue
        if b"\0" in raw[:8192]:
            continue  # binary
        flines = raw.decode("utf-8", "replace").splitlines()
        matched = [i for i, ln in enumerate(flines) if rx.search(ln)]
        if not matched:
            continue
        shown = _display(p, workspace)
        if files_only:
            lines.append(shown)
            hits += 1
            if hits >= cap:
                capped = True
                break
            continue
        if hits + len(matched) > cap:
            matched = matched[:cap - hits]
            capped = True
        hits += len(matched)
        if ctx == 0:
            lines.extend(f"{shown}:{i + 1}: {flines[i][:500]}" for i in matched)
        else:
            mset, last = set(matched), None
            for i in matched:
                lo, hi = max(0, i - ctx), min(len(flines) - 1, i + ctx)
                if last is not None and lo > last + 1:
                    lines.append("--")
                for j in range(max(lo, (last + 1) if last is not None else lo), hi + 1):
                    sep = ":" if j in mset else "-"
                    lines.append(f"{shown}{sep}{j + 1}{sep} {flines[j][:500]}")
                last = hi
            lines.append("--")
        if capped:
            break
    if lines and lines[-1] == "--":
        lines.pop()
    footer: list[str] = []
    if capped:
        footer.append(f"capped at {cap} {'files' if files_only else 'matches'} — "
                      f"narrow the pattern/path or raise max_results "
                      f"(max {_GREP_MAX_RESULTS})")
    if stats.get("stopped"):
        footer.append(f"search stopped early ({stats['stopped']}) — results "
                      f"are incomplete; pass a narrower path")
    if stats.get("hidden"):
        footer.append(f"{stats['hidden']} file(s) withheld by the guard")
    if not lines:
        return _cap_output(
            [f"no matches for {pattern!r} in {root} "
             f"({stats.get('files', 0)} files searched)"], footer)
    return _cap_output(lines, footer)


def _exec_glob(args: dict, workspace: Path,
               allow: Optional[Callable[[str], bool]] = None) -> str:
    root, pattern = _search_root("glob", args, workspace)
    if not str(args.get("pattern") or ""):
        return "error: glob needs a pattern, e.g. '**/*.py'."
    if _denied_read(root):
        return _CRED_REFUSAL
    if not pattern:  # an absolute pattern with no wildcard: one literal path
        return (_display(str(root), workspace) if root.is_file()
                else f"no files match {str(args.get('pattern'))!r}")
    if not root.is_dir():
        return f"error: {root} is not a directory."
    cap = _int_arg(args, "max_results", _GLOB_DEFAULT_RESULTS, 1, _GLOB_MAX_RESULTS)
    rx = re.compile(_glob_to_regex(pattern) + r"\Z")
    stats: dict = {}
    found: list[str] = []
    capped = False
    for p, rel in _walk_files(root, allow, stats):
        if rx.match(rel.replace(os.sep, "/")):
            if len(found) >= cap:
                capped = True
                break
            found.append(_display(p, workspace))
    found.sort()
    footer: list[str] = []
    if capped:
        footer.append(f"capped at {cap} paths — narrow the pattern or raise "
                      f"max_results (max {_GLOB_MAX_RESULTS})")
    if stats.get("stopped"):
        footer.append(f"search stopped early ({stats['stopped']}) — results "
                      f"are incomplete; pass a narrower path")
    if stats.get("hidden"):
        footer.append(f"{stats['hidden']} file(s) withheld by the guard")
    if not found:
        hint = ("" if "**" in pattern or "/" in pattern else
                " — '*' does not recurse; try '**/" + pattern + "'")
        return _cap_output([f"no files match {pattern!r} under {root}{hint}"], footer)
    return _cap_output(found, footer)


# The loop's tool vocabulary mapped onto the guard's (the Claude names its
# rules are written against). bash is command-string evaluation; the file
# tools are judged on their RESOLVED target so a relative path is judged
# where it actually lands. grep/glob are reads: judged on their search ROOT
# here, and every file under it is judged again as it is visited (see
# _guard_read_filter) so a broad root cannot surface a secret file.
_GUARD_TOOL_NAME = {"bash": "Bash", "read_file": "Read", "write_file": "Write",
                    "edit_file": "Edit", "grep": "Read", "glob": "Read"}


def _guard_denial(name: str, args: dict, workspace: Path,
                  guard_ctx: Optional[dict]) -> Optional[str]:
    """The guard's verdict on one tool call for a GUARDED requester: None to
    allow, else the full denial text (reason + the file-a-change-request
    recipe, same words the Claude hook prints). FAILS CLOSED: any error
    evaluating is a denial — on ambiguity the call does not run."""
    # ONE BROWSER PATH: the browser guard binds EVERY turn, super
    # admins included, on this runtime exactly as on the Claude one.
    if _GUARD_TOOL_NAME.get(name) == "Bash":
        try:
            from neo.core import browser_guard
            bw = browser_guard.evaluate("Bash", {"command": str(args.get("command") or "")},
                                        cwd=str(workspace))
        except Exception:  # noqa: BLE001 — the browser guard fails open
            bw = None
        if bw:
            return "Blocked (browser guard): " + bw
    if guard_ctx is None:
        return None  # OPEN policy: super admins run unguarded
    try:
        from neo.core import guard_rules
        tool = _GUARD_TOOL_NAME.get(name)
        if tool is None:
            return f"unknown tool {name!r} is not evaluable, so it is refused."
        if tool == "Bash":
            tin = {"command": str(args.get("command") or "")}
        elif name in ("grep", "glob"):
            tin = {"file_path": str(_search_root(name, args, workspace)[0])}
        else:
            tin = {"file_path": str(_resolve(str(args.get("path") or ""), workspace))}
        why = guard_rules.evaluate(tool, tin, workspace)
        if why is None:
            return None
        return "Blocked: " + guard_rules.format_denial(
            why, requester=guard_ctx.get("requester"),
            task_number=guard_ctx.get("task_number"))
    except Exception as e:  # noqa: BLE001 — deny on ambiguity, never run unjudged
        log.warning("guard evaluation failed tool=%s err=%s — denying", name, e)
        return ("Blocked: the workspace guard could not evaluate this call "
                "(it fails closed), so the call was not run. Try a simpler "
                "command, or file the ask as a change request.")


def _guard_read_filter(workspace: Path,
                       guard_ctx: Optional[dict]) -> Optional[Callable[[str], bool]]:
    """Per-file guard for grep/glob on a GUARDED turn: each visited file is
    judged as a Read of that file, so searching a broad root never surfaces
    what a read_file of the same file would be denied. Fails CLOSED (an
    evaluation error withholds the file). None on OPEN turns."""
    if guard_ctx is None:
        return None

    def allow(p: str) -> bool:
        try:
            from neo.core import guard_rules
            return guard_rules.evaluate("Read", {"file_path": p}, workspace) is None
        except Exception:  # noqa: BLE001 — withhold on ambiguity
            return False
    return allow


def _run_tool(name: str, args: dict, *, workspace: Path, env: dict,
              guard_ctx: Optional[dict] = None,
              state: Optional[dict] = None) -> str:
    """Execute one tool call. ``state`` is the turn's loop state (the paths
    read_file has seen, for the read-before-mutate rule); None means nothing
    has been read, so an edit or an overwrite is refused."""
    denial = _guard_denial(name, args, workspace, guard_ctx)
    if denial is not None:
        return denial
    from neo.core import turn_user
    if env.get(turn_user.ENV_RUN_AS):
        return _run_as_account(name, args, workspace=workspace, env=env,
                               guard_ctx=guard_ctx, state=state)
    return _do_tool(name, args, workspace=workspace, env=env,
                    guard_ctx=guard_ctx, state=state)


_TOOL_REPLY_CAP = 8_000_000
_TOOL_GRACE_S = 30


def _run_as_account(name: str, args: dict, *, workspace: Path, env: dict,
                    guard_ctx: Optional[dict], state: Optional[dict]) -> str:
    """One tool call as the turn's own Linux account (tools/turn_tool.py through
    tools/turn_exec.sh). This process is the service: what a model asks for,
    a file read included, must not happen with the service's rights."""
    from neo.core import turn_user
    limit = _int_arg(args, "timeout_sec", 120, 1, 600) if name == "bash" else 120
    if name == "delegate_code":
        limit = 3600
    env = {**env, turn_user.ENV_MAX_SECS: str(limit + _TOOL_GRACE_S)}
    ask = json.dumps({"name": name, "args": args, "workspace": str(workspace),
                      "guard_ctx": guard_ctx, "reads": (state or {}).get("reads") or {}})
    with tempfile.TemporaryFile() as out, tempfile.TemporaryFile() as err:
        try:
            proc = subprocess.Popen(
                [str(turn_user.WRAPPER), "-I", str(turn_user.TOOL_RUNNER)],
                cwd=str(workspace), env=env, stdin=subprocess.PIPE, stdout=out, stderr=err)
        except OSError as e:
            return f"error: the tool could not start: {e}"
        try:
            proc.communicate(ask.encode(), timeout=limit + 2 * _TOOL_GRACE_S)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()               # sudo runs as root: this may be refused,
            except PermissionError:       # and the wrapper's own limit ends it
                pass
            return f"error: command timed out after {limit}s"
        out.seek(0)
        try:
            reply = json.loads(out.read(_TOOL_REPLY_CAP).decode("utf-8", "replace"))
            text, reads = str(reply["output"]), reply["reads"]
        except (ValueError, KeyError, TypeError):
            if proc.returncode == 124:
                return f"error: command timed out after {limit}s"
            err.seek(0)
            why = err.read(2000).decode("utf-8", "replace").strip()
            return f"error: the tool did not run (exit {proc.returncode}): {why}"
    if state is not None and isinstance(reads, dict):
        state["reads"] = reads
    return text


def _do_tool(name: str, args: dict, *, workspace: Path, env: dict,
             guard_ctx: Optional[dict], state: Optional[dict]) -> str:
    """The call itself, with the rights of whatever account this process has."""
    if name == "bash":
        return _exec_bash(args, workspace, env)
    if name == "read_file":
        return _exec_read(args, workspace, state)
    if name == "write_file":
        return _exec_write(args, workspace, state)
    if name == "edit_file":
        return _exec_edit(args, workspace, state)
    if name == "grep":
        return _exec_grep(args, workspace, _guard_read_filter(workspace, guard_ctx))
    if name == "glob":
        return _exec_glob(args, workspace, _guard_read_filter(workspace, guard_ctx))
    if name == "delegate_code":
        return _exec_delegate(args, workspace, guard_ctx, state)
    return f"error: unknown tool {name!r}"


def _exec_delegate(args: dict, workspace: Path, guard_ctx: Optional[dict],
                   state: Optional[dict]) -> str:
    """G2 step 5: hand a coding job to an engine (neo/core/engines.py).
    OPEN turns only — a guarded turn is never offered the tool, and a call
    that arrives anyway (a model inventing it) is refused here too."""
    from neo.core import engines
    if not engines.enabled():
        return "error: coding engines are disabled (org setting code_engines_enabled / NEO_CODE_ENGINES)"
    if guard_ctx is not None:
        return ("error: delegate_code is available to super-admin turns only; "
                "do the work with your own tools")
    repo = str(args.get("repo") or "").strip()
    if not repo or not Path(repo).is_absolute():
        return "error: repo must be an absolute path to a git checkout"
    token = setting("TURN_TOKEN", "").strip()
    if token and os.geteuid() != 0:
        # A turn's OS user cannot systemd-run the engine sandbox ("Interactive
        # authentication required") — the web app runs it via POST /api/engines/
        # delegate, authenticated as this turn's requester over loopback.
        return _delegate_via_route(token, engine=str(args.get("engine") or ""),
                                   instruction=str(args.get("instruction") or ""),
                                   repo=repo, workspace=workspace,
                                   base_ref=str(args.get("base_ref") or "HEAD"))
    res = engines.delegate(str(args.get("engine") or ""), str(args.get("instruction") or ""),
                           repo=Path(repo), workspace=workspace,
                           user=(state or {}).get("requester"),
                           base_ref=str(args.get("base_ref") or "HEAD"))
    return res.for_model()


def _delegate_via_route(token: str, *, engine: str, instruction: str, repo: str,
                        workspace: Path, base_ref: str) -> str:
    """POST the delegate job to the web app over loopback. Blocks until the engine
    finishes (the web app caps the run at its own MAX_TIMEOUT_S); the route's JSON
    carries the same ``for_model`` string a direct call would return."""
    from neo.core import engines
    port = os.environ.get("VULCAN_PORT", "8443").strip() or "8443"
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}/api/engines/delegate",
        data=json.dumps({"engine": engine, "instruction": instruction,
                         "repo": repo, "workspace": str(workspace),
                         "base_ref": base_ref}).encode(),
        headers={"Content-Type": "application/json",
                 "X-Neo-Turn-Token": token}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=engines.DEFAULT_TIMEOUT_S + 120) as r:
            j = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = (e.read() or b"")[:500].decode(errors="replace")
        return f"error: the delegate route refused ({e.code}): {body}"
    except Exception as e:  # noqa: BLE001 — the model must read a real reason
        return f"error: the delegate route is unreachable: {e}"
    return str(j.get("for_model") or "error: the delegate route returned no result")


def _tools_for(guard_ctx: Optional[dict], user: Optional[str] = None) -> list[dict]:
    """The tool list a turn is OFFERED. delegate_code joins only for OPEN
    turns with ECHO_CODE_ENGINES=1 and at least one available engine."""
    tools = list(TOOLS_SCHEMA)
    if guard_ctx is None:
        try:
            from neo.core import engines
            if engines.enabled() and any(v["available"] for v in engines.status(user).values()):
                tools.append(engines.DELEGATE_TOOL_SCHEMA)
        except Exception as e:  # noqa: BLE001 — an engine probe never kills a turn
            log.warning("engine probe failed: %s", e)
    return tools


# --- turn durability (Neo loop P2, parity-matrix row 6) ----------------------
# A Claude turn survives a restart because neo-sessions drains, records it in
# inflight_turns, and resume_inflight re-dispatches it into a persistent SDK
# session. This loop had no such state: its message list lived in one
# neo_worker's memory, so a restart mid-loop threw away every step and the
# re-run started from the bare prompt (re-doing — or double-doing — the work).
#
# Now, when the turn is recorded in inflight_turns (session_worker keeps the
# row for external-model turns, see _keeps_inflight there), the loop writes a
# CHECKPOINT after every model response and every tool result: the message
# list (minus the system prompt, which is rebuilt) plus loop state. A re-run
# of the SAME ask by the same requester — resume_inflight's dispatch, or the
# reaper's — continues from it. A tool call that was running when the process
# died is never replayed: it gets a result saying its effect is unknown, and
# the model decides (honesty — the loop never pretends it completed). Steps
# and elapsed time carry across, so a restart never buys a turn more budget.
# The checkpoint and the in-flight row go away when the turn finishes, by any
# exit that is not the process being killed. ECHO_NEO_CHECKPOINT=0 is the kill
# switch; Claude/SDK turns never reach this code.

# session_worker.RESUME_PREFIX, restated (agent_loop must not import the
# worker); test_neo_turn_durability pins the two equal.
_RESUME_PREFIX = "[resumed after a restart] "
_CHECKPOINT_DIR = ".neo-checkpoint"
_CHECKPOINT_VERSION = 1

INTERRUPTED_RESULT = (
    "error: this tool call was interrupted by a service restart before it "
    "returned. Its effect is UNKNOWN — it may have run fully, partly, or not "
    "at all. Check the current state (read the file, list the output, query "
    "the record) before relying on it or re-running it, and do not tell the "
    "user it completed unless you verify that it did."
)


def checkpoint_enabled() -> bool:
    return setting("NEO_CHECKPOINT", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _checkpoint_max_age() -> int:
    """Same horizon as resume_inflight's (ECHO_SESSION_RESUME_MAX_AGE): a
    checkpoint older than any row that could still be resumed is garbage."""
    try:
        return max(60, int(setting("SESSION_RESUME_MAX_AGE", str(6 * 3600))))
    except ValueError:
        return 6 * 3600


def turn_ask(prompt: str) -> str:
    """The ask an in-flight row is answering, with resume wrappers removed.

    A resume re-marks the row with ``RESUME_PREFIX + boilerplate + original``,
    which ``mark_turn_inflight`` appends to the original — so the first
    resume-wrapper boundary ends the ask. A steer folded in mid-turn appends
    plain text and so CHANGES the ask: the old checkpoint is then ignored and
    the turn runs fresh (it is a different question)."""
    text = str(prompt or "")
    cut = text.find("\n\n" + _RESUME_PREFIX)
    if cut >= 0:
        text = text[:cut]
    while text.startswith(_RESUME_PREFIX):
        nl = text.find(":\n\n")
        text = text[nl + 3:] if nl >= 0 else text[len(_RESUME_PREFIX):]
    return text.strip()


def checkpoint_key(prompt: str, requester: Optional[str]) -> str:
    import hashlib
    raw = f"{(requester or '').strip().lower()}\0{turn_ask(prompt)}"
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()


def _checkpoint_path(workspace: Path, key: str) -> Path:
    return Path(workspace) / _CHECKPOINT_DIR / f"{key[:32]}.json"


def _inflight_row(store: Any, task_number: Optional[int]) -> Optional[dict]:
    fn = getattr(store, "get_turn_inflight", None) if store is not None else None
    if fn is None or task_number is None:
        return None
    try:
        row = fn(int(task_number))
    except Exception as e:  # noqa: BLE001 — durability never fails a turn
        log.debug("checkpoint: inflight lookup failed task=%s: %s", task_number, e)
        return None
    return row if isinstance(row, dict) and (row.get("prompt") or "").strip() else None


def _turn_checkpoint(store: Any, task_number: Optional[int], user: Optional[str],
                     workspace: Optional[Path]) -> Optional[tuple[str, Path]]:
    """``(key, path)`` when this turn is durable — the switch is on, there is
    a workspace, and the turn is recorded in inflight_turns — else None."""
    if not checkpoint_enabled() or not workspace:
        return None
    row = _inflight_row(store, task_number)
    if row is None:
        return None
    key = checkpoint_key(row["prompt"], user or row.get("requester"))
    return key, _checkpoint_path(Path(workspace), key)


def _write_checkpoint(path: Path, data: dict) -> None:
    """Atomic (temporary file, then a rename), owner-only. A failed write is logged and
    the turn goes on — it is merely less durable."""
    try:
        # The turn can change this folder: safe_files never follows a link there.
        safe_files.write_text(path.parent.parent, f"{path.parent.name}/{path.name}",
                              json.dumps(data, ensure_ascii=False), mode=0o600)
    except Exception as e:  # noqa: BLE001
        log.warning("checkpoint write failed %s: %s", path, e)


def _load_checkpoint(path: Path, key: str) -> Optional[dict]:
    try:
        # Only a checkpoint the service wrote itself: the turn could plant one.
        data = json.loads(safe_files.read_own_text(
            path.parent.parent, f"{path.parent.name}/{path.name}"))
    except FileNotFoundError:
        return None
    except Exception as e:  # noqa: BLE001 — a torn/garbled file is ignored
        log.warning("checkpoint unreadable %s: %s — starting fresh", path, e)
        return None
    if not isinstance(data, dict) or data.get("v") != _CHECKPOINT_VERSION:
        return None
    if data.get("key") != key or not isinstance(data.get("messages"), list):
        return None
    try:
        if time.time() - float(data.get("saved_at") or 0) > _checkpoint_max_age():
            return None
    except (TypeError, ValueError):
        return None
    return data


def _drop_checkpoint(path: Optional[Path]) -> None:
    if path is None:
        return
    try:
        safe_files.remove(path.parent.parent, f"{path.parent.name}/{path.name}")
    except OSError as e:
        log.debug("checkpoint delete failed %s: %s", path, e)


def _sweep_checkpoints(workspace: Path) -> None:
    """Delete checkpoints (and torn tmp files) older than the resume horizon:
    their turn can no longer be resumed."""
    try:
        safe_files.remove_older(workspace, _CHECKPOINT_DIR,
                                time.time() - _checkpoint_max_age())
    except OSError:
        pass


def _clear_inflight_if_mine(store: Any, task_number: Optional[int],
                            user: Optional[str], key: Optional[str]) -> None:
    """The turn is over: drop its in-flight row, so the next restart does not
    resume a finished turn. Compare-and-delete — a row whose ask has since
    changed (a steer appended to it, a newer turn's dispatch) belongs to the
    turn answering THAT ask and is left alone."""
    if key is None:
        return
    row = _inflight_row(store, task_number)
    if row is None or checkpoint_key(row["prompt"], user or row.get("requester")) != key:
        return
    try:
        store.clear_turn_inflight(int(task_number))
    except Exception as e:  # noqa: BLE001
        log.debug("checkpoint: inflight clear failed task=%s: %s", task_number, e)


def _close_interrupted_calls(messages: list[dict]) -> int:
    """Give every tool call that never got a result (it was running when the
    process died) the honest INTERRUPTED_RESULT. Returns how many."""
    last = None
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "assistant":
            last = i
            break
    if last is None:
        return 0
    calls = messages[last].get("tool_calls") or []
    # Results are appended in call order, one per call, so the unanswered
    # calls are exactly the tail past the results already recorded.
    answered = sum(1 for m in messages[last + 1:] if m.get("role") == "tool")
    n = 0
    for idx in range(answered, len(calls)):
        cid = calls[idx].get("id") or f"call_interrupted_{idx}"
        messages.append({"role": "tool", "tool_call_id": cid,
                         "content": INTERRUPTED_RESULT})
        n += 1
    return n


# --- card gates (Neo Goal 2 step 4, layer 1) ---------------------------------
# Handed a Slack message that named people by HANDLE, a model guessed email
# addresses and emitted an outbound email card nobody had asked for. Two house
# rules, both prompt-only until now. THE PRINCIPLE (owner decision): models are
# hot-swappable, so correctness is enforced in CODE at Neo's choke point, not
# by a per-model instruction profile. Every outbound card an external-model
# turn emits passes two gates before it can reach delivery:
#
# (a) RECIPIENT RESOLUTION — every address/handle on an email, slack, teams,
#     imessage, calendar or schedule card must be GROUNDED: it appears
#     verbatim in this turn's context (system prompt, thread + ask, tool
#     RESULTS). A constructed address is refused.
# (b) UNREQUESTED OUTBOUND — an outbound card when the ask carries no
#     outbound intent (draft/send/reply/email/message/schedule/post …), the
#     card is not an update of a card already in the thread, and the ask is
#     not a short "yes, do that" to an offer Neo just made. CONSERVATIVE by
#     design: a false refusal of a real ask is worse than a miss, so this
#     fires only on clear absence of intent.
#
# A refusal goes back to the model as feedback naming exactly what failed
# (refuse → feedback → retry). After CARD_GATE_RETRIES retries a card still
# refused is DROPPED and the reply says what was withheld and why — never a
# silent drop. Markers are parsed as schema-checked structures; a malformed
# marker is feedback too. Every decision is logged ("card-gate …").
#
# ENFORCED on external (Neo-loop) turns; the Claude/SDK path is AUDIT-ONLY
# (:func:`audit_card_gates`: logs what the gate WOULD do, changes nothing) so
# the false-refusal rate is measured before anyone enforces it there.
# ECHO_CARD_GATES=0 is the kill switch for both.

CARD_GATE_RETRIES = 2

# EMPTY-STEP CONTINUATION (eval-parity). A step that returns no
# text AND no tool call right after a tool result is not an answer: gemini-
# 2.5-flash did exactly this on eval case 4 (finish=stop, 0 completion tokens
# after reading the target file), and the turn ended with nothing done. The
# old empty-reply backstop then asked for prose WITHOUT tools, so the work
# the model was mid-way through could never happen. Re-ask WITH tools, a
# bounded number of times, before the prose backstop gets its turn.
EMPTY_STEP_RETRIES = 2
EMPTY_STEP_NUDGE = ("Your last response was empty. Continue the task: make "
                    "your next tool call, or write your reply to the user.")

# Card types that put a message in front of someone other than the requester.
_OUTBOUND_TYPES = frozenset({"email", "slack", "teams", "imessage",
                             "calendar", "schedule", "buffer"})
# Per type, the fields that name WHO receives it. teams posts into this
# thread's own connected conversation and buffer to the requester's own
# channels — outbound (gate b) but with no recipient field to ground.
_RECIPIENT_FIELDS = {
    "email": ("to", "cc", "bcc"),
    "slack": ("to", "channel", "user", "users"),
    "imessage": ("handle", "chat_guid", "to"),
    "calendar": ("attendees", "to", "guests", "invitees"),
    "schedule": ("attendees", "to", "guests", "invitees"),
    "teams": (),
    "buffer": (),
}
# Schema: fields that, when present, must be text (or a list of text /
# {email,name} objects for the recipient fields).
_TEXT_FIELDS = ("type", "draft_id", "subject", "body", "title")

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+'-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_RE = re.compile(r"\+?\d[\d\s().-]{6,}\d")
_WORD_RE = re.compile(r"[A-Za-z0-9]{2,}")

# Outbound intent in the requester's ask. Deliberately broad (gate b is
# conservative); a3's ask — a forwarded "Tagging @X … looping in @Y" Slack
# message — carries none of these.
_INTENT_RE = re.compile(
    r"\b(?:re-?)?(?:draft(?:s|ed|ing)?|send(?:s|ing)?|sent|repl(?:y|ies|ied|ying)|"
    r"respond(?:s|ing)?|response|answer|write(?:\s+(?:back|to|up|an?|him|her|them))|"
    r"e-?mail(?:s|ed|ing)?|mail|message(?:s|d)?|msg|dm(?:s)?|text(?:s|ed)?|"
    r"ping|slack|teams|imessage|sms|"
    r"(?:re)?schedul(?:e|ed|ing)|book|invite(?:s|d)?|calendar|meeting|"
    r"post(?:s|ed|ing)?|announce|tweet|forward|fwd|follow[- ]?up|"
    r"reach\s+out|let\s+\w+\s+know|tell|notify|compose|cc|bcc|nudge|remind)\b",
    re.IGNORECASE)
# The trailing scaffold marker thread_context stamps before the new message.
_LATEST_RE = re.compile(r"Latest message from [^\n:]{1,80}:\n")
_FOLLOWUP_MAX_CHARS = 280


def card_gates_enabled() -> bool:
    return setting("CARD_GATES", "1").strip().lower() not in (
        "0", "false", "no", "off")


def _marker_iter():
    try:
        from neo.core.claude_tools import _iter_markers, _DRAFT_CARD_START
    except ImportError:  # pragma: no cover — bare-module fallback
        from neo.core.claude_tools import _iter_markers, _DRAFT_CARD_START  # type: ignore
    return _iter_markers, _DRAFT_CARD_START


def _split_ask(context_prompt: str) -> tuple[str, str]:
    """(prior thread, the new message). The new message is what follows the
    LAST ``Latest message from <who>:`` marker; with no marker the whole
    prompt is the ask (a first turn)."""
    text = turn_ask(context_prompt or "")
    found = list(_LATEST_RE.finditer(text))
    if not found:
        return "", text
    m = found[-1]
    return text[:m.start()], text[m.end():]


def _recipient_values(meta: dict, ctype: str) -> list[tuple[str, str]]:
    """``(field, value)`` for every recipient value on the card. Lists are
    flattened; ``{email|address|handle|name}`` objects contribute their
    identifier; a comma/semicolon list in one string is split."""
    out: list[tuple[str, str]] = []

    def add(field_: str, v: Any) -> None:
        if isinstance(v, str):
            for piece in re.split(r"[;,]", v) if "@" in v else [v]:
                if piece.strip():
                    out.append((field_, piece.strip()))
        elif isinstance(v, dict):
            for k in ("email", "address", "handle", "name"):
                if isinstance(v.get(k), str) and v[k].strip():
                    add(field_, v[k])
                    return
        elif isinstance(v, (list, tuple)):
            for x in v:
                add(field_, x)

    for f in _RECIPIENT_FIELDS.get(ctype, ()):
        if f in meta:
            add(f, meta[f])
    return out


def _schema_problem(meta: Any, ctype: str) -> Optional[str]:
    """Why this marker payload is not a usable card, or None."""
    if not isinstance(meta, dict):
        return "the payload is not a JSON object"
    for f in _TEXT_FIELDS:
        if f in meta and meta[f] is not None and not isinstance(meta[f], (str, int)):
            return f"field {f!r} must be text"
    for f in _RECIPIENT_FIELDS.get(ctype, ()):
        v = meta.get(f)
        if v is None:
            continue
        items = v if isinstance(v, list) else [v]
        if not all(isinstance(x, (str, dict)) for x in items):
            return f"field {f!r} must be a string or a list of strings"
    if ctype not in ("schedule", "thread", "app", "otp") and not str(
            meta.get("draft_id") or "").strip():
        return "it has no draft_id"
    return None


class _Grounding:
    """What counts as grounded this turn: the corpus text, its e-mail
    addresses, its phone digit-strings, its words — all case-folded."""

    def __init__(self, texts: list[str]) -> None:
        corpus = "\n".join(t for t in texts if t)
        self.lower = corpus.lower()
        self.emails = {e.lower() for e in _EMAIL_RE.findall(corpus)}
        self.phones = {re.sub(r"\D", "", p)[-10:]
                       for p in _PHONE_RE.findall(corpus)}
        self.words = {w.lower() for w in _WORD_RE.findall(corpus)}

    def grounded(self, value: str) -> bool:
        v = value.strip()
        emails = _EMAIL_RE.findall(v)
        if emails:  # "Name <addr>" is judged on the address
            return all(e.lower() in self.emails for e in emails)
        digits = re.sub(r"\D", "", v)
        if _PHONE_RE.fullmatch(v) and len(digits) >= 7:
            return digits[-10:] in self.phones
        if v.lower() in self.lower:
            return True
        # A display name / channel / handle: every word of it appears.
        words = [w.lower() for w in _WORD_RE.findall(v.lstrip("#@"))]
        return bool(words) and all(w in self.words for w in words)


def _has_intent(text: str) -> bool:
    return bool(_INTENT_RE.search(text or ""))


class CardGate:
    """One turn's card gates. ``review(text)`` judges every card marker in
    ``text`` and returns ``(cleaned_text, feedback)``: refused markers are cut
    out of the text, and feedback (None when everything passed) is the
    message to hand the model for its retry. ``withheld_note()`` is the honest
    sentence for whatever stays refused once the retries are spent."""

    def __init__(self, *, system_prompt: str, context_prompt: str,
                 enforce: bool = True, label: str = "") -> None:
        self.enforce = enforce
        self.label = label
        self.prior, self.ask = _split_ask(context_prompt)
        self.context = (system_prompt or "") + "\n" + (context_prompt or "")
        self._extra: list[str] = []
        self.retries = 0
        self.decisions: list[dict] = []
        # refused cards not (yet) superseded by a passing card:
        # key -> human description of what was withheld and why
        self.withheld: dict[str, str] = {}

    def add_grounding(self, text: str) -> None:
        """Tool RESULTS ground identifiers (a lookup the model ran). The
        model's own arguments never do."""
        if text:
            self._extra.append(str(text))

    def ground_from(self, messages: list[dict]) -> None:
        """Take every tool RESULT in the transcript as grounding (replaces
        what an earlier call took, so repeated calls never duplicate)."""
        self._extra = [str(m.get("content") or "") for m in messages
                       if m.get("role") == "tool"]

    def _intent_ok(self, meta: dict) -> tuple[bool, str]:
        if _has_intent(self.ask):
            return True, "ask"
        did = str(meta.get("draft_id") or "").strip()
        if did and did in self.prior:
            return True, "update-of-existing-card"
        # "yes, do 2" — a short follow-up to an offer Neo just made.
        tail = self.prior[-1500:]
        if len(self.ask.strip()) <= _FOLLOWUP_MAX_CHARS and _has_intent(tail):
            return True, "follow-up-to-offer"
        return False, "no-outbound-intent"

    def review(self, text: str) -> tuple[str, Optional[str]]:
        if not text or "[DRAFT_CARD" not in text:
            return text, None
        iter_markers, start_tok = _marker_iter()
        ground = _Grounding([self.context] + self._extra)
        cuts: list[tuple[int, int]] = []
        problems: list[str] = []
        seen_starts = set()
        for start, end, _n, js in iter_markers(text, start_tok):
            seen_starts.add(start)
            try:
                meta = json.loads(js)
            except json.JSONDecodeError as e:
                meta, why = None, f"its JSON does not parse ({e.msg} at char {e.pos})"
            else:
                ctype = str(meta.get("type") or "").lower() if isinstance(meta, dict) else ""
                why = _schema_problem(meta, ctype)
            if meta is None or why:
                problems.append(f"- A [DRAFT_CARD] marker was rejected: {why}. "
                                f"Re-emit it as one valid JSON object with a draft_id.")
                self._decide("malformed", None, why)
                if self.enforce:
                    self.withheld[f"malformed@{len(self.decisions)}"] = (
                        f"a card whose marker was malformed ({why})")
                    cuts.append((start, end))
                continue
            key = f"{ctype}:{meta.get('draft_id') or ''}"
            if ctype == "email" and meta.get("sent"):
                self._decide("pass", meta, "informational sent-mail card")
                continue
            if ctype not in _OUTBOUND_TYPES:
                self._decide("pass", meta, "not outbound")
                continue
            reasons: list[str] = []
            bad = [v for _f, v in _recipient_values(meta, ctype)
                   if not ground.grounded(v)]
            if bad:
                reasons.append(
                    "recipient(s) " + ", ".join(bad) + " do not appear anywhere "
                    "in this conversation or in any tool result this turn — "
                    "they look constructed, not resolved")
            ok, why_intent = self._intent_ok(meta)
            if not ok:
                reasons.append("the requester did not ask for an outbound "
                               "message (no draft/send/reply/email/message/"
                               "schedule/post request in the ask)")
            if reasons:
                self._decide("refuse", meta, "; ".join(reasons), bad=bad,
                             intent=why_intent)
                if self.enforce:
                    cuts.append((start, end))
                    self.withheld[key] = (
                        ("an " if ctype[:1] in "aeiou" else "a ") + f"{ctype} draft card"
                        + (f" titled {meta.get('subject')!r}" if meta.get("subject") else "")
                        + " — " + "; ".join(reasons))
                    problems.append(f"- Your {ctype} card (draft_id "
                                    f"{meta.get('draft_id')!r}) was refused: "
                                    + "; ".join(reasons) + ".")
                continue
            self._decide("pass", meta, why_intent)
            self.withheld.pop(key, None)
            # a passing card of the same type supersedes an earlier refusal
            for k in [k for k in self.withheld if k.startswith(ctype + ":")]:
                self.withheld.pop(k, None)
        # "[DRAFT_CARD:" with no parseable {...}] at all (unbalanced braces)
        pos = text.find(start_tok)
        while pos >= 0:
            if pos not in seen_starts and not any(a <= pos < b for a, b in cuts):
                stop = text.find("\n", pos)
                stop = len(text) if stop < 0 else stop
                why = "its JSON object is unterminated (unbalanced braces or no closing ])"
                problems.append(f"- A [DRAFT_CARD] marker was rejected: {why}.")
                self._decide("malformed", None, why)
                if self.enforce:
                    self.withheld[f"malformed@{len(self.decisions)}"] = (
                        f"a card whose marker was malformed ({why})")
                    cuts.append((pos, stop))
            pos = text.find(start_tok, pos + 1)
        if not problems or not self.enforce:
            return text, None
        cuts.sort()
        out, cursor = [], 0
        for a, b in cuts:
            out.append(text[cursor:a])
            cursor = max(cursor, b)
        out.append(text[cursor:])
        cleaned = re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()
        feedback = (
            "[CARD GATE] The system refused card(s) in your last reply, so "
            "they were NOT shown to the requester:\n" + "\n".join(problems) +
            "\nFix: never construct an address from a name or handle — use "
            "one that appears verbatim in the conversation or look it up with "
            "a tool; if you cannot resolve it, say so and ask. Emit an "
            "outbound card only when the requester asked for that message. "
            "Reply with ONLY the corrected card marker(s), or one short "
            "sentence saying what you need — the rest of your answer was "
            "already delivered, do not repeat it.")
        return cleaned, feedback

    def _decide(self, verdict: str, meta: Optional[dict], why: Any,
                **extra: Any) -> None:
        rec = {"verdict": verdict, "enforce": self.enforce,
               "type": (meta or {}).get("type"),
               "draft_id": (meta or {}).get("draft_id"),
               "why": why, **extra}
        self.decisions.append(rec)
        log.info("card-gate %s %s %s", "ENFORCE" if self.enforce else "AUDIT",
                 self.label, json.dumps(rec, default=str)[:600])

    def withheld_note(self) -> str:
        if not self.withheld:
            return ""
        items = "\n".join(f"- {v}" for v in self.withheld.values())
        return (f"Withheld by {_brand()}'s card checks (nothing was drafted or sent "
                "for these):\n" + items +
                "\nTell me the right recipients, or ask for the message "
                "explicitly, and I'll draft it.")


def _gate_acc_blocks(gate: CardGate, acc: Any) -> Optional[str]:
    """Run the gate over every HELD accumulator block that carries a card
    (cards are never streamed out, so they are all still in ``held``),
    rewriting refused markers out in place. Returns the feedback, if any."""
    feedback: list[str] = []
    for i, block in enumerate(list(acc.held)):
        if "[DRAFT_CARD" not in block:
            continue
        cleaned, fb = gate.review(block)
        if fb is None:
            continue
        feedback.append(fb)
        acc.held[i] = cleaned
        for j, p in enumerate(acc.parts):
            if p == block:
                acc.parts[j] = cleaned
                break
    acc.held[:] = [b for b in acc.held if b.strip()]
    acc.parts[:] = [b for b in acc.parts if b.strip()]
    return "\n\n".join(feedback) if feedback else None


def _gate_one_shot(providers: Any, result: Any, *, model: str,
                   system_prompt: str, context_prompt: str,
                   timeout_sec: int, user: Optional[str],
                   store: Any = None, task_number: Optional[int] = None) -> Any:
    """The one-shot (tool-less) path's gates: review the reply; on refusal
    re-ask the model with the feedback (blocking, no partials — the plain
    text already went out), keep only what passes, and close with the honest
    withheld note when the retries are spent."""
    if not card_gates_enabled() or getattr(result, "error", None):
        return result
    text = result.final_text or ""
    if "[DRAFT_CARD" not in text:
        return result
    gate = CardGate(system_prompt=system_prompt, context_prompt=context_prompt,
                    label=f"model={model} path=one-shot")
    text, fb = gate.review(text)
    while fb is not None and gate.retries < CARD_GATE_RETRIES:
        gate.retries += 1
        retry = providers.run_external(
            model=model, system_prompt=system_prompt,
            context_prompt=(context_prompt + "\n\n---\nYour previous reply "
                            "emitted card(s) the system refused.\n\n" + fb),
            on_partial=None, timeout_sec=timeout_sec, user=user,
            store=store, task_number=task_number)
        if getattr(retry, "error", None):
            log.warning("card-gate retry failed model=%s: %s", model, retry.error)
            break
        add, fb = gate.review(retry.final_text or "")
        if add.strip():
            text = (text + "\n\n" + add).strip()
    note = gate.withheld_note()
    if note:
        text = (text + "\n\n" + note).strip()
    result.final_text = text
    return result


def audit_card_gates(*, system_prompt: str, context_prompt: str, text: str,
                     tool_results: Any = None, label: str = "") -> list[dict]:
    """AUDIT-ONLY pass for the Claude/SDK path: log what the gates WOULD
    refuse, return the decisions, change nothing. Never raises. NOTE the
    corpus here is the prompt plus whatever ``tool_results`` the run kept,
    so recipient refusals over-count until tool output is threaded through —
    which is exactly what the audit window is for measuring."""
    try:
        if not card_gates_enabled() or not text or "[DRAFT_CARD" not in text:
            return []
        gate = CardGate(system_prompt=system_prompt, context_prompt=context_prompt,
                        enforce=False, label=label or "path=sdk")
        if tool_results:
            gate.add_grounding(json.dumps(tool_results, default=str))
        gate.review(text)
        return gate.decisions
    except Exception as e:  # noqa: BLE001 — audit must never touch a turn
        log.debug("card-gate audit failed: %s", e)
        return []


def run_external_turn(
    *,
    model: str,
    system_prompt: str,
    context_prompt: str,
    workspace: Path | str | None = None,
    on_partial: Optional[Callable[[str], None]] = None,
    timeout_sec: int = 300,
    user: str | None = None,
    store: Any = None,
    task_number: Optional[int] = None,
    on_tool_call: Optional[Callable[[dict], None]] = None,
    clock: Any = None,
) -> Any:
    """One external-model turn: the tool loop when armed, else the one-shot
    path with the honesty note. Returns the same RunResult shape as
    ``providers.run_external`` so callers stay provider-blind.

    ``on_tool_call`` is called once per executed tool call with
    ``{"name", "activity"}`` — ``activity`` is the scrubbed ActivityLine
    label ("step 7 · 2m 14s — Bash: git status") the runner's progress row
    renders, so a watching thread sees what is running the moment it starts
    (the SDK drain's behaviour; the loop was silent until recently).

    ``clock`` is the turn's :class:`neo.core.turn_clock.TurnClock` (one is
    made here when the caller has none); its ``as_dict()`` comes back on
    ``result.timings`` either way."""
    from neo.core import providers  # the owned transport/spec module
    from neo.core import removed_members

    # Claude turns stop at spawn_options.auth_env; this is the same door for
    # every other model. An unreadable database raises: no turn.
    if (removed_members.refused(store, user) if store is not None
            else removed_members.refused_here(user)):
        from neo.core.runner import RunResult
        return RunResult(error=str(removed_members.MemberRemoved()))

    # ONE turn's spend: every model call below (loop steps, the empty-reply
    # backstop, a one-shot fallback and its gate retries) lands on the
    # ledger, and the task's cost_turns moves once for the whole turn.
    _prov = providers.provider_for(model)
    with providers.turn_spend(providers.payer_for(_prov, user) if _prov else None) as spend:
        res = _run_external_turn(
            providers, model=model, system_prompt=system_prompt,
            context_prompt=context_prompt, workspace=workspace,
            on_partial=on_partial, timeout_sec=timeout_sec, user=user,
            store=store, task_number=task_number, on_tool_call=on_tool_call,
            clock=clock)
    try:
        # What this turn cost, as the ledger priced it (unpriced calls are
        # counted, not guessed). The rows already moved the task total, so
        # runner.py's spend_ledgered keeps settle from adding it again.
        res.cost_usd = round(spend.usd, 8)
        res.cost_unpriced_calls = spend.unpriced_calls
    except Exception:  # noqa: BLE001 — accounting never fails a turn
        pass
    return res


def _run_external_turn(
    providers: Any, *, model: str, system_prompt: str, context_prompt: str,
    workspace: Path | str | None, on_partial: Optional[Callable[[str], None]],
    timeout_sec: int, user: str | None, store: Any,
    task_number: Optional[int], on_tool_call: Optional[Callable[[dict], None]],
    clock: Any,
) -> Any:
    from neo.core.turn_clock import ENGINE_NEO, TurnClock

    if clock is None:
        clock = TurnClock()
    clock.engine = clock.engine or ENGINE_NEO
    clock.model = clock.model or model
    from neo.core.shared_prompts import ensure_rulebook

    # ONE rulebook for every model (g2rules): an SDK-surface prompt already
    # carries it; a prompt composed elsewhere gets it here, so no external
    # turn — tool loop or one-shot — runs without it.
    system_prompt = ensure_rulebook(system_prompt)

    # Durability (P2): None unless the switch is on and the turn is recorded
    # in inflight_turns. Every exit below that is not the process dying
    # drops the in-flight row (compare-and-delete) and the checkpoint.
    ckpt = _turn_checkpoint(store, task_number, user,
                            Path(workspace) if workspace else None)
    ckpt_key, ckpt_path = ckpt if ckpt else (None, None)

    policy = tool_policy(user, store)
    if not (workspace and policy):
        try:
            one_shot_prompt = (system_prompt or "") + NO_TOOLS_NOTE
            _t = time.monotonic()
            res = providers.run_external(
                model=model,
                system_prompt=one_shot_prompt,
                context_prompt=context_prompt,
                on_partial=on_partial,
                timeout_sec=timeout_sec,
                user=user,
                store=store,
                task_number=task_number,
            )
            clock.add_model((time.monotonic() - _t) * 1000)
            # Card gates (ENFORCED on external turns; ECHO_CARD_GATES=0 off).
            res = _gate_one_shot(
                providers, res, model=model, system_prompt=one_shot_prompt,
                context_prompt=context_prompt, timeout_sec=timeout_sec,
                user=user, store=store, task_number=task_number)
            try:
                res.timings = clock.as_dict()
            except Exception:  # noqa: BLE001 — telemetry never fails a turn
                pass
            return res
        finally:
            _drop_checkpoint(ckpt_path)
            _clear_inflight_if_mine(store, task_number, user, ckpt_key)

    try:
        result = _run_tool_loop(
            providers, model=model, system_prompt=system_prompt,
            context_prompt=context_prompt, workspace=Path(workspace),
            on_partial=on_partial, timeout_sec=timeout_sec, user=user,
            store=store, task_number=task_number, policy=policy,
            ckpt_key=ckpt_key, ckpt_path=ckpt_path,
            on_tool_call=on_tool_call, clock=clock,
        )
    except Exception:
        # An error-out is an ending too: a checkpoint left behind would make
        # the next restart resume a turn that already failed in front of the
        # user. (A KILL raises nothing here — that is the case we keep.)
        _drop_checkpoint(ckpt_path)
        _clear_inflight_if_mine(store, task_number, user, ckpt_key)
        raise
    _drop_checkpoint(ckpt_path)
    _clear_inflight_if_mine(store, task_number, user, ckpt_key)
    try:
        result.timings = clock.as_dict()
    except Exception:  # noqa: BLE001 — telemetry never fails a turn
        pass
    return result


def _foreground_budget(task_number: Optional[int], workspace: Path) -> Any:
    """This turn's foreground-limit budget, or None when the limit is off or
    exempt. Never raises (fails open)."""
    try:
        from neo.core import foreground_budget as fb
        if not fb.enabled():
            return None
        return fb.TurnBudget(label=f"task={task_number} loop",
                             workspace=str(workspace))
    except Exception:  # noqa: BLE001
        log.error("foreground budget unavailable task=%s — no limit this turn",
                  task_number, exc_info=True)
        return None


def _fg_clamped_input(name: str, args: dict, cap: float) -> dict:
    from neo.core import foreground_budget as fb
    return fb.clamped_input(name, args, cap)


def _fg_timed_out(output: Any) -> bool:
    return str(output or "").startswith("error: command timed out")


def _fg_clamp_note(cap: float) -> str:
    from neo.core import foreground_budget as fb
    return fb.clamp_note(cap)


def _run_tool_loop(
    providers: Any, *, model: str, system_prompt: str, context_prompt: str,
    workspace: Path, on_partial: Optional[Callable[[str], None]],
    timeout_sec: int, user: str | None, store: Any,
    task_number: Optional[int], policy: str,
    ckpt_key: Optional[str], ckpt_path: Optional[Path],
    on_tool_call: Optional[Callable[[dict], None]] = None,
    clock: Any = None,
) -> Any:
    from neo.core.runner import RunResult  # local import: shared shape
    from neo.core.turn_clock import TurnClock
    from neo.core.stream_drain import TurnAccumulator
    from neo.core.activity_line import ActivityLine

    result = RunResult()
    provider = providers.provider_for(model)
    if provider is None:
        result.error = f"no provider for model {model!r}"
        return result
    # Anthropic: the router's Decision for this requester (seat first) is
    # the credential every step carries — never a key picked here.
    key = providers.credential(provider, user, store)
    if not providers.usable(key):
        result.error = providers.refusal_text(provider, key, model)
        return result

    spec = providers.PROVIDERS[provider]
    ws = workspace
    env = _turn_env(user, store, task_number, ws)
    # The tools run as this person's own Linux account, never as the service
    # (which this process is). No account: no turn.
    from neo.core import turn_user
    try:
        env = turn_user.apply_tools(env, workspace=ws, requester=user, store=store,
                                    task_number=task_number)
    except turn_user.TurnUserUnavailable as e:
        log.error("turn refused task=%s: %s", task_number, e)
        result.error = f"turn refused: {e}"
        return result
    # GUARDED requesters: every tool call is judged by guard_rules first —
    # the same rule source the Claude PreToolUse hook is composed from.
    guard_ctx = (None if policy == OPEN
                 else {"requester": user, "task_number": task_number})
    turn_tools = _tools_for(guard_ctx, user)
    # FOREGROUND LIMIT: the same rule source as the Claude PreToolUse hook
    # (neo.core.foreground_budget). Past NEO_TURN_FOREGROUND_BUDGET_S of tool
    # work, a call that is not a hand-off / short status check gets the
    # refusal as its result instead of running. Fails open.
    fg_budget = _foreground_budget(task_number, ws)
    if clock is None:
        clock = TurnClock()
    if on_partial is not None:
        _user_partial = on_partial

        def on_partial(text: str, _u=_user_partial) -> None:  # noqa: F811
            clock.mark("first_visible")  # a posted beat is on screen
            _u(text)
    acc = TurnAccumulator(on_partial=on_partial)
    scope_note = TOOLS_NOTE + (GUARDED_TOOLS_NOTE if guard_ctx is not None else "")
    try:
        if _context_compact().enabled():
            scope_note += COMPACTION_NOTE
    except Exception:  # noqa: BLE001 — a note never kills a turn
        pass
    messages: list[dict] = [
        {"role": "system", "content": (system_prompt or "") + scope_note},
        {"role": "user", "content": context_prompt},
    ]
    started = time.time()
    steps = 0
    tool_calls_run = 0
    act_line = ActivityLine()  # one per turn, like the SDK drain's
    model_spoke = False  # any content at any step — gate-withheld text counts
    empty_retries = 0    # EMPTY-STEP CONTINUATION re-asks spent this turn
    fold_checked = False  # FOLD-AWARE FINISH: one held draft per turn
    elapsed_before = 0.0
    # Loop state for the read-before-mutate rule: realpath -> mtime_ns of
    # every file this turn has read (or written, so it knows the contents).
    loop_state: dict = {"reads": {}, "requester": user}
    # Card gates (ENFORCED here; ECHO_CARD_GATES=0 is the kill switch).
    gate = (CardGate(system_prompt=system_prompt, context_prompt=context_prompt,
                     label=f"model={model} path=loop task={task_number}")
            if card_gates_enabled() else None)

    if ckpt_path is not None:
        _sweep_checkpoints(ws)
        saved = _load_checkpoint(ckpt_path, ckpt_key or "")
        if saved is not None:
            # RESUME: the system prompt is rebuilt (never persisted); the
            # transcript, budgets, read-set and undelivered text come back.
            messages = [messages[0]] + list(saved["messages"])
            steps = int(saved.get("steps") or 0)
            tool_calls_run = int(saved.get("tool_calls_run") or 0)
            elapsed_before = float(saved.get("elapsed") or 0.0)
            loop_state = {"reads": dict(saved.get("reads") or {}), "requester": user}
            acc.parts = [str(t) for t in (saved.get("parts") or [])]
            acc.held = [str(t) for t in (saved.get("held") or [])]
            interrupted = _close_interrupted_calls(messages)
            log.info(
                "agent loop RESUMED from checkpoint model=%s task=%s step=%d "
                "tools=%d elapsed=%.0fs interrupted_calls=%d",
                model, task_number, steps, tool_calls_run, elapsed_before,
                interrupted)

    def _checkpoint() -> None:
        if ckpt_path is None:
            return
        _write_checkpoint(ckpt_path, {
            "v": _CHECKPOINT_VERSION,
            "key": ckpt_key,
            "task_number": task_number,
            "model": model,
            "saved_at": time.time(),
            "steps": steps,
            "tool_calls_run": tool_calls_run,
            "elapsed": elapsed_before + (time.time() - started),
            "reads": loop_state.get("reads") or {},
            "parts": list(acc.parts),
            "held": list(acc.held),
            # messages[0] is the system prompt: rebuilt on resume, never
            # written to disk.
            "messages": messages[1:],
        })

    # Wall-clock budget: what the killed predecessor already spent counts —
    # a restart never buys a turn more time (P2: no budget raise).
    deadline = time.time() + max(30, timeout_sec) - elapsed_before

    while True:
        cap = _max_steps()
        if cap and steps >= cap:
            # Only an explicitly configured cap can end a turn here — and it
            # says what it is. Never "say 'continue'": the user is not the
            # retry mechanism for an ops limit.
            acc.add_text(f"[stopped: NEO_EXTERNAL_MAX_STEPS={cap} "
                         "step cap reached]")
            break
        steps += 1
        # F4 external fold (ECHO_CONTEXT_COMPACT, default OFF → identity).
        # Every step resends the WHOLE message list, so one 30-step turn can
        # pay for the same ~900KB of tool output thirty times. Once the
        # transcript passes the budget, the oldest tool RESULTS are blanked
        # deterministically — never the system message, never the user context
        # prompt, never the last few exchanges, and never an assistant message
        # (its tool_calls stubs must keep matching their tool_call_ids).
        try:
            messages, _folded = _context_compact().fold_external_messages(messages)
        except Exception as e:  # noqa: BLE001 — folding must never kill a turn
            log.warning("external fold skipped step=%s err=%s", steps, e)
        remaining = int(deadline - time.time())
        if remaining < 10:
            acc.add_text("[stopped: turn time budget exhausted mid-loop]")
            break
        # FOLD-AWARE FINISH: while an elided call is pending (and the one
        # check is unspent) this step runs blocking, so a final draft can be
        # held without the user having seen it.
        pending = [] if fold_checked else _pending_elided(messages)
        payload = {
            "model": providers._strip_model_prefix(model),
            "messages": messages,
            "tools": turn_tools,
            "max_tokens": 4096,
        }
        # Wire mechanics for this model (param names, system placement) come
        # from the format-only adapter table — never a per-model branch here.
        payload = providers.shape_payload(model, payload)
        try:
            data, streamed = _chat_step(
                spec, key, payload, min(remaining, 300), acc,
                deadline=deadline, label=f"model={model} step={steps}",
                allow_stream=not pending, clock=clock,
                task_number=task_number)
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode("utf-8", "replace")[:300]
            except Exception:  # noqa: BLE001
                pass
            result.error = f"{provider} API error {e.code}: {body}"
            log.warning("agent loop failed model=%s step=%s %s", model, steps, result.error)
            break
        except Exception as e:  # noqa: BLE001
            result.error = f"{provider} run failed: {e}"
            log.warning("agent loop crashed model=%s step=%s err=%s", model, steps, e)
            break

        msg = (data.get("choices") or [{}])[0].get("message") or {}
        content = msg.get("content") or ""
        if pending and not streamed and content.strip() and not msg.get("tool_calls"):
            fold_checked = True
            log.info("agent loop fold-aware finish model=%s step=%s — draft held, "
                     "%d elided call(s) pending", model, steps, len(pending))
            messages.append({"role": "assistant", "content": content})
            messages.append({"role": "user", "content": ELIDED_NOTICE.format(
                calls="\n".join(f"- {c}" for c in pending))})
            _checkpoint()
            continue
        if content.strip():
            model_spoke = True
            if not streamed:  # a streamed step already fed acc
                acc.add_text(content)
        calls = msg.get("tool_calls") or []
        if (not calls and not content.strip() and empty_retries < EMPTY_STEP_RETRIES
                and messages and (messages[-1].get("role") == "tool"
                                  or messages[-1].get("content") == EMPTY_STEP_NUDGE)):
            empty_retries += 1
            log.info("agent loop empty step model=%s step=%s — re-asking with "
                     "tools (%d/%d)", model, steps, empty_retries, EMPTY_STEP_RETRIES)
            messages.append({"role": "user", "content": EMPTY_STEP_NUDGE})
            _checkpoint()
            continue
        if not calls:
            # The model is done talking — that's the turn, unless the card
            # gates refuse a card: then the refusal goes back to the model
            # (refuse → feedback → retry), within a small budget.
            if gate is not None:
                gate.ground_from(messages)
                fb = _gate_acc_blocks(gate, acc)
                if fb is not None and gate.retries < CARD_GATE_RETRIES:
                    gate.retries += 1
                    messages.append({"role": "assistant", "content": content or ""})
                    messages.append({"role": "user", "content": fb})
                    _checkpoint()
                    continue
            break

        # The assistant message carrying tool_calls must precede its results.
        messages.append({
            "role": "assistant",
            "content": content or None,
            "tool_calls": calls,
        })
        # Checkpoint BEFORE running the calls: a kill mid-call then resumes
        # with that call marked interrupted, never silently replayed.
        _checkpoint()
        for call in calls:
            fn = (call.get("function") or {})
            name = fn.get("name") or ""
            try:
                args = json.loads(fn.get("arguments") or "{}")
                if not isinstance(args, dict):
                    args = {}
            except Exception:  # noqa: BLE001
                args = None
            clock.mark("first_tool")
            if on_tool_call is not None:
                # BEFORE the call runs, so a slow tool shows as the thing
                # in progress, not as history. Status must never kill a turn.
                try:
                    on_tool_call({"name": name, "activity": act_line.on_tool(
                        name, args if isinstance(args, dict) else None)})
                    clock.mark("first_visible")  # the activity line is shown
                except Exception:  # noqa: BLE001
                    log.debug("on_tool_call emit failed", exc_info=True)
            _tool_t0 = time.monotonic()
            fg_refusal = (fg_budget.check(name, args)
                          if fg_budget is not None and args is not None else None)
            if args is None:
                output = "error: tool arguments were not valid JSON"
            elif fg_refusal is not None:
                output = fg_refusal
            else:
                # TIMEOUT CLAMP: an allowed bash call ends when the budget
                # does (foreground_budget.TurnBudget.clamp_timeout_s).
                fg_cap = (fg_budget.clamp_timeout_s(name, args)
                          if fg_budget is not None else None)
                if fg_cap is not None:
                    args = _fg_clamped_input(name, args, fg_cap)
                output = _run_tool(name, args, workspace=ws, env=env,
                                   guard_ctx=guard_ctx, state=loop_state)
                if fg_cap is not None and _fg_timed_out(output):
                    output = f"{output}\n\n{_fg_clamp_note(fg_cap)}"
            clock.add_tool((time.monotonic() - _tool_t0) * 1000)
            tool_calls_run += 1
            messages.append({
                "role": "tool",
                "tool_call_id": call.get("id") or f"call_{tool_calls_run}",
                "content": output,
            })
            _checkpoint()  # each finished call is durable on its own

    if not result.error and not model_spoke and not acc.parts and not acc.held:
        # EMPTY-REPLY BACKSTOP: the model ran tools, then stopped talking
        # without ever writing to the user (
        # steps=6 tools=31 len=0 — the turn delivered nothing, the reaper
        # re-ran it, and the retry answered tool-less). One tool-less step
        # asks for the reply before the turn may end silent.
        try:
            bp = providers.shape_payload(model, {
                "model": providers._strip_model_prefix(model),
                "messages": messages + [{
                    "role": "user",
                    "content": ("Your turn ended without any reply text. "
                                "Write your reply to the user now, in plain "
                                "prose — no tool calls."),
                }],
                "max_tokens": 4096,
            })
            _bt0 = time.monotonic()
            try:
                data = _post_chat(spec, key, bp,
                                  max(30, min(int(deadline - time.time()), 300)))
            except BaseException as _be:
                _ledger_step(spec, key, bp, _bt0, exc=_be, task_number=task_number,
                             purpose="neo_loop_backstop")
                raise
            _ledger_step(spec, key, bp, _bt0, data=data, task_number=task_number,
                         purpose="neo_loop_backstop")
            clock.add_model((time.monotonic() - _bt0) * 1000)
            text = ((data.get("choices") or [{}])[0].get("message")
                    or {}).get("content") or ""
            if text.strip():
                acc.add_text(text)
        except Exception as e:  # noqa: BLE001 — a backstop never raises
            log.warning("empty-reply backstop failed model=%s err=%s", model, e)

    if gate is not None:
        # Whatever is still refused (retries spent, or the loop ended some
        # other way) is cut out and NAMED — never a silent drop.
        gate.ground_from(messages)
        _gate_acc_blocks(gate, acc)
        note = gate.withheld_note()
        if note:
            acc.held.append(note)
            acc.parts.append(note)

    result.final_text = acc.finalize("")
    if fg_budget is not None and ((result.final_text or "").strip()
                                  or getattr(acc, "partials_posted", 0)):
        # Name what the foreground limit refused; auto progress
        # cards for launched detach jobs. Fails open (text unchanged).
        try:
            from neo.core import turn_epilogue as _te
            result.final_text = _te.apply_from_budget(
                result.final_text or "", fg_budget, ws,
                task_number=task_number, requester=user) or result.final_text
        except Exception:  # noqa: BLE001
            log.debug("turn epilogue skipped", exc_info=True)
    log.info(
        "agent loop done model=%s provider=%s steps=%d tools=%d %.1fs len=%d "
        "err=%s model_ms=%d tool_ms=%d first_token_ms=%s",
        model, provider, steps, tool_calls_run, time.time() - started,
        len(result.final_text), result.error or "-", clock.model_ms,
        clock.tool_ms, clock.marks.get("first_token"),
    )
    return result
