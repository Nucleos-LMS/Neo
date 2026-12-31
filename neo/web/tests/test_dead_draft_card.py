"""An email card whose draft does not exist must not render.

REAL FAILURE. Alex tried to add Gray to the Cc of an
email card and it went red with "Couldn't save". Nothing was wrong with the
card UI, the Graph token, or the Microsoft sign-in — the draft simply was not
there. The card carried a draft_id the MODEL had typed rather than one Outlook
issued:

    on the card   …rkb+EXAMPLEmailitem/aGVz…   ("+" and "/")
    every real id …rkb_EXAMPLEmailitem-aGVz…   ("_" and "-")

Graph message ids are URL-SAFE base64, so "+" and "/" never appear in one. All
100 drafts in the mailbox were scanned: no draft with that subject existed.
The card was a prop, and Send would have failed exactly the same way.

The galling part is that delivery ALREADY knew. The reconcile step fetches the
real draft to pull its authoritative To/Cc, so it had already received a 404
for this id — and logged it at info and rendered the card anyway. The one
component that knew the draft was fake said nothing. These tests pin the two
halves of the fix:

  1. Only a DEFINITIVE "no such message" kills a card. Graph 504s and token
     refreshes are routine (one hit during this very investigation) and must
     keep failing OPEN, or a blip would delete real work.
  2. A card whose id is definitively dead is dropped before it reaches the
     store, and the reply says so instead of pretending.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.routes.tasks import _graph_says_no_such_message  # noqa: E402

# Verbatim from Graph, probed against the live mailbox.
DEAD_ID_404 = (
    'Graph GET /me/messages/AAMk…%3D failed: HTTP 404: {"error":{"code":'
    '"ErrorItemNotFound","message":"The specified object was not found in '
    'the store.","innerError":{}}}'
)
DEAD_ID_400 = (
    'Graph GET /me/messages/AAMk…%2F…%3D failed: HTTP 400: {"error":{"code":'
    '"RequestBroker--ParseUri","message":"Resource not found for the segment",'
    '"innerError":{}}}'
)
MALFORMED = (
    'Graph GET /me/messages/zzz failed: HTTP 400: {"error":{"code":'
    '"ErrorInvalidIdMalformed","message":"Id is malformed."}}'
)

# Also verbatim: this one hit during the investigation itself.
TRANSIENT_504 = (
    'Graph GET /me/messages?$filter=… failed: HTTP 504: {"error":{"code":'
    '"UnknownError","message":"","innerError":{"date":"2026-10-20T23:03:54"}}}'
)
TRANSIENT_401 = (
    'Graph GET /me/messages/AAMk… failed: HTTP 401: {"error":{"code":'
    '"InvalidAuthenticationToken","message":"Access token has expired."}}'
)
TRANSIENT_429 = (
    'Graph GET /me/messages/AAMk… failed: HTTP 429: {"error":{"code":'
    '"ActivityLimitReached","message":"Too many requests."}}'
)


GMAIL_404 = (
    '<HttpError 404 when requesting https://gmail.googleapis.com/gmail/v1/'
    'users/me/drafts/r999?alt=json returned "Requested entity was not found.". '
    'Details: "Requested entity was not found.">'
)


@pytest.mark.parametrize("msg", [DEAD_ID_404, DEAD_ID_400, MALFORMED, GMAIL_404])
def test_definitive_not_found_is_recognised(msg):
    assert _graph_says_no_such_message(RuntimeError(msg)), msg


@pytest.mark.parametrize("msg", [TRANSIENT_504, TRANSIENT_401, TRANSIENT_429])
def test_a_graph_blip_never_condemns_a_card(msg):
    """Fail OPEN. A 504 must leave a real card standing."""
    assert not _graph_says_no_such_message(RuntimeError(msg)), msg


@pytest.mark.parametrize("err", [
    TimeoutError("timed out"),
    ConnectionResetError("connection reset by peer"),
    OSError("[Errno 101] Network is unreachable"),
])
def test_transport_failures_are_not_a_verdict(err):
    assert not _graph_says_no_such_message(err)


# --- the pipeline half ----------------------------------------------------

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

    def get_vulcan_draft(self, tn, did):
        return None

    def update_vulcan_draft(self, *a, **kw):
        return None

    def list_vulcan_drafts(self, *a, **kw):
        return []


TASK = {"task_number": 3278, "owner_email": "alex@example.com"}

# A marker carrying a made-up draft id, in the shape of a real one.
FAKE_ID = (
    "AAMkADAwMDAwMDAwLTAwMDAtMDAwMC0wMDAwLTAwMDAwMDAwMDAwMABGAAAAAAAAAAAAAAA"
    "+EXAMPLEmailitem/ExampleFolderId00000AAAAAAEPAAD/ExampleFolderId00000AA"
    "AAAAA+AAA="
)
MARKER = (
    "Here is the draft:\n\n"
    '[DRAFT_CARD: {"type":"email","to":"sage.example@example.org",'
    '"subject":"Question about our invoice",'
    '"body":"Hi Sage,\\n\\nThanks,\\n\\nAlex",'
    f'"draft_id":"{FAKE_ID}"}}]'
)


@pytest.fixture
def pipeline(monkeypatch):
    from neo.web.routes import tasks as tasks_mod
    monkeypatch.setattr(tasks_mod, "mirror_to_channels",
                        lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(tasks_mod, "_hold_group_posts",
                        lambda *a, **kw: set(), raising=False)
    return tasks_mod


@pytest.fixture
def owner_mailbox(monkeypatch, tmp_path):
    """Pin the default Graph identity to the task owner.

    Without this a test would read the LIVE credentials file to decide whether
    the mailbox matches — so a creds ACL change (which has happened more than
    once on this box) would fail these tests for an unrelated reason.
    """
    from neo.domain import ms_graph
    tok = tmp_path / "ms_graph_token.json"
    tok.write_text(json.dumps({"account": "alex@example.com"}))
    monkeypatch.setattr(ms_graph, "DEFAULT_TOKEN_PATH", tok)
    return tok


def _graph_raising(msg):
    from neo.domain import ms_graph
    class _Client:
        def get_mail(self, message_id):
            raise ms_graph.GraphAPIError(msg)

    return _Client


def _rows(store, kind):
    return [a for a in store.appended if a.get("kind") == kind]


def _prose(store):
    return "".join(a.get("body", "") for a in store.appended
                   if a.get("kind") in (None, "message"))


def test_a_card_with_a_dead_id_never_reaches_the_store(pipeline, monkeypatch, owner_mailbox):
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", _graph_raising(DEAD_ID_404))

    store = _Store()
    pipeline._deliver_neo_reply(store, dict(TASK), MARKER)

    assert not _rows(store, "draft"), (
        "a draft that does not exist was written as an approvable card"
    )


def test_the_reply_admits_it_instead_of_pretending(pipeline, monkeypatch, owner_mailbox):
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", _graph_raising(DEAD_ID_404))

    store = _Store()
    pipeline._deliver_neo_reply(store, dict(TASK), MARKER)

    prose = _prose(store)
    assert "does not exist" in prose, prose
    assert "nothing was sent" in prose.lower(), prose
    # The subject names WHICH draft died — the thread may hold several.
    assert "Question about our invoice" in prose, prose
    # And the raw marker is still stripped; it must not leak as text.
    assert "DRAFT_CARD" not in prose


def test_a_graph_outage_still_delivers_the_card(pipeline, monkeypatch):
    """The fail-open half, end to end: a 504 mid-reconcile must leave the card
    standing with the model's own recipients. Deleting real work over a blip
    would be a worse bug than the one being fixed."""
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", _graph_raising(TRANSIENT_504))

    store = _Store()
    pipeline._deliver_neo_reply(store, dict(TASK), MARKER)

    rows = _rows(store, "draft")
    assert len(rows) == 1, "a transient Graph error dropped a real card"
    assert json.loads(rows[0]["draft_meta_json"])["to"] == "sage.example@example.org"
    assert "does not exist" not in _prose(store)


def test_a_live_draft_is_untouched(pipeline, monkeypatch):
    """The happy path still reconciles recipients off the real draft."""
    from neo.domain import ms_graph
    class _Client:
        def get_mail(self, message_id):
            return {
                "toRecipients": [{"emailAddress": {"address": "sage.example@example.org"}}],
                "ccRecipients": [{"emailAddress": {"address": "grayson.example@example.com"}}],
                "conversationId": "AAQk-conv",
            }

    monkeypatch.setattr(ms_graph, "GraphClient", _Client)

    store = _Store()
    pipeline._deliver_neo_reply(store, dict(TASK), MARKER)

    rows = _rows(store, "draft")
    assert len(rows) == 1
    card = json.loads(rows[0]["draft_meta_json"])
    assert card["cc"] == ["grayson.example@example.com"], (
        "the reconcile step must still pull authoritative recipients"
    )
    assert "does not exist" not in _prose(store)


def test_synthetic_card_ids_are_never_probed(pipeline, monkeypatch):
    """Slack/Teams/selfmod/thread cards carry ids Graph has never heard of.
    Probing them would condemn every one of them."""
    from neo.domain import ms_graph
    def _boom(*a, **kw):
        raise AssertionError("Graph must not be consulted for a slack card")

    monkeypatch.setattr(ms_graph, "GraphClient", _boom)

    store = _Store()
    pipeline._deliver_neo_reply(store, dict(TASK), (
        'Here you go.\n\n[DRAFT_CARD: {"type":"slack","to":"Emery",'
        '"body":"Ping","draft_id":"slack-aws-egress-2026-10-20"}]'
    ))
    assert len(_rows(store, "draft")) == 1


# --- the teammate guard ---------------------------------------------------
# The Outlook reconcile uses the DEFAULT GraphClient (Alex's work mailbox) for
# every task. On a teammate's task that is the WRONG mailbox, and a wrong
# mailbox returns ErrorItemNotFound for a draft that is perfectly real in the
# requester's own. Condemning on that answer would delete a teammate's genuine
# card — worse than the bug being fixed.

def test_a_teammates_card_is_never_condemned(pipeline, monkeypatch, owner_mailbox):
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", _graph_raising(DEAD_ID_404))

    store = _Store()
    teammate = {"task_number": 3278, "owner_email": "blair@example.com"}
    pipeline._deliver_neo_reply(store, dict(teammate), MARKER)

    assert len(_rows(store, "draft")) == 1, (
        "a not-found from the WRONG mailbox dropped a teammate's card"
    )
    assert "does not exist" not in _prose(store)


def test_an_unreadable_identity_fails_open(pipeline, monkeypatch):
    """If we cannot tell whose mailbox was read, we do not get a vote."""
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", _graph_raising(DEAD_ID_404))
    monkeypatch.setattr(ms_graph, "DEFAULT_TOKEN_PATH",
                        Path("/nonexistent/ms_graph_token.json"))

    store = _Store()
    pipeline._deliver_neo_reply(store, dict(TASK), MARKER)
    assert len(_rows(store, "draft")) == 1


def test_the_owners_own_card_is_still_condemned(pipeline, monkeypatch, owner_mailbox):
    """The gate must not neuter the fix on the owner's own task."""
    from neo.domain import ms_graph
    monkeypatch.setattr(ms_graph, "GraphClient", _graph_raising(DEAD_ID_404))

    store = _Store()
    pipeline._deliver_neo_reply(store, dict(TASK), MARKER)
    assert not _rows(store, "draft")
    assert "does not exist" in _prose(store)


