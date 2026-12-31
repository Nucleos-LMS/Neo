"""The card-claim guard must not misfire, and must never script the user.

The pinned context said "STILL AWAITING A TAP:
<ids> - do not re-emit these, they are already on screen". The reply
obeyed and pointed at one of those cards ("the card is ready for you to
tap"), and the claim guard appended "I described a card above but didn't
actually create one ... Say 'make the card'". Two defects:

1. A claim about a card that IS on screen is true, not a false claim.
2. Telling the user what to say is wrong: no footer may tell the user what
   to type.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))


class _Store:
    def __init__(self, messages=None):
        self.appended = []
        self._messages = messages or []

    def append_vulcan_message(self, **kw):
        self.appended.append(kw)
        return len(self.appended)

    def list_vulcan_messages(self, tn, since_id=0):
        return list(self._messages)

    def update_task(self, *a, **kw):
        return None

    def apply_turn_meta(self, *a, **kw):
        return None

    def set_ai_title(self, *a, **kw):
        return None

    def set_message_turn_tools(self, *a, **kw):
        return None

    def get_connection_runtime(self, slug):
        return None


PENDING = [{
    "id": 1, "kind": "draft", "draft_id": "selfmod--x-2026-11-10",
    "draft_meta_json": json.dumps({"type": "selfmod", "branch": "selfmod/x"}),
}]

TASK = {"task_number": 3625, "owner_email": "avery@org7.example"}
CLAIM = "The check passed, so the card is ready for you to tap Approve & ship."


@pytest.fixture
def pipeline(monkeypatch):
    from neo.web.routes import tasks as tasks_mod
    monkeypatch.setattr(tasks_mod, "mirror_to_channels",
                        lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(tasks_mod, "_hold_group_posts",
                        lambda *a, **kw: set(), raising=False)
    return tasks_mod


def _bodies(store):
    return "".join(a.get("body", "") for a in store.appended
                   if a.get("kind") in (None, "message"))


def test_claim_about_a_card_already_on_screen_is_not_flagged(pipeline):
    store = _Store(PENDING)
    assert pipeline._claims_a_card(CLAIM), "fixture must trip the matcher"
    pipeline._deliver_neo_reply(store, dict(TASK), CLAIM)
    body = _bodies(store)
    assert "didn't actually" not in body
    assert "make the card" not in body


def test_claim_with_no_card_anywhere_is_still_flagged_without_scripting(pipeline):
    store = _Store([])
    pipeline._deliver_neo_reply(store, dict(TASK), CLAIM)
    body = _bodies(store)
    assert "didn't actually create one" in body, "the earlier guard must stand"
    assert "make the card" not in body
    assert "Say \"" not in body, "a footer must never tell the user what to type"


def test_guard_and_pinned_block_share_one_status_rule(pipeline):
    from neo.core.context_compact import _card_lines
    _l, pending = _card_lines(PENDING)
    assert pending, "fixture must look pending to the pinned block"
    assert pipeline._thread_has_pending_card(_Store(PENDING), 1) is True
    assert pipeline._thread_has_pending_card(_Store([]), 1) is False


def test_unreadable_thread_keeps_guarding(pipeline):
    class _Broken(_Store):
        def list_vulcan_messages(self, tn, since_id=0):
            raise RuntimeError("db gone")
    assert pipeline._thread_has_pending_card(_Broken(), 1) is False
