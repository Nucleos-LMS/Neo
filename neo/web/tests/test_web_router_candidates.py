"""The web router must be able to match a thread by what was SAID in it.

A question such as "What happened to the thread doing my sample photo bot?"
must offer the right thread even when its summary has drifted to another
topic. Candidates that carry only a one-line summary, and only the 50 newest,
miss it. These pin that the
candidate set is built from message content and stays tenant-scoped.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import storage  # noqa: E402
from neo.core import topic_router  # noqa: E402

ME = "owner@example.com"
OTHER = "someone@example.com"
MSG = "What happened to the thread doing my Sample Photos bot for reports?"


def _task(st, n, owner, summary, first="New conversation"):
    num, _ = st.get_or_create_task(
        thread_ts=f"t-{n}", session_uuid=f"s-{n}", conversation_id=f"c-{n}",
        local_task_id=str(n), user_message=first, now=int(time.time()) + n,
        task_kind="dm_claude", owner_email=owner)
    st.update_task(num, summary=summary)
    return num


@pytest.fixture()
def st(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", ME)
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    return storage.Store(tmp_path / "state.db")


def _say(st, n, author, body):
    st.append_vulcan_message(task_number=n, author=author, source="vulcan", now=int(time.time()),
                             body=body)


def test_match_found_only_through_message_content_and_beyond_recent_50(st):
    target = _task(st, 1, ME, "monthly report sweep plus cleanup")
    _say(st, target, ME, "Build a Sample Photos filer for reports and screenshots")
    # 60 newer unrelated tasks push the target out of the 50 most recent.
    for i in range(2, 62):
        _task(st, i, ME, f"unrelated work {i}")
    scoped = st.for_owner(ME)
    assert target not in {t["task_number"] for t in scoped.list_recent_tasks(limit=50)}
    cands = topic_router.build_web_candidates(scoped, MSG, exclude_task=999)
    by_id = {c["thread_id"]: c for c in cands}
    assert str(target) in by_id
    digest = " ".join(m["text"] for m in by_id[str(target)]["recent_messages"])
    assert "Sample Photos" in digest
    # the summary alone (what the router used to see) says nothing about Photos
    assert "Photos" not in by_id[str(target)]["summary"]


def test_other_owners_tasks_never_become_candidates(st):
    mine = _task(st, 1, ME, "my thing")
    theirs = _task(st, 2, OTHER, "Sample Photos reports")
    _say(st, theirs, OTHER, "Sample Photos bot for reports, private")
    cands = topic_router.build_web_candidates(st.for_owner(ME), MSG)
    ids = {c["thread_id"] for c in cands}
    assert str(theirs) not in ids and str(mine) in ids


def test_current_task_excluded_and_agent_rows_not_in_digest(st):
    a = _task(st, 1, ME, "alpha")
    b = _task(st, 2, ME, "beta")
    _say(st, a, "echo", "agent narration Sample Photos")
    cands = topic_router.build_web_candidates(st.for_owner(ME), MSG, exclude_task=b)
    ids = {c["thread_id"] for c in cands}
    assert str(b) not in ids
    ca = next(c for c in cands if c["thread_id"] == str(a))
    assert all("agent narration" not in m["text"] for m in ca["recent_messages"]
               if not m["text"].startswith("[matched"))
