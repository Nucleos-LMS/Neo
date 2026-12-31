"""THE live-status writer — one rewritable progress row per running turn.

Unification item 3 (owner decision: "shouldn't it be all one engine?"). Live status
used to have two sources: session turns wrote a kind='progress' row, legacy
subprocess turns relied on the API tail-reading the run's transcript file —
and that seam is exactly where hours-old narration leaked into the pill.
Now EVERY surface that runs a turn with a store +
task_number writes the same row through this class, and the API's live pill
reads rows first.

Contract: the FIRST update appends ONE kind='progress' row (never
kind='message' — a status note must never count as "Neo replied", it would
mask dead runs from the reaper); later updates rewrite the same row in
place; finish() stamps "✅ Done." so no dangling "Working…" line survives
the reply. Throttled so a chatty stream doesn't hammer sqlite.
"""
from __future__ import annotations

import time
from typing import Any, Optional


class ProgressRowWriter:
    def __init__(self, store: Any, task_number: int, *, min_interval: float = 2.5):
        self._store = store
        self._task_number = int(task_number)
        self._msg_id: Optional[int] = None
        self._min_interval = min_interval
        self._last_write = 0.0
        self._last_label = ""

    def update(self, label: str) -> None:
        label = (label or "").strip()
        if not label:
            return
        now_m = time.monotonic()
        if label == self._last_label or (
            self._msg_id is not None and now_m - self._last_write < self._min_interval
        ):
            return
        self._last_write = now_m
        self._last_label = label
        body = f"⏳ Working — {label}"
        try:
            if self._msg_id is None:
                self._msg_id = self._store.append_vulcan_message(
                    task_number=self._task_number, author="echo", source="vulcan",
                    kind="progress", body=body, now=int(time.time()),
                )
            else:
                self._store.update_vulcan_message_body(self._msg_id, body)
        except Exception:  # noqa: BLE001 — status must never kill a turn
            pass

    def tool(self, name: str | None) -> None:
        if name:
            # mcp__claude_ai_Gmail__search_threads → "using Gmail"
            pretty = str(name)
            if pretty.startswith("mcp__"):
                parts = pretty.split("__")
                pretty = parts[1].replace("claude_ai_", "").replace("_", " ") if len(parts) > 1 else pretty
            self.update(f"using {pretty}")

    def text(self, chunk: str | None) -> None:
        # The text itself is posted as a chat message; echoing it here made
        # the status box parrot the thread.
        if (chunk or "").strip():
            self.update("Writing a reply")

    def finish(self) -> None:
        if self._msg_id is not None:
            try:
                self._store.update_vulcan_message_body(self._msg_id, "✅ Done.")
            except Exception:  # noqa: BLE001
                pass
