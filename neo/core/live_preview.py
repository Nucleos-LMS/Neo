"""F1 live preview — scrubbed token-delta text for the task's RUNNING turn.

Flag: ``ECHO_STREAM_PREVIEW`` (env). DEFAULT OFF — when unset, nothing
changes anywhere: ``build_claude_options`` never requests partial messages,
so the SDK yields no ``StreamEvent`` and the pump's handler is dead code.
The pump ALSO re-checks the flag per event, so a warm session created while
the flag was on stops previewing the moment it is flipped off.

Safety contract (the reason this module exists at all): every delta passes
through ``neo.core.stream_scrubber.StreamScrubber`` BEFORE a byte can reach
the store — a fresh scrubber per content block, exactly the per-block shape
the stage-1 table tests pin (head gate, hold-marker freeze, whitespace-
boundary release, secret redaction, dangling-PEM holdback). There is no
code path from a raw delta to ``set_live_preview``.

The preview is PROVISIONAL by design: the whole-block pipeline
(``stream_drain.TurnAccumulator`` → delivery) stays the source of truth,
and ``finish()`` deletes the row at turn end, on drain crash, and on
in-flight flush — the row must never outlive its turn.

Storage shape: one rewritable row per task (``live_previews`` table,
mirroring ``progress_notes``) — NEVER a message row. Since-polls only see
new rows, and a preview must never count as "Neo replied" (it would mask
dead runs from the reaper exactly like a progress row would).
"""
from __future__ import annotations

import os
from neo.core.config import env_get
import time
from typing import Any

from neo.core.stream_scrubber import StreamScrubber

FLAG = "NEO_STREAM_PREVIEW"

# ~2 sqlite writes/sec max while deltas stream (the super admin-approved throttle).
_MIN_WRITE_INTERVAL = 0.5

# A row older than this is a leftover from a hard kill (every CLEAN turn-exit
# path deletes the row via finish(), but a kill -9 between write and exit can
# orphan one) — never surface it as a live preview.
_STALE_SECS = 300


def enabled() -> bool:
    """The F1 streaming-preview flag. Read fresh every call — options are
    fixed at session create, but the pump checks per event so a flip-off
    silences warm sessions immediately."""
    return (env_get(FLAG) or "").strip().lower() in {"1", "true", "yes", "on"}


def poll_payload(store: Any, task_number: int, conn: Any = None) -> dict | None:
    """The ADDITIVE poll field for the running turn's preview, or ``None``.

    ``None`` whenever the flag is off, no row exists, the body is empty, or
    the row is stale (``_STALE_SECS``). Poll routes include the ``preview``
    key ONLY when this returns a dict, so with the flag off — or simply no
    turn streaming — the poll response is byte-identical to pre-F1 and a
    client that ignores the key sees no change at all.

    ``store`` may be a ScopedStore: the read goes through its visible-gated
    ``get_live_preview`` override, so a viewer who cannot see the task cannot
    read its preview. Never raises — a preview is cosmetic."""
    if not enabled():
        return None
    try:
        row = (store.get_live_preview(int(task_number), conn=conn) if conn is not None
               else store.get_live_preview(int(task_number)))
    except Exception:  # noqa: BLE001 — preview must never break a poll
        return None
    if not row:
        return None
    body = (row.get("body") or "").strip()
    if not body:
        return None
    updated = int(row.get("updated_at") or 0)
    if updated and time.time() - updated > _STALE_SECS:
        return None
    return {
        "body": body,
        "started_at": row.get("started_at"),
        "updated_at": updated,
    }


class LivePreviewWriter:
    """Consumes raw Anthropic stream events for ONE turn; writes the scrubbed
    preview through the store. Never raises into the pump — a preview is
    cosmetic and must not be able to kill a turn."""

    def __init__(self, store: Any, task_number: int, *,
                 min_interval: float = _MIN_WRITE_INTERVAL):
        self._store = store
        self._task_number = int(task_number)
        self._min_interval = min_interval
        self._blocks: list[str] = []    # released text of completed blocks
        self._current = ""              # released text of the open block
        self._scrubber: StreamScrubber | None = None
        self._started_at = int(time.time())
        self._last_write = 0.0
        self._wrote = False

    # -- public API ---------------------------------------------------------

    def on_event(self, event: Any) -> None:
        """One raw stream event (``StreamEvent.event``). Swallows everything —
        a malformed event dict degrades the preview, never the turn."""
        try:
            if isinstance(event, dict):
                self._handle(event)
        except Exception:  # noqa: BLE001 — preview must never kill the pump
            pass

    def finish(self) -> None:
        """Turn over (ResultMessage, drain crash, in-flight flush): the
        authoritative delivery owns the thread now — drop the preview row."""
        self._blocks = []
        self._current = ""
        self._scrubber = None
        if self._wrote:
            self._wrote = False
            try:
                self._store.clear_live_preview(self._task_number)
            except Exception:  # noqa: BLE001
                pass

    # -- internals ----------------------------------------------------------

    def _handle(self, event: dict) -> None:
        etype = event.get("type")
        if etype == "content_block_start":
            block = event.get("content_block") or {}
            # Text blocks only: thinking and tool_use deltas NEVER preview.
            self._scrubber = StreamScrubber() if block.get("type") == "text" else None
            self._current = ""
        elif etype == "content_block_delta" and self._scrubber is not None:
            delta = event.get("delta") or {}
            if delta.get("type") == "text_delta":
                # THE egress gate: only scrubber-released text may be written.
                released = self._scrubber.feed(delta.get("text") or "")
                if released:
                    self._current += released
                    self._write(throttled=True)
        elif etype == "content_block_stop" and self._scrubber is not None:
            tail = self._scrubber.flush()
            if tail:
                self._current += tail
            if self._current.strip():
                self._blocks.append(self._current)
            self._current = ""
            self._scrubber = None
            self._write(throttled=False)

    def _text(self) -> str:
        parts = list(self._blocks)
        if self._current.strip():
            parts.append(self._current)
        return "\n\n".join(p.strip() for p in parts if p.strip())

    def _write(self, *, throttled: bool) -> None:
        body = self._text()
        if not body:
            return
        now_m = time.monotonic()
        if throttled and self._wrote and now_m - self._last_write < self._min_interval:
            return
        self._last_write = now_m
        self._wrote = True
        try:
            self._store.set_live_preview(
                self._task_number, body,
                started_at=self._started_at, now=int(time.time()),
            )
        except Exception:  # noqa: BLE001 — status must never kill a turn
            pass
