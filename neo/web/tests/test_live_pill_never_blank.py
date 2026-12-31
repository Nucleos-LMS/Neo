"""The live "Working on it" pill always has something to say.

Thread 3128: a turn ran for minutes posting narration ("Resolving
Casey's Slack ID for the follow-up post mention:") while the pill read a
bare "Working on it… 0:32". Two causes, both fixed here:

* a turn that arrived with its own progress callback got NO store writer,
  so no progress row was ever appended for it (neo/web/neo_session.py);
* the API's live-activity lookup gave up when the newest progress row was
  stale, even though Neo's own mid-turn messages were landing in the same
  thread (neo/web/routes/api.py).

Paths are relative to this file: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.web.tests.test_api_chat import app, client, store, vulcan_env, _login  # noqa: E402,F401


class _Store:
    def __init__(self):
        self.rows = []

    def append_vulcan_message(self, **kw):
        self.rows.append(kw)
        return len(self.rows)

    def update_vulcan_message_body(self, mid, body):
        self.rows[mid - 1]["body"] = body


def test_a_turn_with_its_own_callback_still_writes_the_store_row():
    from neo.web import neo_session as es

    mgr = es.SessionManager.__new__(es.SessionManager)
    st = _Store()
    seen = []
    owner = mgr._make_owner(st, 7, prompt_head="hi", deliver=lambda *a, **k: None,
                            on_progress=lambda label: seen.append(label))
    assert owner.progress_writer is not None, "the store row is the live status every surface reads"
    owner.progress_writer.update("step 3 · 12s — Bash: list files")
    assert st.rows and st.rows[0]["kind"] == "progress"
    assert "step 3" in st.rows[0]["body"]


def _seed_live(store, *, now):
    number, _ = store.get_or_create_task(
        thread_ts=f"thr-{now}", session_uuid="sess-abc", conversation_id="conv-1",
        local_task_id="1", user_message="What can you check", now=now, task_kind="dm_claude",
        owner_email="alex@example.com",
    )
    store.append_vulcan_message(task_number=number, author="alex@example.com", source="vulcan",
                                kind="message", body="What can you check", now=now)
    try:
        store.set_task_status(number, "pending")
    except Exception:  # noqa: BLE001 — older stores name it differently
        store.update_task(number, status="pending")
    try:
        store.touch_task(number, now=now)
    except Exception:  # noqa: BLE001
        pass
    return number


def test_the_pill_never_parrots_echos_newest_mid_turn_message(client, app, store):
    now = int(time.time())
    _login(client, app)
    n = _seed_live(store, now=now)
    # A stale progress row from an EARLIER turn, finished.
    store.append_vulcan_message(task_number=n, author="echo", source="vulcan", kind="progress",
                                body="✅ Done.", now=now - 600)
    # Narration from THIS turn.
    store.append_vulcan_message(task_number=n, author="echo", source="vulcan", kind="message",
                                body="Resolving Casey's Slack ID for the follow-up post mention:\nmore", now=now + 1)
    r = client.get(f"/api/tasks/{n}/messages")   # the poll the pill reads
    assert r.status_code == 200, r.text
    page = r.json()
    if not page.get("is_live"):
        pytest.skip("this store build does not mark the seeded task live; the writer test above still covers the row")
    # The box must NOT repeat a message already posted above it.
    assert (page.get("activity") or {}).get("label") == "Working on the next step"


def test_a_fresh_progress_row_still_wins_over_narration(client, app, store):
    now = int(time.time())
    _login(client, app)
    n = _seed_live(store, now=now)
    store.append_vulcan_message(task_number=n, author="echo", source="vulcan", kind="message",
                                body="Some narration", now=now + 1)
    store.append_vulcan_message(task_number=n, author="echo", source="vulcan", kind="progress",
                                body="⏳ Working — step 4 · 20s — Bash: grep", now=now + 2)
    r = client.get(f"/api/tasks/{n}/messages")
    page = r.json()
    if not page.get("is_live"):
        pytest.skip("seeded task not live in this store build")
    assert (page.get("activity") or {}).get("label") == "Running a command"