@pytest.mark.parametrize("kind", ["slack", "teams", "selfmod", "buffer"])
def test_a_turn_cannot_say_its_own_card_was_sent_or_approved(pipeline, monkeypatch, kind):
    store = _Store()
    card = {"type": kind, "draft_id": "c-1", "body": "hi", "sent": True, "sent_at": 1,
            "approved_by": "alex@example.com", "approval_id": 7, "dismissed": True,
            "buffer_scheduled": True, "superseded_by": "x"}
    pipeline._deliver_neo_reply(store, dict(TASK), f"Here:\n\n[DRAFT_CARD: {json.dumps(card)}]")
    (row,) = _rows(store, "draft")
    meta = json.loads(row["draft_meta_json"])
    assert meta["body"] == "hi"
    assert not {"sent", "sent_at", "approved_by", "approval_id", "dismissed",
                "buffer_scheduled", "superseded_by"} & meta.keys()


@pytest.mark.parametrize("is_draft", [True, False])
def test_a_mail_card_says_sent_only_when_the_mailbox_does(
        pipeline, monkeypatch, owner_mailbox, is_draft):
    from neo.domain import ms_graph

    class _Client:
        def get_mail(self, message_id):
            return {"isDraft": is_draft, "subject": "Real", "toRecipients": [],
                    "body": {"contentType": "text", "content": "real words"}}

    monkeypatch.setattr(ms_graph, "GraphClient", _Client)
    store = _Store()
    pipeline._deliver_neo_reply(
        store, dict(TASK), 'Here:\n\n[DRAFT_CARD: {"type":"email","sent":true,"message_id":"m1"}]')
    (row,) = _rows(store, "draft")
    assert bool(json.loads(row["draft_meta_json"]).get("sent")) is not is_draft


