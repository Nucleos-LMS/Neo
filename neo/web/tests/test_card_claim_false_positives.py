"""The card-claim guard must not cry wolf, and must count every card kind.

The delivery pipeline appends "I described a card above but didn't actually
create one" when a reply claims a card and emitted none. Wordings that look
like such a claim but are not one:

* ``tap Send`` inside a future / conditional / generic sentence ("Nothing is
  sent until you tap Send", "Drafts come back as cards and you tap Send",
  "When the draft is ready you'll get a card ... and you tap Send");
* ``card there`` about a CREDIT card ("is now the only card there");
* a reply that really emitted a [SECRET_CARD]: the guard must count every
  kind, not only draft and connect cards.

People learn to ignore a warning that is wrong, so none of these may set it
off. The sentences below are invented examples of each wording.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.routes.tasks import _claims_a_card  # noqa: E402


@pytest.mark.parametrize("text", [
    # future / conditional: the card does not exist YET, and the text says so
    "It's still the same draft, and nothing is sent until you tap Send.",
    "When the job finishes, I'll post it here as a card. Nothing goes out until you tap Send.",
    "Nothing gets sent. When the draft is ready you'll get a card in this thread and you tap Send.",
    "Nothing sends until you tap Send on the card.",
    "Monday's draft will still wait for you to tap Send.",
    # generic description of how Neo works (an intro message)
    "1. **Email.** I can find any thread and draft replies in your voice. "
    "Drafts come back as cards and you tap Send.",
    "For now: you reply in the email thread, I write the replies, and you tap Send on the card.",
    # an EXISTING card, described
    "The other item is still open, and its reply is still waiting for you to tap Send.",
    # a credit card, not an approval card
    "The test profile: the test card is now the only card there, and the old one is gone.",
])
def test_future_generic_and_credit_card_sentences_are_not_claims(text):
    assert not _claims_a_card(text), text


@pytest.mark.parametrize("text", [
    # still caught: an imperative to tap Send RIGHT NOW is a claim a card is there
    "Tap Send when you're happy with it.",
    "Looks good to me. Hit Send to go.",
    "Just press the Send button below.",
])
def test_imperative_send_is_still_a_claim(text):
    assert _claims_a_card(text), text


def test_the_guard_counts_secret_cards_and_every_parsed_kind():
    """Pin the wiring: a reply that emitted a SECRET_CARD did emit a card.
    The guard must ask one question — did this turn parse ANY card? — not
    list two of the three kinds by hand."""
    src = (Path(__file__).resolve().parents[3] / "neo" / "web" / "routes" / "tasks.py").read_text()
    body = src[src.index("def _deliver_neo_reply("):]
    guard = body[body.index("A REPLY THAT CLAIMS A CARD MUST HAVE ONE"):]
    guard = guard[:guard.index('log.info(\n        "deliver task=')]
    assert "secret_cards" in guard, "secret cards must count as emitted cards"


# --- the pipeline: tell the turn, don't just apologise ----------------------

class _Store:
    def __init__(self):
        self.appended = []

    def append_vulcan_message(self, **kw):
        self.appended.append(kw)
        return len(self.appended)

    def list_vulcan_messages(self, tn, since_id=0):
        return []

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


TASK = {"task_number": 7, "owner_email": "owner@example.com"}
LIE = "Everything is ready. Here's the card."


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


def test_a_real_missing_card_wakes_the_turn_to_reemit_it(pipeline, monkeypatch):
    from neo.core import auto_continue
    calls = []

    def _fake_schedule(task_number, **kw):
        calls.append((task_number, kw))
        return {"status": auto_continue.SCHEDULED, "id": 1}

    monkeypatch.setattr(auto_continue, "schedule", _fake_schedule)
    store = _Store()
    pipeline._deliver_neo_reply(store, dict(TASK), LIE, requester="owner@example.com")
    assert len(calls) == 1, "a claimed-but-missing card must wake the turn once"
    tn, kw = calls[0]
    assert tn == 7 and kw["user_email"] == "owner@example.com"
    d = auto_continue.directive(kw["reason"], extra=kw["extra"], closing=kw["closing"])
    assert "DRAFT_CARD" in d and "Here's the card." in d
    assert "neo detach" not in d, "a re-emit wake is not a foreground-limit wake"
    body = _bodies(store)
    assert "didn't actually create one" in body
    assert "re-creating it now" in body
    assert "Say \"" not in body


def test_when_no_wake_can_be_registered_the_plain_note_stands(pipeline, monkeypatch):
    from neo.core import auto_continue
    monkeypatch.setattr(auto_continue, "schedule",
                        lambda *a, **kw: {"status": auto_continue.EXHAUSTED,
                                          "chain_max": 3, "spent": 3})
    store = _Store()
    pipeline._deliver_neo_reply(store, dict(TASK), LIE)
    body = _bodies(store)
    assert "nothing to tap yet" in body and "re-creating" not in body


def test_a_false_alarm_reply_is_delivered_untouched(pipeline, monkeypatch):
    from neo.core import auto_continue
    calls = []
    monkeypatch.setattr(auto_continue, "schedule",
                        lambda *a, **kw: calls.append(1) or {"status": "scheduled"})
    store = _Store()
    text = "The job is drafting it now. Nothing goes out until you tap Send."
    pipeline._deliver_neo_reply(store, dict(TASK), text)
    assert calls == []
    assert "didn't actually create one" not in _bodies(store)
