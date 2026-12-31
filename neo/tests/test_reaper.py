"""Regression tests for the boot-time orphaned-task reaper.

Real attempt being replicated: TWICE in this session Alex's Slack thread
was killed because the Slack channel service was restarted mid-Claude-run. With
detached-worker (start_new_session + KillMode=process), the Claude child
keeps running. With file-redirected stdout, the child keeps writing to
disk past parent death. With THIS reaper, on next Slack channel boot we read
that JSONL, extract the final summary, and post it to Slack — no more
"thread went dead, what were we working on?".

Each test mocks Slack's `client.chat_postMessage` so no live API calls.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock, patch
import pytest

from neo.core.storage import Store  # noqa: E402
from neo.core.runner import replay_jsonl, RunResult  # noqa: E402


# ----- replay_jsonl unit tests -------------------------------------------

def test_replay_jsonl_extracts_final_text_and_session():
    """Given a JSONL with a system-init + assistant + result, replay must
    populate session_id, tool_calls, and final_text correctly."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        f.write(json.dumps({"type": "system", "subtype": "init",
                            "session_id": "uuid-abc"}) + "\n")
        f.write(json.dumps({"type": "assistant",
                            "message": {"content": [
                                {"type": "tool_use", "name": "search",
                                 "input": {"q": "x"}, "id": "tool_1"},
                            ]}}) + "\n")
        f.write(json.dumps({"type": "result", "result": "Here's what I found."}) + "\n")
        path = f.name
    try:
        replayed = replay_jsonl(path)
        assert replayed.session_id == "uuid-abc"
        assert replayed.final_text == "Here's what I found."
        assert len(replayed.tool_calls) == 1
        assert replayed.tool_calls[0]["name"] == "search"
    finally:
        os.unlink(path)


def test_replay_jsonl_returns_empty_final_text_when_no_result_event():
    """If the parent died BEFORE Claude emitted the `result` event, the
    JSONL has no final_text — reaper must detect this and skip the row."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        f.write(json.dumps({"type": "system", "subtype": "init",
                            "session_id": "uuid-incomplete"}) + "\n")
        f.write(json.dumps({"type": "assistant",
                            "message": {"content": [
                                {"type": "tool_use", "name": "search",
                                 "input": {}, "id": "x"}
                            ]}}) + "\n")
        # NO result event — child still running when we replay
        path = f.name
    try:
        replayed = replay_jsonl(path)
        assert replayed.final_text == ""
        assert replayed.session_id == "uuid-incomplete"
        assert len(replayed.tool_calls) == 1
    finally:
        os.unlink(path)


def test_replay_jsonl_handles_missing_file():
    """Defensive: reaper must not crash on missing JSONL files (e.g. workspace
    cleaned up by hand). Returns RunResult with .error set."""
    replayed = replay_jsonl("/nonexistent/path/run_42.jsonl")
    assert replayed.error is not None
    assert replayed.final_text == ""


def test_replay_jsonl_skips_malformed_lines():
    """Partial writes / log corruption: replay tolerates bad JSON lines
    and continues to the result event."""
    with tempfile.NamedTemporaryFile(mode="w", suffix=".jsonl", delete=False) as f:
        f.write("{invalid json line\n")
        f.write(json.dumps({"type": "result", "result": "ok"}) + "\n")
        f.write("\n")  # blank
        path = f.name
    try:
        replayed = replay_jsonl(path)
        assert replayed.final_text == "ok"
    finally:
        os.unlink(path)


# ----- Storage layer tests ------------------------------------------------

def test_storage_migration_adds_reaper_columns():
    """An existing tasks table without the reaper columns must get them
    added on Store() init via the idempotent ALTER TABLE migrations."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)
    try:
        # Hand-create a tasks table WITHOUT the new columns to simulate
        # a pre-migration db
        import sqlite3
        with sqlite3.connect(db_path) as c:
            c.execute("""CREATE TABLE tasks (
                task_number INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_ts TEXT NOT NULL, session_uuid TEXT NOT NULL,
                conversation_id TEXT, local_task_id TEXT,
                user_message TEXT NOT NULL, summary TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                started_at INTEGER NOT NULL, last_active_at INTEGER NOT NULL,
                completed_at INTEGER
            )""")
            c.execute("""CREATE TABLE threads (
                thread_ts TEXT PRIMARY KEY, session_uuid TEXT NOT NULL,
                channel_id TEXT NOT NULL, user_id TEXT NOT NULL,
                created_at INTEGER NOT NULL, last_seen_at INTEGER NOT NULL,
                msg_count INTEGER NOT NULL DEFAULT 0
            )""")

        # Now opening a Store on this db should add the columns
        store = Store(db_path)
        with sqlite3.connect(db_path) as c:
            cols = {row[1] for row in c.execute("PRAGMA table_info(tasks)").fetchall()}
        assert "slack_channel" in cols
        assert "result_jsonl_path" in cols
    finally:
        os.unlink(db_path)


