"""Slack registers its reply address instead of being guessed at (D2/S1).

Every other surface records where a thread can be answered in
``thread_channels``; Slack never did. ``connected_channels`` therefore
RECONSTRUCTED a Slack-origin task's address from a legacy
``slack_task_thread_ts`` column, or from "a bare Slack-shaped thread_ts plus a
C/G/D channel id" — a heuristic that had already failed once (a channel-mention
task stopped mirroring entirely).

Pins:
  1. ``bot._connect_slack_channel`` writes a real ``slack`` row carrying the
     channel + thread_ts, and ``connected_channels`` returns it.
  2. It is idempotent — the same thread re-engaged many times keeps ONE row.
  3. It never raises: a store that explodes costs the mirror row, not the turn.
  4. The two legacy heuristics still answer for tasks that have no row, so S1
     changes nothing for threads that predate it.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

from neo.core.storage import Store  # noqa: E402

THREAD = "1790000000.000100"
CHANNEL = "D0EXAMPLE01"


@pytest.fixture()
def import_bot(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    import importlib
    return importlib.import_module("neo.channels.slack.bot")


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "state.db")


def _slack_task(store: Store, *, thread_ts: str = THREAD,
                channel: str = CHANNEL) -> dict:
    tn, _ = store.get_or_create_task(
        thread_ts=thread_ts, session_uuid="u1", conversation_id=channel,
        local_task_id=thread_ts, user_message="what's on my calendar?",
        now=1, task_kind="dm_claude",
    )
    store.set_task_reaper_fields(tn, slack_channel=channel)
    return dict(store.get_task(tn))


def _slack_address(store, task):
    from neo.web.routes.tasks import connected_channels

    for ch in connected_channels(store, task):
        if ch["kind"] == "slack":
            return ch["address"]
    return None


def test_connect_writes_a_real_slack_row(import_bot, store):
    task = _slack_task(store)
    assert import_bot._connect_slack_channel(
        store, THREAD, CHANNEL, added_by="alex@example.com",
    ) is True

    rows = [r for r in store.list_thread_channels(THREAD) if r["kind"] == "slack"]
    assert len(rows) == 1
    assert rows[0]["address"] == {"channel": CHANNEL, "thread_ts": THREAD}
    assert rows[0]["added_by"] == "alex@example.com"
    # ...and the bus sees it as an explicit row, not a reconstruction.
    assert _slack_address(store, task) == {"channel": CHANNEL, "thread_ts": THREAD}


def test_connect_is_idempotent(import_bot, store):
    _slack_task(store)
    for _ in range(4):
        import_bot._connect_slack_channel(store, THREAD, CHANNEL)
    rows = [r for r in store.list_thread_channels(THREAD) if r["kind"] == "slack"]
    assert len(rows) == 1


def test_connect_never_raises_into_the_turn(import_bot):
    class _Exploding:
        def connect_channel(self, *a, **kw):
            raise RuntimeError("db is on fire")

    assert import_bot._connect_slack_channel(_Exploding(), THREAD, CHANNEL) is False
    # Missing address pieces are a no-op, not a write and not a crash.
    assert import_bot._connect_slack_channel(_Exploding(), "", CHANNEL) is False
    assert import_bot._connect_slack_channel(_Exploding(), THREAD, "") is False


def test_legacy_heuristics_still_answer_without_a_row(store):
    """S1 is additive: a task that never got a row still resolves."""
    task = _slack_task(store)
    assert not store.list_thread_channels(THREAD)
    # bare slack-shaped thread_ts + a known channel
    assert _slack_address(store, task) == {"channel": CHANNEL, "thread_ts": THREAD}
    # the legacy slack_task_thread_ts column
    legacy = dict(task)
    legacy["thread_ts"] = "web-abc123"
    legacy["slack_task_thread_ts"] = THREAD
    legacy["conversation_id"] = CHANNEL
    assert _slack_address(store, legacy) == {"channel": CHANNEL, "thread_ts": THREAD}
