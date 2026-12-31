"""A card settles when ECHO did the outward action, not just when a human taps.

When a turn published straight through ``buffer.publish``, the Buffer
cards already in the thread knew nothing about it and stayed armed. A later
tap then sent the same text to the same channels, and Buffer's duplicate
guard came back as a red error under the card. The cards should simply
report as sent.

Pins the contract:
  1. ``Store.settle_matching_draft_cards`` flips an unsent card of the right
     type whose body is exactly what went out, and merges the live post ids /
     permalinks onto it.
  2. It does NOT touch a different body, a different card type, an
     already-sent card, or one a newer revision superseded.
  3. ``sent=False`` records the queue bookkeeping without claiming the post
     is live (a Buffer-scheduled post).
  4. ``buffer.publish`` settles this turn's card by itself — and a publish
     still succeeds when the bookkeeping can't reach a store at all.
  5. ``current_task_number`` reads the turn's env, then the workspace path.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


from neo.core.storage import Store  # noqa: E402


POST = "Our new release is out. https://www.example.com/news"


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "state.db")


def _task(store: Store, thread_ts: str = "web-abc123") -> int:
    tn, _ = store.get_or_create_task(
        thread_ts=thread_ts, session_uuid="u1", conversation_id=None,
        local_task_id=None, user_message="post it", now=1,
    )
    return tn


def _card(store: Store, tn: int, draft_id: str, meta: dict) -> None:
    store.append_vulcan_message(
        task_number=tn, author="echo", source="vulcan", kind="draft",
        draft_id=draft_id, draft_meta_json=json.dumps(meta), now=1,
    )


def _meta(store: Store, tn: int, draft_id: str) -> dict:
    row = store.get_vulcan_draft(tn, draft_id)
    return json.loads(row["draft_meta_json"])


def test_settles_the_card_whose_body_went_out(store):
    tn = _task(store)
    _card(store, tn, "buffer-news", {
        "type": "buffer", "channels": ["linkedin"], "body": POST})

    settled = store.settle_matching_draft_cards(
        tn, card_type="buffer", body=POST,
        updates={"buffer_post_ids": ["p1"],
                 "buffer_post_links": [{"service": "linkedin", "url": "https://li/1"}]},
    )

    assert settled == ["buffer-news"]
    meta = _meta(store, tn, "buffer-news")
    assert meta["sent"] is True
    assert meta["sent_at"] > 0
    assert meta["sent_by"] == "echo"          # the turn did it, not a tap
    assert meta["buffer_post_ids"] == ["p1"]
    assert meta["buffer_post_links"][0]["url"] == "https://li/1"


def test_settles_every_card_carrying_that_exact_text(store):
    """The short copy goes to X and Facebook as two cards — both are done."""
    tn = _task(store)
    _card(store, tn, "buffer-x", {"type": "buffer", "channels": ["x"], "body": POST})
    _card(store, tn, "buffer-fb", {"type": "buffer", "channels": ["facebook"], "body": POST})

    assert sorted(store.settle_matching_draft_cards(
        tn, card_type="buffer", body=POST)) == ["buffer-fb", "buffer-x"]


def test_leaves_alone_what_did_not_go_out(store):
    tn = _task(store)
    _card(store, tn, "other-text", {"type": "buffer", "body": "a different post"})
    _card(store, tn, "other-type", {"type": "slack", "body": POST})
    _card(store, tn, "already", {"type": "buffer", "body": POST, "sent": True,
                                 "sent_at": 5, "sent_by": "human"})
    _card(store, tn, "superseded", {"type": "buffer", "body": POST,
                                    "superseded_by": "buffer-v2"})

    assert store.settle_matching_draft_cards(tn, card_type="buffer", body=POST) == []
    # the human's send is history and keeps its own provenance
    assert _meta(store, tn, "already")["sent_by"] == "human"
    assert _meta(store, tn, "already")["sent_at"] == 5
    assert "sent" not in _meta(store, tn, "other-text")


def test_whitespace_differences_still_match(store):
    """Neo re-types the body into the publish call; a reflowed newline is the
    same post, a different sentence is not."""
    tn = _task(store)
    _card(store, tn, "buffer-a", {"type": "buffer", "body": "line one\n\nline two"})

    assert store.settle_matching_draft_cards(
        tn, card_type="buffer", body="line one\nline two") == ["buffer-a"]


def test_scheduled_records_the_queue_without_claiming_it_is_live(store):
    tn = _task(store)
    _card(store, tn, "buffer-later", {"type": "buffer", "body": POST})

    store.settle_matching_draft_cards(
        tn, card_type="buffer", body=POST, sent=False,
        updates={"buffer_scheduled": True, "buffer_post_ids": ["p9"]})

    meta = _meta(store, tn, "buffer-later")
    assert meta.get("sent") is None            # not published yet
    assert meta["buffer_scheduled"] is True    # but the re-entry guard is armed
    assert meta["buffer_post_ids"] == ["p9"]


def test_empty_body_settles_nothing(store):
    tn = _task(store)
    _card(store, tn, "buffer-a", {"type": "buffer", "body": ""})
    assert store.settle_matching_draft_cards(tn, card_type="buffer", body="") == []


# --- the turn context the wrapper reads ------------------------------------

def test_current_task_number_prefers_the_turn_env(monkeypatch):
    from neo.core import storage as storage_mod
    monkeypatch.setenv("ECHO_TASK_NUMBER", "3065")
    assert storage_mod.current_task_number() == 3065


def test_current_task_number_falls_back_to_the_workspace(monkeypatch, tmp_path):
    """The workspace directory name is the thread_ts, NOT the task number."""
    from neo.core import storage as storage_mod
    db = tmp_path / "state.db"
    tn = _task(Store(db), thread_ts="web-deadbeef")
    monkeypatch.delenv("ECHO_TASK_NUMBER", raising=False)
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    ws = tmp_path / "workspaces" / "thread-web-deadbeef" / "attachments"
    ws.mkdir(parents=True)
    monkeypatch.chdir(ws)

    assert storage_mod.current_task_number() == tn
    assert storage_mod.task_number_for_workspace(ws.parent) == tn
    assert storage_mod.task_number_for_workspace(tmp_path) is None


def test_no_task_context_is_none(monkeypatch, tmp_path):
    from neo.core import storage as storage_mod
    monkeypatch.delenv("ECHO_TASK_NUMBER", raising=False)
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "missing.db"))
    monkeypatch.chdir(tmp_path)
    assert storage_mod.current_task_number() is None


# --- buffer.publish settles its own card -----------------------------------

@pytest.fixture(autouse=True)
def _placeholder_buffer_token(monkeypatch, tmp_path):
    """BufferClient() loads its config before the stubbed publish runs. These
    tests used to pass only because a real (or CI placeholder) token sat at
    the legacy creds path; now that buffer resolves the creds dir through
    neo.core.paths, the suite's empty temp creds dir is what it sees. Give it
    a placeholder of its own -- never a real key."""
    from neo.domain import buffer as buffer_mod
    tok = tmp_path / "buffer_token.json"
    tok.write_text(json.dumps({"api_key": "test-placeholder"}))
    monkeypatch.setattr(buffer_mod, "TOKEN_FILE", tok)


def test_buffer_publish_settles_this_turns_card(monkeypatch, tmp_path):
    from neo.domain import buffer as buffer_mod

    db = tmp_path / "state.db"
    store = Store(db)
    tn = _task(store)
    _card(store, tn, "buffer-news", {
        "type": "buffer", "channels": ["linkedin"], "body": POST})

    monkeypatch.setenv("ECHO_TASK_NUMBER", str(tn))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setattr(
        buffer_mod.BufferClient, "publish",
        lambda self, text, **kw: [{"id": "p1", "status": "sent"}],
    )
    monkeypatch.setattr(
        buffer_mod, "post_links",
        lambda posts, user=None: [{"service": "linkedin", "url": "https://li/1", "id": "p1"}],
    )

    posts = buffer_mod.publish(POST, user="alex@example.com", services=["linkedin"])

    assert posts == [{"id": "p1", "status": "sent"}]
    meta = _meta(store, tn, "buffer-news")
    assert meta["sent"] is True
    assert meta["buffer_post_links"][0]["url"] == "https://li/1"


def test_buffer_publish_scheduled_does_not_claim_sent(monkeypatch, tmp_path):
    from neo.domain import buffer as buffer_mod

    db = tmp_path / "state.db"
    store = Store(db)
    tn = _task(store)
    _card(store, tn, "buffer-later", {"type": "buffer", "body": POST})

    monkeypatch.setenv("ECHO_TASK_NUMBER", str(tn))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setattr(
        buffer_mod.BufferClient, "publish",
        lambda self, text, **kw: [{"id": "p9", "dueAt": "2026-10-04T17:00:00Z"}],
    )

    buffer_mod.publish(POST, user="alex@example.com", services=["x"], scheduled_at="2026-10-04T17:00:00Z")

    meta = _meta(store, tn, "buffer-later")
    assert meta.get("sent") is None
    assert meta["buffer_scheduled"] is True
    assert meta["buffer_due_at"] == "2026-10-04T17:00:00Z"


def test_a_live_post_is_never_reported_failed_over_its_card(monkeypatch, tmp_path):
    """The post went out. Bookkeeping that can't reach a store must stay
    silent rather than raise through a successful publish."""
    from neo.domain import buffer as buffer_mod

    monkeypatch.setenv("ECHO_TASK_NUMBER", "4242")
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "nope.db"))
    monkeypatch.setattr(
        buffer_mod.BufferClient, "publish",
        lambda self, text, **kw: [{"id": "p1"}],
    )
    monkeypatch.setattr(
        buffer_mod, "post_links",
        lambda posts, user=None: (_ for _ in ()).throw(RuntimeError("buffer read-back down")),
    )

    assert buffer_mod.publish(POST, user="alex@example.com", services=["linkedin"]) == [{"id": "p1"}]


def _own_publish(monkeypatch, tmp_path, card, publish, **kw):
    """The turn publishes POST by itself; returns the card and the notes."""
    from neo.domain import buffer as buffer_mod

    db = tmp_path / "state.db"
    store = Store(db)
    tn = _task(store)
    _card(store, tn, "b1", {"type": "buffer", "channels": ["linkedin"], "body": POST, **card})
    monkeypatch.setenv("ECHO_TASK_NUMBER", str(tn))
    monkeypatch.setenv("NEO_STATE_DB", str(db))
    monkeypatch.setattr(buffer_mod.BufferClient, "publish", lambda self, text, **k: publish())
    monkeypatch.setattr(buffer_mod, "post_links", lambda posts, user=None: [])
    try:
        buffer_mod.publish(POST, user="alex@example.com", services=["linkedin"], **kw)
    except buffer_mod.BufferPartial:
        pass
    notes = [m["body"] for m in store.list_vulcan_messages(tn) if m.get("kind") != "draft"]
    return _meta(store, tn, "b1"), " ".join(n or "" for n in notes)


@pytest.mark.parametrize("plan", [
    {"buffer_scheduled": True, "buffer_post_ids": ["p0"]},
    {"buffer_part_planned": {"channels": ["c1"], "posts": ["p0"]}}])
def test_a_planned_card_keeps_its_plan_when_the_turn_posts_the_text(monkeypatch, tmp_path, plan):
    """"Published" on it would hide a post that still goes out a second time."""
    meta, notes = _own_publish(monkeypatch, tmp_path, plan, lambda: [{"id": "p1"}])
    assert not meta.get("sent") and plan.items() <= meta.items()
    assert "still goes out as well" in notes


@pytest.mark.parametrize("at", [None, "2999-01-01T00:00:00Z"])
def test_a_card_learns_which_channels_the_turn_reached(monkeypatch, tmp_path, at):
    from neo.domain.buffer import BufferPartial

    def publish():
        raise BufferPartial("full", [{"id": "p1"}], ["c1"], ["linkedin"])
    meta, _ = _own_publish(monkeypatch, tmp_path, {}, publish, scheduled_at=at)
    assert not meta.get("sent") and not meta.get("buffer_scheduled")
    assert meta["buffer_part_planned" if at else "buffer_part"] == {
        "channels": ["c1"], "posts": ["p1"]}
    assert meta.get("buffer_due_at") == at
