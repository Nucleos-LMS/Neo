"""Per-task working-state layer — the state on top of stateless turns.

Neo runs every turn STATELESS (a fresh session per message; see
`thread_context.py`). That keeps memory identical across surfaces, but it
means a turn has no idea what earlier turns already *did*: it can re-Read a
file it read three turns ago, re-Grep the same pattern, re-Fetch the same URL
— measured at ~4% duplicate Reads and ~800K re-ingested tokens on a long
coding task. The rolling summary captures the *narrative* (goal,
decisions, constraints); it does NOT capture the mechanical work-ledger of
which concrete artifacts have been touched.

This module is that ledger. Two halves:

1. RECORD (`record_turn`): after each run, log the turn's tool calls
   (name + a normalized *target* — file path / URL / query) to
   `store.turn_tool_log`. Pure instrumentation; cannot affect the turn (it
   runs post-completion and swallows every error).

2. INJECT (`build_state_block`): render a compact, bounded block from that
   log — "files already read (unchanged)", "files you've edited this task",
   "resources already fetched" — for `thread_context` to splice into the next
   prompt so the model skips redundant work. A file is "read, unchanged" only
   if its last Read is not followed by an Edit/Write (a written file may have
   changed, so re-reading it is legitimate).

Both halves FAIL OPEN: any exception degrades to "no state" (a normal
stateless turn), never a broken turn.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from typing import Any, Optional
from neo.core.config import env_get

log = logging.getLogger("neo.work_state")

# Tools whose target is a filesystem path we may re-read.
_READ_TOOLS = {"Read", "NotebookRead"}
_WRITE_TOOLS = {"Edit", "Write", "NotebookEdit", "MultiEdit"}
# Tools whose target is a remote resource fetched into context.
_FETCH_TOOLS = {"WebFetch", "WebSearch"}

# Cap the injected block so a very long task can't blow up the prompt.
_MAX_PER_SECTION = int(env_get("NEO_WORK_STATE_MAX_PER_SECTION", "25"))


def _target_for(tool_name: str, tool_input: Any) -> Optional[str]:
    """Normalize a tool call to a stable target key, or None if it has no
    meaningful re-use target (so we don't log noise like every Bash echo)."""
    if not isinstance(tool_input, dict):
        return None
    if tool_name in _READ_TOOLS or tool_name in _WRITE_TOOLS:
        return tool_input.get("file_path") or tool_input.get("notebook_path")
    if tool_name == "WebFetch":
        return tool_input.get("url")
    if tool_name == "WebSearch":
        q = tool_input.get("query")
        return f"search: {q}" if q else None
    if tool_name == "Grep":
        pat = tool_input.get("pattern")
        path = tool_input.get("path") or ""
        return f"grep {pat} @ {path}".strip() if pat else None
    if tool_name == "Glob":
        return tool_input.get("pattern")
    return None


def extract_targets(tool_calls: list[dict]) -> list[dict]:
    """Turn a run's raw ``tool_calls`` (``{name, input, id}``) into log rows
    ``{tool_name, target, input_hash}``, dropping calls with no useful target
    and de-duplicating exact repeats WITHIN this one turn."""
    rows: list[dict] = []
    seen: set[str] = set()
    for tc in tool_calls or []:
        name = tc.get("name")
        if not name:
            continue
        tinput = tc.get("input")
        target = _target_for(name, tinput)
        if not target:
            continue
        try:
            payload = json.dumps(tinput, sort_keys=True, default=str)
        except Exception:  # noqa: BLE001
            payload = str(tinput)
        input_hash = hashlib.sha1(f"{name}:{payload}".encode()).hexdigest()[:16]
        key = f"{name}:{target}"
        if key in seen:
            continue
        seen.add(key)
        rows.append({"tool_name": name, "target": target, "input_hash": input_hash})
    return rows


def record_turn(
    store: Any, task_number: Optional[int], session_uuid: Optional[str],
    tool_calls: list[dict], *, now: int,
) -> int:
    """Log one completed turn's tool calls. Returns the number of rows written.
    FAILS OPEN: returns 0 on any error (never raises into the run path)."""
    if store is None or not task_number or not tool_calls:
        return 0
    try:
        rows = extract_targets(tool_calls)
        if not rows:
            return 0
        store.log_turn_tools(int(task_number), session_uuid, int(now), rows)
        return len(rows)
    except Exception as e:  # noqa: BLE001
        log.warning("work_state.record_turn failed task=%s: %s", task_number, e)
        return 0


def build_state_block(store: Any, task_number: Optional[int]) -> str:
    """Render the compact working-state block for the next turn's prompt, or
    '' when there's nothing worth injecting. FAILS OPEN (returns '')."""
    if store is None or not task_number:
        return ""
    try:
        events = store.list_turn_tools(int(task_number))
    except Exception as e:  # noqa: BLE001
        log.warning("work_state.build_state_block read failed task=%s: %s", task_number, e)
        return ""
    if not events:
        return ""

    # Walk in order tracking, per file path, the last action (read vs write).
    # A path is "read, unchanged" if its most recent action is a Read; if it
    # was later Edited/Written, it's "edited" (and may have changed → the model
    # should feel free to re-read). Fetched URLs / searches are separate.
    last_action: dict[str, str] = {}   # path -> 'read' | 'write' (most recent)
    read_order: list[str] = []          # first-seen order for stable output
    fetched: list[str] = []
    seen_fetch: set[str] = set()
    for ev in events:
        name = ev.get("tool_name") or ""
        target = ev.get("target") or ""
        if not target:
            continue
        if name in _READ_TOOLS:
            if target not in last_action:
                read_order.append(target)
            last_action[target] = "read"
        elif name in _WRITE_TOOLS:
            if target not in last_action:
                read_order.append(target)
            last_action[target] = "write"
        elif name in _FETCH_TOOLS:
            if target not in seen_fetch:
                seen_fetch.add(target)
                fetched.append(target)

    read_unchanged = [p for p in read_order if last_action.get(p) == "read"]
    edited = [p for p in read_order if last_action.get(p) == "write"]

    if not (read_unchanged or edited or fetched):
        return ""

    def _fmt(paths: list[str]) -> str:
        shown = paths[-_MAX_PER_SECTION:]
        more = len(paths) - len(shown)
        lines = [f"  - {p}" for p in shown]
        if more > 0:
            lines.append(f"  - … and {more} more")
        return "\n".join(lines)

    parts = [
        "Work already done in THIS task on earlier (stateless) turns — reuse "
        "it, don't redo it unless you expect something changed:"
    ]
    if read_unchanged:
        parts.append(
            "Files already read (contents unchanged since — no need to re-Read "
            "unless you're checking for an external change):\n"
            + _fmt(read_unchanged)
        )
    if edited:
        parts.append(
            "Files you've already edited/created this task (re-Read only if you "
            "need the current on-disk state):\n" + _fmt(edited)
        )
    if fetched:
        parts.append("Resources already fetched/searched:\n" + _fmt(fetched))
    return "\n\n".join(parts)