def test_set_task_reaper_fields_persists():
    """The runner must be able to stamp result_jsonl_path on a task row,
    and bot.py must be able to stamp slack_channel — both should round-trip."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)
    try:
        store = Store(db_path)
        task_num, _ = store.get_or_create_task(
            thread_ts="T1", session_uuid="S1", conversation_id="C",
            local_task_id="L", user_message="x", now=int(time.time()),
        )
        store.set_task_reaper_fields(
            task_num, slack_channel="D0EXAMPLE01",
            result_jsonl_path="/tmp/run_42.jsonl",
        )
        task = store.get_task(task_num)
        assert task is not None
        # Re-fetch raw row to confirm columns are populated
        import sqlite3
        with sqlite3.connect(db_path) as c:
            row = c.execute(
                "SELECT slack_channel, result_jsonl_path FROM tasks WHERE task_number = ?",
                (task_num,),
            ).fetchone()
        assert row[0] == "D0EXAMPLE01"
        assert row[1] == "/tmp/run_42.jsonl"
    finally:
        os.unlink(db_path)


def test_list_orphaned_running_tasks_filters_by_age_and_status():
    """The reaper only picks up tasks that are status='pending'/'running'
    AND have a result_jsonl_path AND are older than the cutoff. Done
    tasks, errored tasks, and freshly-running tasks must NOT come back."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as f:
        db_path = Path(f.name)
    try:
        store = Store(db_path)
        now = int(time.time())
        # Old running task with jsonl — should be picked up
        t_old, _ = store.get_or_create_task(
            thread_ts="T_old", session_uuid="S", conversation_id="C",
            local_task_id="L1", user_message="x", now=now - 60,
        )
        store.set_task_reaper_fields(
            t_old, slack_channel="D", result_jsonl_path="/tmp/old.jsonl"
        )

        # Old DONE task — must NOT come back
        t_done, _ = store.get_or_create_task(
            thread_ts="T_done", session_uuid="S", conversation_id="C",
            local_task_id="L2", user_message="x", now=now - 60,
        )
        store.set_task_reaper_fields(
            t_done, slack_channel="D", result_jsonl_path="/tmp/done.jsonl"
        )
        store.update_task(t_done, status="done", completed_at=now - 30, now=now - 30)

        # FRESH running task (3s ago) — must NOT come back (could still be live)
        t_fresh, _ = store.get_or_create_task(
            thread_ts="T_fresh", session_uuid="S", conversation_id="C",
            local_task_id="L3", user_message="x", now=now - 3,
        )
        store.set_task_reaper_fields(
            t_fresh, slack_channel="D", result_jsonl_path="/tmp/fresh.jsonl"
        )

        # Old running task with NO jsonl path — must NOT come back
        # (reaper has nothing to read)
        store.get_or_create_task(
            thread_ts="T_nopath", session_uuid="S", conversation_id="C",
            local_task_id="L4", user_message="x", now=now - 60,
        )

        orphans = store.list_orphaned_running_tasks(older_than_secs=30)
        nums = {o["task_number"] for o in orphans}
        assert t_old in nums, "old running task with jsonl must be picked up"
        assert t_done not in nums, "done tasks must be skipped"
        assert t_fresh not in nums, "fresh tasks must be skipped"
    finally:
        os.unlink(db_path)


