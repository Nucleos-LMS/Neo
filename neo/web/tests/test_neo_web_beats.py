"""Goal 3 M3: a Neo-loop web turn streams its text beats.

A ``runtime=neo`` web turn runs in the legacy worker (``_execute_neo_turn``),
which passed NO ``on_partial``, so the loop's streamed paragraphs were held
to the end. A no-tool Neo web reply showed nothing until it was complete
(NEO-SPEED-BASELINE.md gap 4). Pinned here:

1. A Neo-loop turn hands runner.run an on_partial that posts each beat to the
   thread as it arrives, strips turn-meta tags, drops internal beats, and
   tells delivery how many it posted (so an empty remainder still completes).
2. A Claude Code (legacy CLI) turn gets NO on_partial, so behaviour there is
   unchanged.

Mutation checks: drop ``on_partial=_on_partial`` from the runner.run call,
or ``partials_posted=len(_partials)``, or the EXTERNAL check in
``_neo_loop_beat_poster`` (each fails a test).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
for p in (str(REPO_ROOT), str(Path(__file__).parent)):
    if p not in sys.path:
        sys.path.insert(0, p)
os.environ.setdefault("VULCAN_ENV", "dev")


class _Store:
    def __init__(self, tmp):
        self.db_path = tmp / "none.db"
        self.messages: list[str] = []
        self.status: list[str] = []

    def append_vulcan_message(self, *, task_number, author, source, body, now):
        self.messages.append(body)

    def update_task(self, task_number, status=None, now=None, **kw):
        self.status.append(status)

    def get_task(self, n):
        return None

    def log_turn_timing(self, *a, **kw):
        pass


@pytest.fixture
def turn(monkeypatch, tmp_path):
    from neo.web.routes import tasks
    monkeypatch.setattr(tasks, "_resolve_workspace", lambda t: tmp_path)
    monkeypatch.setattr(tasks, "group_channel_kinds", lambda s, t: set())
    monkeypatch.setattr(tasks, "open_status", lambda s, t, skip_kinds=(): {})
    monkeypatch.setattr(tasks, "connected_channels", lambda s, t: [])
    monkeypatch.setattr(tasks, "_build_context_prompt", lambda s, n, p: p)
    monkeypatch.setattr(tasks, "_resolve_claude_env", lambda: None)
    import neo.core.workspace_guard as wg
    monkeypatch.setattr(wg, "ensure_workspace_guard", lambda *a, **k: None)
    monkeypatch.setattr(wg, "turn_requester", lambda *a, **k: "a@x.com")
    delivered = {}

    def fake_deliver(store, task, final_text, **kw):
        delivered.update(kw, final_text=final_text)
        return True
    monkeypatch.setattr(tasks, "_deliver_neo_reply", fake_deliver)
    seen = {}

    def fake_run(**kw):
        seen.update(kw)
        cb = kw.get("on_partial")
        if cb is not None:
            cb("Here is the first paragraph.\n[TITLE: Something]")
            cb("Let me check NOTES.md before I answer.")  # maybe internal
            cb("Second paragraph.")
            return SimpleNamespace(final_text="", error=None)
        return SimpleNamespace(final_text="whole reply", error=None)
    monkeypatch.setattr(tasks, "_runner_module",
                        lambda: SimpleNamespace(run=fake_run))
    store = _Store(tmp_path)

    def go(task):
        tasks._execute_neo_turn(store, task, "hi")
        return store, seen, delivered
    return go


def test_neo_loop_web_turn_posts_beats_as_they_stream(turn):
    store, seen, delivered = turn({"task_number": 7, "runtime": "neo",
                                   "model": None, "owner_email": "a@x.com"})
    assert seen.get("on_partial") is not None
    assert "Here is the first paragraph." in store.messages
    assert "Second paragraph." in store.messages
    assert not any("[TITLE" in m for m in store.messages)
    # delivery knows beats went out, so an empty remainder still completes
    assert delivered["partials_posted"] == len(store.messages) >= 2
    assert store.status[-1] == "done"


def test_claude_code_web_turn_is_unchanged(turn, monkeypatch):
    monkeypatch.delenv("ECHO_CLAUDE_CODE_FALLBACK", raising=False)
    store, seen, delivered = turn({"task_number": 8, "runtime": None,
                                   "model": None, "owner_email": "a@x.com"})
    assert seen.get("on_partial") is None
    assert store.messages == []
    assert delivered["final_text"] == "whole reply"
    assert delivered.get("partials_posted", 0) == 0
