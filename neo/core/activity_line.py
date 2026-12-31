"""Mid-turn activity line — what Neo is doing RIGHT NOW, in the thread.

The progress row used to say "using Bash" for a four-minute stretch: the
tool NAME was the whole story, with no argument, no step count and no sense
of elapsed time, so a watching requester could not tell a healthy long turn
from a wedged one. This module turns the drain loop's per-block knowledge
into one line like:

    step 7 · 2m 14s — Bash: git status

State is one instance per TURN (reset at every turn boundary, like the
drain's old ``activity`` string). The drain feeds it blocks; it answers with
the formatted line. It never touches the store — emission stays with
``_emit_progress`` / ``ProgressRowWriter``, which own throttling and the
never-kill-a-turn contract.

Tool arguments are UNTRUSTED for display: a Bash command can carry a token,
a Read path can be a credentials file. Every detail string passes through
``stream_scrubber.scrub_secrets`` and is hard-capped, so the line can never
leak more than the tool call's first few words.
"""
from __future__ import annotations

import functools
import time
from typing import Any, Optional

from .stream_scrubber import scrub_secrets

DETAIL_MAX = 70

# Which input field carries the human-meaningful argument, per tool. Missing
# tools fall back to the bare pretty name — never a dump of the input dict.
_DETAIL_FIELDS = {
    "Read": ("file_path",),
    "Edit": ("file_path",),
    "Write": ("file_path",),
    "NotebookEdit": ("notebook_path",),
    "Bash": ("description", "command"),
    "Grep": ("pattern",),
    "Glob": ("pattern",),
    "WebFetch": ("url",),
    "WebSearch": ("query",),
    "Agent": ("description",),
    "Task": ("description",),
    "Skill": ("skill",),
    "ToolSearch": ("query",),
}

_PATHY_FIELDS = {"file_path", "notebook_path"}


def pretty_tool_name(name: str) -> str:
    """mcp__claude_ai_Gmail__search_threads → "Gmail search threads"."""
    name = str(name or "")
    if name.startswith("mcp__"):
        parts = name.split("__")
        if len(parts) >= 3:
            service = parts[1].replace("claude_ai_", "").replace("_", " ")
            return f"{service} {parts[2].replace('_', ' ')}"
        if len(parts) == 2:
            return parts[1].replace("claude_ai_", "").replace("_", " ")
    return name


def _shorten_path(path: str) -> str:
    parts = [p for p in path.split("/") if p]
    return "/".join(parts[-2:]) if len(parts) > 2 else path


def describe_tool(name: str, tool_input: Any) -> str:
    """One scrubbed, capped "<Tool>: <argument>" label for a tool_use block."""
    pretty = pretty_tool_name(name)
    detail = ""
    if isinstance(tool_input, dict):
        for field in _DETAIL_FIELDS.get(str(name), ()):
            raw = tool_input.get(field)
            if isinstance(raw, str) and raw.strip():
                detail = raw.strip().splitlines()[0]
                if field in _PATHY_FIELDS:
                    detail = _shorten_path(detail)
                break
    if not detail:
        return pretty
    detail = scrub_secrets(detail)
    if len(detail) > DETAIL_MAX:
        detail = detail[: DETAIL_MAX - 1] + "…"
    return f"{pretty}: {detail}"


def _fmt_elapsed(secs: float) -> str:
    secs = max(0, int(secs))
    if secs < 60:
        return f"{secs}s"
    if secs < 3600:
        return f"{secs // 60}m {secs % 60:02d}s"
    return f"{secs // 3600}h {(secs % 3600) // 60:02d}m"


class ActivityLine:
    """One turn's live activity: step counter + clock + current doing-line.

    ``on_tool`` returns the new line (the caller emits it immediately — a
    new tool call is a real event, not an interval tick); ``on_text`` and
    ``line()`` serve the throttled ticks in between, so elapsed time keeps
    moving even when the model streams prose for a while.
    """

    def __init__(self, now: Optional[float] = None):
        self._started = time.monotonic() if now is None else now
        self.steps = 0
        self._current = "thinking"

    def on_tool(self, name: str, tool_input: Any, now: Optional[float] = None) -> str:
        self.steps += 1
        self._current = describe_tool(name, tool_input)
        return self.line(now)

    def on_text(self, text: str, now: Optional[float] = None) -> str:
        first = (text or "").strip().splitlines()
        if first:
            # The model's own words are posted as a chat message already; the
            # status line says what is happening, never repeats them.
            self._current = "writing a reply"
        return self.line(now)

    def line(self, now: Optional[float] = None) -> str:
        now_m = time.monotonic() if now is None else now
        elapsed = _fmt_elapsed(now_m - self._started)
        if self.steps:
            return f"step {self.steps} · {elapsed} — {self._current}"
        return f"{elapsed} — {self._current}"


