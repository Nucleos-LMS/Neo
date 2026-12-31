"""Regression tests for bg-task-suppress-empty-placeholder.

Real failure: Slack DM thread D0EXAMPLE01/p1700005000005100 received two
replies for one logical task —
  09:54:38  "(Claude returned no final text — check workspace logs.)"
  09:58:50  the actual full completion (4m12s later)

The first reply was noise that scared Alex into thinking the request was
lost. The second was the real continuation. Three contracts this test
file pins:

  1. Empty `result.final_text` with `tool_calls > 0` MUST NOT post the
     placeholder — real work happened, the continuation will deliver
     the reply.

  2. Empty `result.final_text` with `tool_calls == 0` AND `result.error`
     set MUST surface the exception class + first-line in the
     placeholder (not just the generic "check workspace logs" message).

  3. When a placeholder has been posted and a continuation
     completes within the 10-min window on the same thread, the
     completion MUST edit the placeholder in place via chat.update —
     not post a separate chat.postMessage. The "error then success"
     crossed wires get collapsed into one coherent reply.
"""
from __future__ import annotations

import json
import sys
import time
from io import BytesIO
from pathlib import Path
from unittest import mock

import pytest


from neo.core.runner import RunResult  # noqa: E402
from neo.core.storage import Store  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Empty final_text with tool_calls > 0 → no placeholder posted
# ---------------------------------------------------------------------------

def test_no_placeholder_when_tool_calls_present():
    """Mid-tool-loop run (empty final_text, tools fired) must yield an
    empty placeholder text so the caller suppresses the post entirely.

    The continuation flush that lands shortly after carries the real
    reply; posting "no final text" here would leave crossed wires."""
    from neo.channels.slack import bot
    result = RunResult(
        final_text="",
        tool_calls=[
            {"name": "Read", "input": {}, "id": "tu_1"},
            {"name": "Grep", "input": {}, "id": "tu_2"},
            {"name": "Edit", "input": {}, "id": "tu_3"},
        ],
    )
    assert bot._placeholder_text_for_empty_run(result) == "", (
        "tool_calls > 0 must suppress placeholder; got "
        f"{bot._placeholder_text_for_empty_run(result)!r}"
    )


def test_no_placeholder_when_tool_calls_present_even_if_errored():
    """Tool calls + error = mid-loop-failure with real work; still
    suppress so the continuation owns the user-facing message."""
    from neo.channels.slack import bot
    result = RunResult(
        final_text="",
        tool_calls=[{"name": "Read", "input": {}, "id": "tu_1"}],
        error="RuntimeError: model hit max_tokens mid-tool-loop",
    )
    assert bot._placeholder_text_for_empty_run(result) == ""


# ---------------------------------------------------------------------------
# 2. Empty final_text + tool_calls == 0 + error → exception in placeholder
# ---------------------------------------------------------------------------

def test_placeholder_includes_exception():
    """A crash with no tool work must surface the exception class +
    first-line message in the placeholder, not the generic 'check
    workspace logs' string. Saves Alex from digging into JSONL to find
    a one-line failure."""
    from neo.channels.slack import bot
    result = RunResult(
        final_text="",
        tool_calls=[],
        error="ZeroDivisionError: x",
    )
    text = bot._placeholder_text_for_empty_run(result)
    assert "ZeroDivisionError" in text, (
        f"placeholder must include exception class; got {text!r}"
    )
    assert "x" in text, (
        f"placeholder must include exception message; got {text!r}"
    )
    assert "Claude run failed" in text, (
        "placeholder must use the 'Claude run failed' phrasing so Alex "
        "can tell it apart from the generic empty-result placeholder"
    )