# ----- End-to-end reaper test --------------------------------------------

def test_recover_orphaned_tasks_posts_summary_and_marks_done(tmp_path, monkeypatch):
    """Full reaper lifecycle: orphaned task with completed JSONL on disk
    → reaper reads it → posts to Slack → marks task done."""
    # bot.py loads SLACK_BOT_TOKEN from .env at import time and validates
    # it against Slack's auth.test endpoint, so we let the real token load
    # naturally. We patch app.client below so no real Slack API calls fire.

    # Create a fake JSONL with a result event
    jsonl_path = tmp_path / "task_99.jsonl"
    jsonl_path.write_text(
        json.dumps({"type": "system", "subtype": "init", "session_id": "U"}) + "\n"
        + json.dumps({"type": "result", "result": "All done — found 3 deals."}) + "\n"
    )

    db_path = tmp_path / "state.db"
    store_obj = Store(db_path)
    now = int(time.time())
    task_num, _ = store_obj.get_or_create_task(
        thread_ts="1234.567", session_uuid="S", conversation_id="C",
        local_task_id="msg_1", user_message="pull deals", now=now - 60,
        owner_email="alex@example.com",
    )
    store_obj.upsert_user("alex@example.com")
    store_obj.set_user_role("alex@example.com", "super_admin")
    store_obj.set_task_reaper_fields(
        task_num, slack_channel="D0EXAMPLE01",
        result_jsonl_path=str(jsonl_path),
    )

    from neo.channels.slack import bot as bot_mod
    # D2/S2: the reaper posts through the ONE Slack door, so that is what a
    # test watches (it used to inject its own WebClient).
    posts = MagicMock(return_value={"ok": True, "ts": "888.0"})
    monkeypatch.setattr(bot_mod.slack_transmit, "post", posts)

    recovered = bot_mod.recover_orphaned_tasks(store_obj=store_obj)

    assert len(recovered) == 1
    assert recovered[0]["task_number"] == task_num
    assert recovered[0]["action"] == "post"
    assert "found 3 deals" in recovered[0]["summary"]

    # Slack post happened with the right channel + thread_ts + recovered summary
    posts.assert_called_once()
    kwargs = posts.call_args.kwargs
    assert kwargs["channel"] == "D0EXAMPLE01"
    assert kwargs["thread_ts"] == "1234.567"
    assert "found 3 deals" in kwargs["text"]
    assert "recovered after restart" in kwargs["text"]

    # Task is now status=done so the next boot won't re-reap
    refreshed = store_obj.get_task(task_num)
    assert refreshed["status"] == "done"


def test_recover_skips_task_with_no_result_yet(tmp_path, monkeypatch):
    """If JSONL has no result event (child still running), reaper must
    leave the row alone, NOT post a half-baked recovery."""

    jsonl_path = tmp_path / "task_55.jsonl"
    # JSONL with only init + assistant tool_use, no result
    jsonl_path.write_text(
        json.dumps({"type": "system", "subtype": "init", "session_id": "U"}) + "\n"
        + json.dumps({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "name": "search", "input": {}, "id": "x"}
        ]}}) + "\n"
    )

    db_path = tmp_path / "state.db"
    store_obj = Store(db_path)
    now = int(time.time())
    task_num, _ = store_obj.get_or_create_task(
        thread_ts="1.0", session_uuid="S", conversation_id="C",
        local_task_id="L", user_message="x", now=now - 60,
    )
    store_obj.set_task_reaper_fields(
        task_num, slack_channel="D", result_jsonl_path=str(jsonl_path),
    )

    from neo.channels.slack import bot as bot_mod
    posts = MagicMock()
    monkeypatch.setattr(bot_mod.slack_transmit, "post", posts)

    recovered = bot_mod.recover_orphaned_tasks(store_obj=store_obj)

    assert recovered == []
    posts.assert_not_called()

    # Task row stays in 'pending'/'running' — we'll re-check next boot
    refreshed = store_obj.get_task(task_num)
    assert refreshed["status"] in ("pending", "running")


