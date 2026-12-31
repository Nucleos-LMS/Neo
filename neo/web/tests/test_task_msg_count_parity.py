"""The list and the detail endpoint must count a thread's messages the same.

Sorting the task list by "Messages" compares rows that do
NOT all come from the same place: the list fetches the most-recent page, but
a search hit older than that page is fetched one-by-one from
GET /api/tasks/{n}. Until now only the list attached msg_count, so such a row
arrived with the field missing and sorted as though the thread were empty —
a 40-message thread landing below a 1-message one.

These are live endpoint tests, not source gates: the bug was a payload that
omitted a key, which only a real response shows.

Run with ECHO_ALLOW_ANY_BRANCH=1 on a selfmod branch.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import time

from .test_api_chat import (  # noqa: F401  (fixtures)
    app,
    client,
    store,
    vulcan_env,
    _login,
)

_seq = 0


def _seed_task(store, *, user_message="A thread"):
    """Deliberately NOT test_api_chat's _seed_task: that one keys thread_ts on
    the current SECOND, so two tasks seeded in the same test are the same task
    and their message counts silently merge."""
    global _seq
    _seq += 1
    now = int(time.time())
    number, _ = store.get_or_create_task(
        thread_ts=f"thr-count-{now}-{_seq}",
        session_uuid=f"sess-{_seq}",
        conversation_id=f"conv-{_seq}",
        local_task_id=str(_seq),
        user_message=user_message,
        now=now,
        task_kind="dm_claude",
    )
    return number


def _say(store, n, how_many, *, start=0):
    now = int(time.time())
    for i in range(how_many):
        store.append_vulcan_message(
            task_number=n, author=LEGACY_PRIMARY_AUTHOR if i % 2 else "echo",
            source="vulcan", body=f"m{i}", now=now + start + i,
        )


def test_detail_reports_the_same_count_the_list_does(client, app, store):
    _login(client, app)
    chatty = _seed_task(store, user_message="Long running thread")
    quiet = _seed_task(store, user_message="One and done")
    _say(store, chatty, 7)
    _say(store, quiet, 1, start=100)

    rows = {
        t["task_number"]: t
        for t in client.get("/api/tasks", headers={"accept": "application/json"}).json()["tasks"]
    }
    assert rows[chatty]["msg_count"] == 7
    assert rows[quiet]["msg_count"] == 1

    for n in (chatty, quiet):
        body = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"}).json()
        assert "msg_count" in body["task"], (
            "task detail dropped msg_count — a search hit outside the loaded "
            "page would sort to the bottom of 'most messages'"
        )
        assert body["task"]["msg_count"] == rows[n]["msg_count"], (
            "the two endpoints count differently, so sorting a mixed set of "
            "rows compares two different numbers"
        )


def test_a_thread_with_no_messages_counts_zero_not_missing(client, app, store):
    """Zero has to be a real number in the payload: `undefined` would make the
    comparator produce NaN, which scrambles the entire sorted array."""
    _login(client, app)
    n = _seed_task(store, user_message="Nothing said yet")
    body = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"}).json()
    assert body["task"]["msg_count"] == 0


def test_only_real_messages_count(client, app, store):
    """Tool calls are not turns of conversation. The list has always counted
    kind='message' only; the detail endpoint must not drift to something
    looser, or the same thread would rank differently depending on how its
    row was fetched."""
    _login(client, app)
    n = _seed_task(store)
    now = int(time.time())
    store.append_vulcan_message(
        task_number=n, author=LEGACY_PRIMARY_AUTHOR, source="vulcan", body="hello", now=now,
    )
    for i in range(3):
        store.append_vulcan_message(
            task_number=n, author="echo", source="vulcan", kind="tool_call",
            tool_name="Bash", tool_args_json="{}", tool_output="ok", now=now + 1 + i,
        )
    body = client.get(f"/api/tasks/{n}", headers={"accept": "application/json"}).json()
    assert body["task"]["msg_count"] == 1
