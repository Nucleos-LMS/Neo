"""The per-viewer draft body (neo/web/draft_voice.py).

In a shared thread one draft card is seen by several people and goes out as
whoever taps Send. A body written for one of them routinely makes first-person
claims only that person can make -- "I spoke with Drew last week" -- so handing
it to a second person with a new signature has them claiming the first one's
actions, in outbound mail, one tap from leaving. These tests pin the three
things that keeps safe:

  * the rewrite moves those claims onto the author BY NAME (the super admin:
    "2 is the best step"),
  * a card never waits on a model call and never renders empty: the attributed
    relay is written down and returned immediately,
  * an edit to the proposal invalidates a stale rewrite rather than sending
    last version's text as though it were current.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT), str(_REPO_ROOT / "neo" / "web")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.web import draft_voice  # noqa: E402
from neo.core.storage import Store  # noqa: E402

BODY = ("Hi Jim,\n\nI spoke with Drew last week and he's on board. "
        "I'll get the SOW over by Friday.\n\nThanks,\nAlex")


@pytest.fixture()
def store(tmp_path):
    return Store(tmp_path / "state.db")


def test_relay_names_the_author_and_claims_nothing():
    """The fallback cannot put a word in the sender's mouth, which is the
    whole reason it is safe to show before the rewrite lands."""
    out = draft_voice.relay_body(BODY, authored_for="alex@example.com")
    assert out.startswith("Alex asked me to pass this along:")
    assert BODY.strip() in out


def test_viewer_gets_a_body_immediately_without_a_model_call(store):
    """A thread load must not block on a rewrite. The relay is returned AND
    written down, because the send path reads the same row -- what the person
    read is what leaves."""
    body, voice = draft_voice.body_for_viewer(
        store, task_number=7, draft_id="d1", viewer_email="finley@example.com",
        authored_for="alex@example.com", body=BODY, background=False,
    )
    assert voice == "relay"
    assert "Alex asked me to pass this along" in body
    stored = store.get_draft_materialization(7, "d1", "finley@example.com")
    assert stored["body"] == body
    assert stored["voice"] == "relay"


def test_a_landed_rewrite_is_reused_not_recomputed(store):
    """Once the background rewrite lands it is what the card and the send
    both use, for every later load."""
    store.put_draft_materialization(
        7, "d1", "finley@example.com",
        body="Alex spoke with Drew last week.", voice="revoiced",
        source_hash=store.draft_body_hash(BODY),
    )
    body, voice = draft_voice.body_for_viewer(
        store, task_number=7, draft_id="d1", viewer_email="finley@example.com",
        authored_for="alex@example.com", body=BODY, background=False,
    )
    assert voice == "revoiced"
    assert body == "Alex spoke with Drew last week."


def test_editing_the_proposal_invalidates_a_stale_rewrite(store):
    """The hazard the source_hash exists for: a rewrite of the PREVIOUS body
    must not be served as though it were the current one."""
    store.put_draft_materialization(
        7, "d1", "finley@example.com", body="Stale rewrite.", voice="revoiced",
        source_hash=store.draft_body_hash("an older body"),
    )
    body, voice = draft_voice.body_for_viewer(
        store, task_number=7, draft_id="d1", viewer_email="finley@example.com",
        authored_for="alex@example.com", body=BODY, background=False,
    )
    assert voice == "relay"
    assert "Stale rewrite." not in body


def test_revoice_refuses_the_cases_that_cannot_be_a_rewrite(monkeypatch):
    """Same person, empty body, or a body long enough to be a document: None,
    so the caller keeps the original rather than mangling it."""
    monkeypatch.setattr(draft_voice.intelligence, "configured", lambda **kw: True)
    called = []
    monkeypatch.setattr(draft_voice.intelligence, "complete",
                        lambda *a, **k: called.append(1) or "x")
    assert draft_voice.revoice(BODY, authored_for="a@x.com", sending_as="a@x.com") is None
    assert draft_voice.revoice("", authored_for="a@x.com", sending_as="b@x.com") is None
    assert draft_voice.revoice("z" * 9000, authored_for="a@x.com",
                               sending_as="b@x.com") is None
    assert not called


def test_a_rewrite_that_grew_into_a_new_email_is_refused(monkeypatch):
    """The model writing its own message is a worse failure than no rewrite:
    nobody composed that text and it is addressed to a customer."""
    monkeypatch.setattr(draft_voice.intelligence, "configured", lambda **kw: True)
    monkeypatch.setattr(draft_voice.intelligence, "complete",
                        lambda *a, **k: "Dear Jim, " + ("padding. " * 300))
    assert draft_voice.revoice(BODY, authored_for="alex@example.com",
                               sending_as="finley@example.com") is None


def test_the_rewrite_never_ships_an_em_dash(monkeypatch):
    """Alex's standing tone rule, enforced after the model rather than hoped
    for in the prompt."""
    monkeypatch.setattr(draft_voice.intelligence, "configured", lambda **kw: True)
    monkeypatch.setattr(draft_voice.intelligence, "complete",
                        lambda *a, **k: "Alex spoke with Drew — he's on board.")
    out = draft_voice.revoice(BODY, authored_for="alex@example.com",
                              sending_as="finley@example.com")
    assert "—" not in out and "–" not in out


def test_a_model_failure_leaves_the_relay_standing(store, monkeypatch):
    """None out of the model is the common case (no key, a timeout, a
    refusal). The card keeps a body that claims nothing."""
    monkeypatch.setattr(draft_voice, "revoice", lambda *a, **k: None)
    body, voice = draft_voice.body_for_viewer(
        store, task_number=7, draft_id="d1", viewer_email="v@example.com",
        authored_for="alex@example.com", body=BODY, background=True,
    )
    assert voice == "relay"
    assert "Alex asked me to pass this along" in body


def test_a_relay_is_served_again_but_the_rewrite_is_retried(store, monkeypatch):
    """A model call fails transiently. Freezing the relay forever over one
    timeout would mean a card that can never say more than "asked me to pass
    this along" -- so the stored text is served (stable, and what the send
    path reads) while the rewrite is attempted again behind it."""
    store.put_draft_materialization(
        7, "d1", "v@example.com", body="A asked me to pass this along.",
        voice="relay", source_hash=store.draft_body_hash(BODY),
    )
    tries = []
    monkeypatch.setattr(draft_voice, "_start_revoice",
                        lambda *a, **k: tries.append(1))
    body, voice = draft_voice.body_for_viewer(
        store, task_number=7, draft_id="d1", viewer_email="v@example.com",
        authored_for="alex@example.com", body=BODY,
    )
    assert (body, voice) == ("A asked me to pass this along.", "relay")
    assert tries == [1]