def test_recover_dry_run_does_not_post_or_mark_done(tmp_path, monkeypatch):
    """dry_run=True is for tests + manual diagnostics — must not touch
    Slack or mutate the task row."""

    jsonl_path = tmp_path / "task_77.jsonl"
    jsonl_path.write_text(
        json.dumps({"type": "result", "result": "summary"}) + "\n"
    )

    db_path = tmp_path / "state.db"
    store_obj = Store(db_path)
    now = int(time.time())
    task_num, _ = store_obj.get_or_create_task(
        thread_ts="1.0", session_uuid="S", conversation_id="C",
        local_task_id="L", user_message="x", now=now - 60,
    )
    store_obj.set_task_reaper_fields(
        task_num, slack_channel="D", result_jsonl_path=str(jsonl_path),
    )

    from neo.channels.slack import bot as bot_mod
    posts = MagicMock()
    monkeypatch.setattr(bot_mod.slack_transmit, "post", posts)

    recovered = bot_mod.recover_orphaned_tasks(
        dry_run=True, store_obj=store_obj,
    )

    assert len(recovered) == 1
    assert recovered[0]["action"] == "dry_run"
    posts.assert_not_called()

    # Status unchanged (still pending/running)
    refreshed = store_obj.get_task(task_num)
    assert refreshed["status"] in ("pending", "running")


def _recover(tmp_path, monkeypatch, final, *, asker="stranger@example.net", verdict="ask_owner"):
    from neo.channels.slack import bot as bot_mod
    from neo.core import sensitivity
    jsonl = tmp_path / "t.jsonl"
    jsonl.write_text(json.dumps({"type": "result", "result": final}) + "\n")
    store = Store(tmp_path / "state.db")
    n, _ = store.get_or_create_task(thread_ts="1.5", session_uuid="S", conversation_id="C",
                                    local_task_id="L", user_message="the number?",
                                    now=int(time.time()) - 60, owner_email=asker)
    store.set_task_reaper_fields(n, slack_channel="C0SHARED", result_jsonl_path=str(jsonl))
    posts = MagicMock(return_value={"ok": True, "ts": "9.0"})
    monkeypatch.setattr(bot_mod.slack_transmit, "post", posts)
    monkeypatch.setattr(bot_mod, "SENSITIVITY_GATE_ENABLED", True)
    monkeypatch.setattr(sensitivity, "classify", lambda *a, **k: verdict)
    bot_mod.recover_orphaned_tasks(store_obj=store)
    return store, n, posts.call_args.kwargs["text"]


@pytest.mark.parametrize("verdict", ["ask_owner", "block"])
def test_a_recovered_answer_passes_the_same_screen_as_any_other(tmp_path, monkeypatch, verdict):
    store, n, said = _recover(tmp_path, monkeypatch, "Q1 was 4.2 million", verdict=verdict)
    assert "4.2" not in said and "can't share" in said
    assert any("4.2" in (m["body"] or "") for m in store.list_vulcan_messages(n)), "kept in the app"


def test_a_recovered_answer_posts_no_markers_and_keeps_its_card(tmp_path, monkeypatch):
    card = {"type": "slack", "channel": "C1", "body": "hello", "draft_id": "slack-1"}
    store, n, said = _recover(tmp_path, monkeypatch, verdict="share", final=(
        "Here it is.\n[DRAFT_CARD: " + json.dumps(card) + "]\n[SUMMARY: x]\n[TITLE: Y Z]"))
    assert "Here it is." in said and "[" not in said.split("restart]*", 1)[1]
    assert [m["draft_id"] for m in store.list_vulcan_messages(n) if m["kind"] == "draft"] == ["slack-1"]
