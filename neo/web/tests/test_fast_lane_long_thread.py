"""The fast lane stands down in long threads (neo/web/fast_lane.py).

In a long working thread the fast model sees only the last few rows, so it can
answer "all set" while work is still open. A fast answer marks the task done,
so the real session would never see the message.

Mutation checks: delete the ``len(rows) > cap`` stand-down and
test_long_thread_skips_without_a_model_call fails; invert it and
test_short_thread_still_reaches_the_model fails; ignore the env override and
test_env_override_* fail.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.web import fast_lane  # noqa: E402

TASK = {"task_number": 3385}


class _Store:
    def __init__(self, n_messages: int, n_progress: int = 0):
        rows = []
        for i in range(n_messages):
            rows.append({"kind": "message",
                         "author": "echo" if i % 2 else "avery@org7.example",
                         "body": f"message {i}"})
        rows += [{"kind": "progress", "author": "echo", "body": "✅ Done."}] * n_progress
        self.rows = rows

    def list_vulcan_messages(self, task_number, since_id=0):
        return list(self.rows)


def _spy(monkeypatch, answer="You said the total was $40."):
    calls = []

    def fake(prompt, **kw):
        calls.append(prompt)
        return answer

    monkeypatch.setattr(fast_lane.intelligence, "complete", fake)
    monkeypatch.setattr(fast_lane, "_system", lambda: "sys")
    monkeypatch.delenv("ECHO_FAST_LANE_MAX_THREAD_MSGS", raising=False)
    return calls


def test_long_thread_skips_without_a_model_call(monkeypatch):
    calls = _spy(monkeypatch)
    out = fast_lane.try_fast_answer(_Store(1190), TASK, "Ok")
    assert out is None
    assert calls == [], "a long thread must not even pay for the model call"


def test_short_thread_still_reaches_the_model(monkeypatch):
    calls = _spy(monkeypatch)
    out = fast_lane.try_fast_answer(_Store(8), TASK, "what was the total?")
    assert out == "You said the total was $40."
    assert len(calls) == 1


def test_boundary_is_inclusive_of_the_cap(monkeypatch):
    calls = _spy(monkeypatch)
    cap = fast_lane.MAX_THREAD_MESSAGES
    assert fast_lane.try_fast_answer(_Store(cap), TASK, "thanks") is not None
    assert fast_lane.try_fast_answer(_Store(cap + 1), TASK, "thanks") is None
    assert len(calls) == 1


def test_progress_rows_do_not_count_toward_the_cap(monkeypatch):
    # "✅ Done." / step rows are not conversation; a short chat with a lot of
    # progress churn is still a short chat.
    calls = _spy(monkeypatch)
    out = fast_lane.try_fast_answer(_Store(10, n_progress=500), TASK, "thanks")
    assert out is not None and len(calls) == 1


def test_env_override_raises_the_cap(monkeypatch):
    calls = _spy(monkeypatch)
    monkeypatch.setenv("ECHO_FAST_LANE_MAX_THREAD_MSGS", "5000")
    assert fast_lane.try_fast_answer(_Store(1190), TASK, "thanks") is not None
    assert len(calls) == 1


def test_env_override_zero_disables_the_fast_lane(monkeypatch):
    calls = _spy(monkeypatch)
    monkeypatch.setenv("ECHO_FAST_LANE_MAX_THREAD_MSGS", "0")
    assert fast_lane.try_fast_answer(_Store(2), TASK, "thanks") is None
    assert calls == []


def test_garbage_env_falls_back_to_default(monkeypatch):
    _spy(monkeypatch)
    monkeypatch.setenv("ECHO_FAST_LANE_MAX_THREAD_MSGS", "lots")
    assert fast_lane._max_thread_messages() == fast_lane.MAX_THREAD_MESSAGES
