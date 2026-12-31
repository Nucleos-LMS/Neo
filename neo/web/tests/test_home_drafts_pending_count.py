"""Home's "N drafts to review" counts only cards that still want a tap
(user sweep, item 24: Home showed 1,277).

Progress bars, browser viewers, pane cards, dismissed cards, superseded cards
and cards whose newest row is sent all ride ``kind='draft'`` rows; none of
them is a draft to review."""
from __future__ import annotations

import json
import time

import pytest

from neo.core.storage import Store

OWNER = "owner@example.com"


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", OWNER)
    return Store(tmp_path / "state.db")


def _task(store, owner=OWNER, i=0):
    n, _ = store.get_or_create_task(
        thread_ts=f"thr-{owner}-{i}", session_uuid=f"s-{i}",
        conversation_id=f"c-{i}", local_task_id=str(i),
        user_message="x", now=int(time.time()), owner_email=owner,
    )
    return n


def _card(store, task, draft_id, **meta):
    store.append_vulcan_message(
        task_number=task, author="echo", source="vulcan", kind="draft",
        draft_id=draft_id, draft_meta_json=json.dumps(meta),
        now=int(time.time()),
    )


def _count(store, monkeypatch, email=OWNER):
    import neo.web.neo_aggregator as agg
    monkeypatch.setattr(agg, "unified_tasks", lambda **kw: {"rows": [], "errors": []})
    return agg.home_summary(store=store, user_email=email)["drafts_pending"]


def test_only_cards_awaiting_a_tap_count(store, monkeypatch):
    t = _task(store)
    _card(store, t, "email-1", type="email", to=["a@example.com"])  # counts
    _card(store, t, "slack-1", type="slack", body="hi")             # counts
    _card(store, t, "email-1", type="email", to=["a@example.com"])  # same id, once
    _card(store, t, "progress-1", type="progress", file="f.json")
    _card(store, t, "browser-1", type="browser", run="r")
    _card(store, t, "pane-1", type="pane", tab="t")
    _card(store, t, "email-2", type="email", to=["b@example.com"])
    _card(store, t, "email-2", type="email", dismissed=True)        # dismissed
    _card(store, t, "email-3", type="email", to=["c@example.com"])
    _card(store, t, "email-3", type="email", sent=True)             # sent
    _card(store, t, "email-4", type="email", to=["d@example.com"])
    _card(store, t, "email-5", type="email", supersedes=["email-4"])  # counts; retires 4
    assert _count(store, monkeypatch) == 3


def test_other_owners_drafts_do_not_count(store, monkeypatch):
    mine = _task(store, OWNER, 1)
    theirs = _task(store, "member@example.com", 2)
    _card(store, mine, "e-mine", type="email")
    _card(store, theirs, "e-theirs", type="email")
    assert _count(store, monkeypatch) == 1
    assert _count(store, monkeypatch, "member@example.com") == 1