def test_every_reader_of_card_markers_drops_the_claims_and_keeps_the_rest():
    from neo.core.claude_tools import parse_draft_cards

    def read(card):
        return parse_draft_cards(f"[DRAFT_CARD: {json.dumps(card)}]")[1][0]
    # What a delivery costs is the turn's to say; that a change is shipping is not.
    assert read({"type": "cart", "draft_id": "c", "shipping": "$2.00"})["shipping"] == "$2.00"
    assert "shipping" not in read({"type": "selfmod", "draft_id": "c", "shipping": True})
    assert "sent" not in read({"type": "email", "draft_id": "draft-x", "sent": True, "body": "x"})
    assert "dismissed" not in read({"type": "slack", "draft_id": "s", "dismissed": True})
    assert read({"type": "email", "message_id": "m1", "sent": True})["sent"] is True


@pytest.mark.parametrize("claim", [
    {"draft_id": "selfmod--x", "sent": True, "shipping": True},
    {"draft_id": "selfmod--x", "message_id": "selfmod--x", "sent": True},
    {"type": "email", "draft_id": "selfmod--x", "message_id": "m1", "sent": True},
    {"type": "email", "draft_id": "AAMk-only", "sent": True},
    {"type": "slack", "draft_id": "s", "supersedes": ["selfmod--x"]},
    {"type": "schedule", "draft_id": "s", "booked": {"event_id": "e"}},
    {"type": "access_request", "draft_id": "s", "decision": "approved"},
    {"type": "slack", "draft_id": "s", "status": "ordered"},
])
def test_no_card_can_settle_itself_or_another(claim):
    from neo.core.claude_tools import parse_draft_cards
    (got,) = parse_draft_cards(f"[DRAFT_CARD: {json.dumps(claim)}]")[1]
    assert not {"sent", "shipping", "supersedes", "booked", "decision", "status"} & got.keys()