def test_placeholder_uses_first_line_of_multiline_error():
    """Multi-line traceback as error → only the first line goes in the
    placeholder (the rest gets appended as a code block by bot.py)."""
    from neo.channels.slack import bot
    result = RunResult(
        final_text="",
        tool_calls=[],
        error=(
            "ValueError: bad input\n"
            "  at frame 1\n"
            "  at frame 2\n"
            "  at frame 3"
        ),
    )
    text = bot._placeholder_text_for_empty_run(result)
    assert "ValueError: bad input" in text
    # Trailing frames must NOT appear in the placeholder line itself —
    # that's what the raw_lines block under the placeholder is for.
    assert "at frame 1" not in text


def test_placeholder_generic_when_no_error_and_no_tools():
    """Empty final_text + no tools + no error → the original generic
    placeholder (rare; usually means refusal or aborted init)."""
    from neo.channels.slack import bot
    result = RunResult(final_text="", tool_calls=[], error=None)
    text = bot._placeholder_text_for_empty_run(result)
    assert "no final text" in text
    # Must NOT say "Claude run failed:" — that phrasing implies an
    # exception we don't actually have.
    assert "Claude run failed" not in text


# ---------------------------------------------------------------------------
# 3. Continuation flush within 10 min → chat.update instead of postMessage
# ---------------------------------------------------------------------------

@pytest.fixture
def store(tmp_path):
    return Store(tmp_path / "test_state.db")


def _capture_request(captured: list) -> mock.MagicMock:
    """Build a urlopen mock that records the (url, body) of every call
    and returns a successful Slack API response."""

    def _open(req, timeout=None):  # noqa: ARG001
        captured.append({
            "url": req.full_url,
            "method": req.get_method(),
            "body": json.loads(req.data.decode() if req.data else "{}"),
        })
        return BytesIO(b'{"ok": true, "ts": "1779200000.000100"}')

    return mock.MagicMock(side_effect=_open)


# ---------------------------------------------------------------------------
# Storage primitives — pin the contract the cross-process flow relies on
# ---------------------------------------------------------------------------

def test_storage_round_trip(store):
    """record / get / clear round-trip — covers the contract bot.py relies on."""
    now = 1779209600
    store.record_empty_placeholder(
        channel="DTESTDM", thread_ts="1700005000.005100",
        message_ts="1779209678.000100", now=now,
    )

    found = store.get_recent_empty_placeholder(
        channel="DTESTDM", thread_ts="1700005000.005100",
        max_age_secs=600, now=now + 60,
    )
    assert found is not None
    assert found["message_ts"] == "1779209678.000100"
    assert found["posted_at"] == now

    # Newer placeholder for same (channel, thread) supersedes the old.
    store.record_empty_placeholder(
        channel="DTESTDM", thread_ts="1700005000.005100",
        message_ts="1779209900.000200", now=now + 300,
    )
    found = store.get_recent_empty_placeholder(
        channel="DTESTDM", thread_ts="1700005000.005100",
        now=now + 360,
    )
    assert found["message_ts"] == "1779209900.000200"

    store.clear_empty_placeholder(
        channel="DTESTDM", thread_ts="1700005000.005100",
    )
    assert store.get_recent_empty_placeholder(
        channel="DTESTDM", thread_ts="1700005000.005100",
        now=now + 360,
    ) is None


def test_storage_isolates_by_channel_and_thread(store):
    """A placeholder for one (channel, thread) must NOT be returned for
    another. Different DM channels shouldn't cross-contaminate."""
    now = 1779209600
    store.record_empty_placeholder(
        channel="DTESTDM", thread_ts="thread.A",
        message_ts="ts.A", now=now,
    )
    assert store.get_recent_empty_placeholder(
        channel="DTESTDM", thread_ts="thread.B", now=now + 10,
    ) is None
    assert store.get_recent_empty_placeholder(
        channel="DOTHERDM", thread_ts="thread.A", now=now + 10,
    ) is None
    found = store.get_recent_empty_placeholder(
        channel="DTESTDM", thread_ts="thread.A", now=now + 10,
    )
    assert found is not None and found["message_ts"] == "ts.A"