# --------------------------------------------------------------------------- #
# Plain-words label for the live "Working on it" box                           #
# --------------------------------------------------------------------------- #
# The box must never repeat text already posted in the thread, and must never
# show a raw command or path. So the READ side maps whatever a writer stored onto a small fixed
# vocabulary: a known tool becomes a verb phrase, anything else (free prose a
# writer stored from the model's own text) becomes "Writing a reply". No free
# text ever passes through, which also covers rows written before this fix.

WRITING_LABEL = "Writing a reply"
READING_LABEL = "Reading your message"
NEXT_STEP_LABEL = "Working on the next step"

_PLAIN_TOOLS = {
    "read": "Reading a file",
    "edit": "Editing a file",
    "write": "Writing a file",
    "notebookedit": "Editing a notebook",
    "bash": "Running a command",
    "grep": "Searching files",
    "glob": "Searching files",
    "webfetch": "Reading a web page",
    "websearch": "Searching the web",
    "agent": "Handing a step to a helper",
    "task": "Handing a step to a helper",
    "skill": "Checking a procedure",
    "toolsearch": "Finding the right tool",
}

import re as _re

_PREFIX = _re.compile(r"^\s*(?:⏳\s*)?(?:Working\s*[—-]\s*)?(?:step\s+\d+\s*·\s*)?(?:\d+(?:h\s*\d+m|m\s*\d+s|s)\s*[—-]\s*)?", _re.I)
_NARR_STOP = {"thinking", ""}
_SERVICES = {"gmail", "slack", "notion", "clickup", "hubspot", "drive", "calendar", "figma", "webflow",
             "quickbooks", "superhuman", "outlook", "teams", "github", "salesforce", "drata",
             "sharepoint", "google", "microsoft", "zoom", "stripe"}


@functools.lru_cache(maxsize=1)
def _services() -> frozenset[str]:
    """The words above plus what shipped apps are called."""
    words = set(_SERVICES)
    try:
        from neo.core import app_prompts
        for _label, domain, aliases in app_prompts.known_tools().values():
            words |= {domain, *(a for a in aliases if " " not in a)}
    except Exception:  # noqa: BLE001 — a status line never fails a turn
        pass
    return frozenset(words)


def _plain_tool(name: str) -> Optional[str]:
    n = name.strip()
    key = n.lower().replace(" ", "")
    if key in _PLAIN_TOOLS:
        return _PLAIN_TOOLS[key]
    if n.startswith("mcp__"):
        parts = n.split("__")
        n = parts[1].replace("claude_ai_", "").replace("_", " ") if len(parts) > 1 else ""
    return f"Using {n}" if n and _re.fullmatch(r"[A-Za-z0-9 .&-]{1,30}", n) else None


def plain_status_label(raw: Optional[str]) -> str:
    """Map a stored progress body onto a safe plain-words status line."""
    s = _PREFIX.sub("", (raw or "").strip(), count=1).strip()
    if s.lower() in _NARR_STOP:
        return "Thinking it through" if s else ""
    m = _re.fullmatch(r"using\s+(.{1,60})", s, _re.I)
    if m:
        return _plain_tool(m.group(1)) or WRITING_LABEL
    # "<Tool>: <argument>" (describe_tool). The argument is dropped on purpose.
    m = _re.fullmatch(r"([A-Za-z_][A-Za-z0-9_ ]{0,40}?)(?::\s.*)?", s.splitlines()[0] if s else "")
    if m and (m.group(0) == m.group(1) or ":" in s):
        label = _plain_tool(m.group(1))
        if label and (m.group(1).lower().replace(" ", "") in _PLAIN_TOOLS or m.group(1).startswith("mcp__")):
            return label
    # MCP pretty names ("Gmail search threads", optionally ": argument"): only a
    # KNOWN service word counts, so prose like "Found it: ..." never reads as a tool.
    head = s.splitlines()[0].split(":", 1)[0].strip() if s else ""
    first = head.split(" ")[0]
    if first.lower() in _services() and _re.fullmatch(r"[A-Za-z0-9&.-]+(?: [a-z]+){0,4}", head):
        return f"Using {first}"
    return WRITING_LABEL
