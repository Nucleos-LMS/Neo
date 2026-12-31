"""Unit tests for the Buffer social-post draft-card send branch in
``neo.web.routes.tasks._send_task_draft``.

Option B: a buffer card's Send PUBLISHES the post LIVE via the owned Buffer
wrapper (``neo/domain/buffer.py``), not merely a Buffer draft. These tests
monkeypatch ``buffer.publish`` so nothing hits Buffer's API, and prove the
branch: channel resolution from meta, image pass-through, the sent flag, and
the failure surface. No live network, no create_app needed.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)


class FakeStore:
    """Minimal store: holds one draft row + records appended messages."""

    def __init__(self, meta: dict):
        self._meta = dict(meta)
        self.messages: list[str] = []
        self.updated: list[dict] = []

    def get_user(self, email):
        return {"email": email, "role": "owner"}

    def get_vulcan_draft(self, task_number, draft_id):
        return {"draft_id": draft_id, "draft_meta_json": json.dumps(self._meta)}

    def get_user(self, email):
        return {"email": email, "role": "member"}

    def update_vulcan_draft(self, task_number, draft_id, **kw):
        if "draft_meta_json" in kw:
            self._meta = json.loads(kw["draft_meta_json"])
        self.updated.append(kw)
        return True

    def append_vulcan_message(self, **kw):
        self.messages.append(kw.get("body", ""))


@pytest.fixture()
def tasks_mod(monkeypatch):
    import neo.web.routes.tasks as tasks_mod

    # send_draft must exist (the dispatcher checks it before dtype), but the
    # buffer branch returns before using it.
    class _Bot:
        @staticmethod
        def send_draft(**_kw):  # pragma: no cover - buffer never reaches this
            raise AssertionError("buffer path must not call the email/slack sender")

    monkeypatch.setattr(tasks_mod, "_send_module", lambda: _Bot())
    return tasks_mod


def _patch_buffer(monkeypatch, calls: list, result=None, exc=None, links=None):
    from neo.domain import buffer as buffer_mod

    def fake_publish(text, **kwargs):
        calls.append({"text": text, **kwargs})
        if exc:
            raise exc
        return result if result is not None else [{"id": "post-1"}]

    monkeypatch.setattr(buffer_mod, "publish", fake_publish)
    # The permalink read-back is a second live call; stub it too so no test
    # reaches Buffer's API.
    monkeypatch.setattr(buffer_mod, "post_links", lambda posts, user=None: list(links or []))


def test_buffer_send_publishes_to_selected_channels(tasks_mod, monkeypatch):
    meta = {
        "type": "buffer",
        "channels": ["linkedin", "x"],
        "body": "A sample post. Nothing more.",
        "image": "https://example.com/hero.png",
        "draft_id": "buffer-abc",
    }
    store = FakeStore(meta)
    calls: list = []
    _patch_buffer(monkeypatch, calls, result=[{"id": "p1"}, {"id": "p2"}])

    res = tasks_mod._send_task_draft(
        store=store, task={"task_number": 7}, draft_id="buffer-abc", sender_email="alex@example.com"
    )

    assert res["ok"] is True
    assert res["buffer_post_ids"] == ["p1", "p2"]
    assert len(calls) == 1
    assert calls[0]["text"] == "A sample post. Nothing more."
    assert calls[0]["services"] == ["linkedin", "x"]
    assert calls[0]["image_urls"] == ["https://example.com/hero.png"]
    # Immediate publish (no scheduled_at) → shareNow.
    assert calls[0].get("scheduled_at") is None
    # Marked sent + a confirmation message was appended.
    assert store._meta["sent"] is True
    assert store._meta["buffer_post_ids"] == ["p1", "p2"]
    assert any("Published" in m for m in store.messages)


def test_buffer_send_records_the_live_permalinks(tasks_mod, monkeypatch):
    """A published card should LINK to the posts it claims it made. createPost
    has no permalink yet, so the branch reads them back and writes them onto
    the card (the card renders them under the Published pill)."""
    store = FakeStore({"type": "buffer", "channels": ["linkedin"],
                       "body": "Hiring.", "draft_id": "buffer-abc"})
    _patch_buffer(monkeypatch, [], result=[{"id": "p1"}],
                  links=[{"service": "linkedin", "url": "https://li/1", "id": "p1"}])

    assert tasks_mod._send_task_draft(
        store=store, task={"task_number": 7}, draft_id="buffer-abc", sender_email="alex@example.com")["ok"] is True
    assert store._meta["buffer_post_links"] == [
        {"service": "linkedin", "url": "https://li/1", "id": "p1"}]


def test_buffer_send_survives_a_permalink_read_back_failure(tasks_mod, monkeypatch):
    """The post is already live by then — a failed read-back costs the links,
    never the send."""
    from neo.domain import buffer as buffer_mod

    store = FakeStore({"type": "buffer", "channels": ["linkedin"],
                       "body": "Hiring.", "draft_id": "buffer-abc"})
    _patch_buffer(monkeypatch, [], result=[{"id": "p1"}])
    monkeypatch.setattr(buffer_mod, "post_links", lambda posts, user=None: (_ for _ in ()).throw(
        RuntimeError("buffer read-back down")))

    assert tasks_mod._send_task_draft(
        store=store, task={"task_number": 7}, draft_id="buffer-abc", sender_email="alex@example.com")["ok"] is True
    assert store._meta["sent"] is True
    assert "buffer_post_links" not in store._meta


def test_buffer_send_scheduled_queues_in_buffer(tasks_mod, monkeypatch):
    """With scheduled_at, the post is created in Buffer's queue (customScheduled)
    rather than published now: it is NOT marked sent, it IS marked
    buffer_scheduled, and the scheduled_at is passed through to the wrapper."""
    meta = {
        "type": "buffer",
        "channels": ["linkedin"],
        "body": "A sample post. Nothing more.",
        "draft_id": "buffer-sched",
    }
    store = FakeStore(meta)
    calls: list = []
    _patch_buffer(monkeypatch, calls,
                  result=[{"id": "p9", "dueAt": "2026-07-14T13:00:00.000Z"}])

    res = tasks_mod._send_task_draft(
        store=store, task={"task_number": 7}, draft_id="buffer-sched", sender_email="alex@example.com",
        scheduled_at="2026-07-14T13:00:00Z",
    )

    assert res["ok"] is True
    assert calls[0]["scheduled_at"] == "2026-07-14T13:00:00Z"
    assert store._meta.get("sent") is not True      # NOT published
    assert store._meta["buffer_scheduled"] is True
    assert store._meta["buffer_post_ids"] == ["p9"]
    assert any("Scheduled" in m for m in store.messages)


def test_buffer_scheduled_reentry_is_idempotent(tasks_mod, monkeypatch):
    """A stray re-entry on a draft already queued in Buffer (buffer_scheduled +
    post ids) must NOT publish again."""
    store = FakeStore(
        {
            "type": "buffer",
            "channels": ["linkedin"],
            "body": "hi",
            "draft_id": "buffer-sq",
            "buffer_scheduled": True,
            "buffer_post_ids": ["p1"],
        }
    )
    calls: list = []
    _patch_buffer(monkeypatch, calls)
    res = tasks_mod._send_task_draft(
        store=store, task={"task_number": 1}, draft_id="buffer-sq", sender_email="alex@example.com"
    )
    assert res == {"ok": True}
    assert not calls  # never re-published


def test_buffer_send_no_channels_is_400(tasks_mod, monkeypatch):
    store = FakeStore({"type": "buffer", "body": "hi", "draft_id": "buffer-x"})
    calls: list = []
    _patch_buffer(monkeypatch, calls)
    res = tasks_mod._send_task_draft(
        store=store, task={"task_number": 1}, draft_id="buffer-x", sender_email="alex@example.com"
    )
    assert res["status"] == 400
    assert not calls  # never called Buffer


def test_buffer_send_no_body_is_400(tasks_mod, monkeypatch):
    store = FakeStore({"type": "buffer", "channels": ["linkedin"], "draft_id": "buffer-y"})
    calls: list = []
    _patch_buffer(monkeypatch, calls)
    res = tasks_mod._send_task_draft(
        store=store, task={"task_number": 1}, draft_id="buffer-y", sender_email="alex@example.com"
    )
    assert res["status"] == 400
    assert not calls


def test_buffer_send_publish_failure_is_502(tasks_mod, monkeypatch):
    store = FakeStore(
        {"type": "buffer", "channels": ["facebook"], "body": "hi", "draft_id": "buffer-z"}
    )
    calls: list = []
    _patch_buffer(monkeypatch, calls, exc=RuntimeError("buffer 500"))
    res = tasks_mod._send_task_draft(
        store=store, task={"task_number": 1}, draft_id="buffer-z", sender_email="alex@example.com"
    )
    assert res["status"] == 502
    assert store._meta.get("sent") is not True  # not marked sent on failure


def test_buffer_send_already_sent_is_idempotent(tasks_mod, monkeypatch):
    """A re-entry on an already-published buffer draft (e.g. published now AND
    scheduled, so poll_scheduled_sends fires it again) must NOT re-publish —
    double-posting to the socials is irreversible."""
    store = FakeStore(
        {
            "type": "buffer",
            "channels": ["linkedin"],
            "body": "hi",
            "draft_id": "buffer-dup",
            "sent": True,
        }
    )
    calls: list = []
    _patch_buffer(monkeypatch, calls)
    res = tasks_mod._send_task_draft(
        store=store, task={"task_number": 1}, draft_id="buffer-dup", sender_email="alex@example.com"
    )
    assert res == {"ok": True, "already_sent": True}
    assert not calls  # never re-published


def test_buffer_send_single_service_field(tasks_mod, monkeypatch):
    """A card that names just one channel via `service` still resolves."""
    store = FakeStore(
        {"type": "buffer", "service": "linkedin", "body": "hi", "draft_id": "buffer-s"}
    )
    calls: list = []
    _patch_buffer(monkeypatch, calls)
    res = tasks_mod._send_task_draft(
        store=store, task={"task_number": 1}, draft_id="buffer-s", sender_email="alex@example.com"
    )
    assert res["ok"] is True
    assert calls[0]["services"] == ["linkedin"]
