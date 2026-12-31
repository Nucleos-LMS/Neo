"""Sending a card's email must not break its own attachment chip.

Without this, opening an attachment on a card returns a 404 right after the
card is sent.

Graph consumes a draft id at send. The message leaves Drafts and reappears in
Sent Items under a brand-new id, so every attachment call that still uses the
draft id asks for an object that no longer exists. The send is what broke the
chip, which is why it read as a fluke rather than a rule: it happens to every
email card, always, the moment it goes out.

The conversation id survives the send, so the sent copy resolves from it.
"""

import json

from neo.web.routes.api import (
    _conversation_for_draft,
    _readable_message_id,
    _resolve_sent_message_id,
)

DRAFT_ID = "AAMkAD-draft-id-consumed-at-send="
SENT_ID = "AAMkAD-sent-items-copy-new-id="
CONV = "AAQkADAwMDAwMDAwLTAwMDAtMDAwMC0wMDAwLTAwMDAwMDAwMDAwMAAQ="


class FakeBase:
    """Minimal store seam: one draft row, one reply-watch row."""

    def __init__(self, meta: dict, watch: dict | None = None):
        self.meta = dict(meta)
        self.watch = watch
        self.writes: list[dict] = []

    def get_vulcan_draft(self, task_number, draft_id):
        return {"draft_meta_json": json.dumps(self.meta)}

    def email_reply_watch_for_task(self, task_number):
        return self.watch

    def update_vulcan_draft(self, task_number, draft_id, draft_meta_json=None):
        self.meta = json.loads(draft_meta_json)
        self.writes.append(self.meta)


class FakeGraph:
    """Answers the sentitems-by-conversation query and counts the calls."""

    def __init__(self, value=None):
        self.value = [{"id": SENT_ID}] if value is None else value
        self.calls = 0

    def _graph_call(self, method, path, **kw):
        self.calls += 1
        assert method == "GET"
        assert "sentitems" in path
        return {"value": self.value}


def test_live_draft_still_uses_the_draft_id():
    """Before the send nothing changes — no Graph call, no resolution."""
    base = FakeBase({"draft_id": DRAFT_ID, "type": "email"})
    g = FakeGraph()
    assert _readable_message_id(base, 2862, "card", g) == DRAFT_ID
    assert g.calls == 0


def test_sent_card_resolves_the_sent_copy():
    """The bug: after send, reads must go to the Sent Items id."""
    base = FakeBase(
        {"draft_id": DRAFT_ID, "type": "email", "sent": True},
        watch={"conversation_id": CONV},
    )
    assert _readable_message_id(base, 2862, "card", FakeGraph()) == SENT_ID


def test_resolution_is_cached_on_the_row():
    """One Graph call per card, ever — the answer persists in meta."""
    base = FakeBase(
        {"draft_id": DRAFT_ID, "type": "email", "sent": True},
        watch={"conversation_id": CONV},
    )
    g = FakeGraph()
    _readable_message_id(base, 2862, "card", g)
    assert base.meta["sent_message_id"] == SENT_ID
    assert base.meta["conversation_id"] == CONV
    assert _readable_message_id(base, 2862, "card", g) == SENT_ID
    assert g.calls == 1, "cached id must not re-query Graph"


def test_conversation_from_meta_beats_the_watch_table():
    """Sends stamp the conversation on the row; watches expire in two weeks."""
    base = FakeBase({"conversation_id": CONV}, watch={"conversation_id": "stale"})
    assert _conversation_for_draft(base, 2862, base.meta) == CONV


def test_expired_watch_still_answers_for_old_cards():
    """Cards sent before the stamp existed have only the watch row left."""
    base = FakeBase({}, watch={"conversation_id": CONV, "active": False})
    assert _conversation_for_draft(base, 2862, {}) == CONV


def test_unresolvable_send_falls_back_not_crashes():
    """No conversation, no match, no Graph — keep the old id, never invent one."""
    meta = {"draft_id": DRAFT_ID, "type": "email", "sent": True}
    assert _readable_message_id(FakeBase(meta), 2862, "card", None) == DRAFT_ID
    assert _readable_message_id(
        FakeBase(meta, watch={"conversation_id": CONV}), 2862, "card",
        FakeGraph(value=[]),
    ) == DRAFT_ID


def test_graph_failure_is_not_a_500():
    """A dead chip beats a broken page."""

    class Boom(FakeGraph):
        def _graph_call(self, *a, **kw):
            raise RuntimeError("Graph 503")

    base = FakeBase(
        {"draft_id": DRAFT_ID, "sent": True}, watch={"conversation_id": CONV},
    )
    assert _resolve_sent_message_id(base, 2862, "card", base.meta, Boom()) is None


def test_synthetic_draft_ids_stay_unresolvable():
    """A card composed at send time has no provider message at all."""
    base = FakeBase({"draft_id": "emailreply-2862", "sent": True})
    assert _readable_message_id(base, 2862, "emailreply-2862", FakeGraph()) is None