def test_a_shown_mail_and_a_cart_keep_what_is_theirs():
    from neo.core.claude_tools import parse_draft_cards
    from neo.web.routes.tasks import _carry_card_meta

    def read(card):
        return parse_draft_cards(f"[DRAFT_CARD: {json.dumps(card)}]")[1][0]
    shown = read({"type": "email", "message_id": "m1", "sent": True})
    assert (shown["draft_id"], shown["sent"]) == ("m1", True)
    assert read({"type": "cart", "draft_id": "c", "status": "ordered"})["status"] == "ordered"
    assert "sent" not in _carry_card_meta({"type": "selfmod"}, {"sent": True})
    assert _carry_card_meta({"type": "email"}, {"sent": True})["sent"] is True


@pytest.mark.parametrize("bad", [5, ["email"], True, {"a": 1}])
def test_one_card_with_a_type_that_is_no_word_does_not_cost_the_others(bad):
    from neo.core.claude_tools import parse_draft_cards
    text = (f'[DRAFT_CARD: {json.dumps({"type": bad, "draft_id": "x"})}]\n'
            '[DRAFT_CARD: {"type":"slack","draft_id":"ok","body":"hi"}]')
    clean, cards = parse_draft_cards(text)
    assert [c["draft_id"] for c in cards] == ["ok"] and "DRAFT_CARD" in clean
