"""The team case: a teammate's thread, a teammate's request, a teammate's send.

The other email tests did not cover a teammate's thread, for reasons that are
about testing more than code:

  * ``FakeGraph.reply_all_to_message`` in test_email_confirm_flow.py records
    only ``(message_id, body_html)`` and DISCARDS ``to`` and ``cc`` — the
    exact fields that were wrong. A test double that drops the field under
    test cannot fail when that field is wrong.
  * the assertions about recipients are of the form
    ``assert "reply_all_to_message(" in src`` — checking that the source
    contains a substring, which passes whatever the code does at runtime.
  * every flow is driven by one requester. Nobody else ever replies. So
    "someone else answers on your thread" — the single most ordinary thing
    that happens on a work email thread — has never once been executed.

What a teammate's thread actually needs:

    Emery brings Neo into a thread          -> Emery owns the request
    Neo drafts, confirms WITH EMERY          -> privately, in the thread
    Alex replies on the thread              -> revises Emery's draft, does NOT
                                               become a second request
    Emery says "send it"                      -> the parked reply goes out

The two ownership tests landed as xfail(strict) — a written-down gap rather
than a hidden one — and now PASS: _route_web_confirmation reads the owner off
the thread's task and revises the open request in place instead of forking a
second one per inbound message. They guard that behaviour now.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent))

from neo.channels import email_channel as EC  # noqa: E402

EMERY = "emery@example.com"
ALEX = "alex@example.com"
TATUM = "tatum.example@example.org"
ECHO_ADDR = "neo@example.com"
ECHO = {ECHO_ADDR}


class RecordingGraph:
    """Records EVERY argument, including the recipients.

    The existing double drops ``to``/``cc``. Keeping them is the whole point:
    "who received the confirmation" is the thing that was broken.
    """

    def __init__(self):
        self.replies: list[dict] = []
        self.reply_alls: list[dict] = []
        self.sent: list[dict] = []
        self.participant_lookups: list[str] = []

    def reply_to_message(self, message_id, *, body_html):
        self.replies.append({"mid": message_id, "html": body_html})

    def conversation_participants(self, conversation_id, *, exclude=None, top=50):
        # The union-the-thread step asks the mailbox who else is on the
        # conversation before a parked reply fires. These tests' threads live
        # entirely in the messages they hand in, so there is nobody extra to
        # discover — but the method has to exist, or the send dies on
        # AttributeError and the ownership tests fail for an unrelated reason.
        self.participant_lookups.append(conversation_id)
        return []

    def reply_all_to_message(self, message_id, *, body_html, cc=None, to=None, attachments=None):
        self.reply_alls.append({"mid": message_id, "html": body_html,
                                "to": list(to or []), "cc": list(cc or [])})

    def send_mail(self, *, to, subject, body_html, cc=None, attachments=None):
        self.sent.append({"to": to, "subject": subject, "body": body_html})

    # Everything addressed to a single person, however it was sent.
    def private_to(self) -> list[str]:
        out = []
        for r in self.reply_alls:
            if len(r["to"]) == 1 and not r["cc"]:
                out.append(r["to"][0])
        return out


@dataclass
class FakeResult:
    final_text: str = ""
    final_block: str = ""
    session_id: str = "sess-1"
    error: str | None = None


class Brain:
    def __init__(self, text="Emery,\n\nHere is the answer.\n\nBest,\n\nAlex"):
        self.calls = 0
        self.text = text

    def __call__(self, **kwargs):
        self.calls += 1
        return FakeResult(final_text=self.text, final_block=self.text)


def _msg(*, mid, frm, body, conv="conv-pilot", to=None, cc=None,
         subject="Fw: Acme pilot requirements"):
    return {
        "id": mid, "conversationId": conv,
        "internetMessageId": f"<{mid}@x>",
        "subject": subject,
        "body": {"contentType": "text", "content": body},
        "from": {"emailAddress": {"address": frm}},
        "internetMessageHeaders": [{"name": "X-MS-Exchange-Organization-AuthAs", "value": "Internal"}],
        "toRecipients": [{"emailAddress": {"address": a}} for a in (to or [])],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in (cc or [])],
        "isDraft": False,
    }


@pytest.fixture(autouse=True)
def _env(monkeypatch, tmp_path):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("ECHO_EMAIL_ADDRESSES", ECHO_ADDR)
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setattr(EC, "WORKSPACE_BASE", tmp_path / "ws")
    monkeypatch.setattr(EC.sensitivity, "classify",
                        lambda req, rep, *, requester_is_owner, requester, store=None: "share")


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    st = Store(tmp_path / "state.db")
    # The org's alias rows are deployment data (seed bundle), no longer
    # storage.SEED_ALIASES, so this test org seeds its own.
    st.add_alias("emery.example@example.org", "emery@example.com", source="test-seed")
    st.add_alias("drew.example@example.org", "drew@example.com", source="test-seed")
    return st



def _parked_draft_count(store) -> int:
    """Unsent email_reply cards across the whole store — forking would
    accumulate one per inbound message."""
    import json as _json
    n = 0
    with store._conn() as c:
        rows = c.execute(
            "SELECT draft_meta_json FROM vulcan_thread_messages"
            " WHERE kind = 'draft'").fetchall()
    for (blob,) in rows:
        try:
            m = _json.loads(blob or "{}")
        except (ValueError, TypeError):
            continue
        if m.get("type") == "email_reply" and not m.get("sent"):
            n += 1
    return n


def _emery_asks(store, graph, brain=None):
    """Emery brings Neo into a thread that also has Alex and Tatum on it."""
    return EC.process_message(
        _msg(mid="m1", frm=EMERY,
             body="Adding Alex and Neo to run through the attachment and look "
                  "for any issues or pitfalls",
             to=[ECHO_ADDR, ALEX], cc=[TATUM]),
        graph=graph, store=store, run_brain=brain or Brain(),
        echo_addrs=ECHO, slack=object(),
    )


# --- the test double itself ----------------------------------------------------

def test_the_double_keeps_the_recipients():
    """Guards the reason this was invisible: a double that discards `to`
    cannot fail when `to` is wrong."""
    g = RecordingGraph()
    g.reply_all_to_message("m1", body_html="x", to=[EMERY], cc=[])
    assert g.reply_alls[0]["to"] == [EMERY]


# --- ownership -----------------------------------------------------------------

def test_the_confirm_goes_to_the_person_who_asked(store):
    g = RecordingGraph()
    res = _emery_asks(store, g)
    assert res.action == "held"
    assert g.private_to() == [EMERY], (
        "Emery asked, so Emery confirms, not Alex."
    )


def test_the_confirm_is_private(store):
    """It carries an UNCONFIRMED draft: the client thread must not see it."""
    g = RecordingGraph()
    _emery_asks(store, g)
    for r in g.reply_alls:
        if len(r["to"]) == 1:
            assert not r["cc"]


def test_the_parked_draft_records_its_owner(store):
    g = RecordingGraph()
    _emery_asks(store, g)
    found = EC._find_pending_group_reply(store, "conv-pilot")
    assert found is not None
    _tn, _row, meta = found
    assert meta.get("group_confirm_requester") == EMERY


def test_a_teammate_reply_revises_rather_than_forking_a_new_request(store):
    """THE ONE THAT MATTERS. Alex replying on Emery's thread is context, not a
    new job. Forking gives one thread parallel drafts and different approvers,
    so nothing owns the outcome. One thread, one draft, one approver."""
    g = RecordingGraph()
    _emery_asks(store, g)
    EC.process_message(
        _msg(mid="m2", frm=ALEX,
             body="We should respond as Acme, and check the "
                  "filing.",
             to=[ECHO_ADDR, EMERY], cc=[TATUM]),
        graph=g, store=store, run_brain=Brain(), echo_addrs=ECHO,
        slack=object(),
    )
    assert _parked_draft_count(store) == 1, (
        f"one thread, one request — found {_parked_draft_count(store)} parked "
        "drafts, which can mean different approvers."
    )


def test_a_teammate_reply_does_not_move_ownership(store):
    g = RecordingGraph()
    _emery_asks(store, g)
    EC.process_message(
        _msg(mid="m2", frm=ALEX, body="Respond as Acme.",
             to=[ECHO_ADDR, EMERY], cc=[TATUM]),
        graph=g, store=store, run_brain=Brain(), echo_addrs=ECHO,
        slack=object(),
    )
    _tn, _row, meta = EC._find_pending_group_reply(store, "conv-pilot")
    assert meta.get("group_confirm_requester") == EMERY, (
        "Alex answering on Emery's thread must not make Alex the approver"
    )


# --- sending -------------------------------------------------------------------

def test_the_owner_s_bare_send_fires_the_parked_reply(store):
    g = RecordingGraph()
    _emery_asks(store, g)
    brain = Brain()
    res = EC.process_message(
        _msg(mid="m3", frm=EMERY, body="send it", to=[ECHO_ADDR]),
        graph=g, store=store, run_brain=brain, echo_addrs=ECHO, slack=object(),
    )
    assert brain.calls == 0, "a plain confirmation must not re-compose"
    group_sends = [r for r in g.reply_alls if len(r["to"]) != 1]
    assert group_sends, f"nothing went to the thread: {res.action}"


def test_an_approval_with_an_instruction_never_silently_does_nothing(store):
    """An approval can evaporate: a qualified 'send it' correctly declines to
    auto-fire and hands to the model, the model writes prose instead of
    emitting [SEND_PARKED], and NOTHING checks that the handoff produced an
    action. No send, no error, no reply."""
    g = RecordingGraph()
    _emery_asks(store, g)
    before = len(g.reply_alls) + len(g.replies)
    EC.process_message(
        _msg(mid="m4", frm=EMERY,
             body="send it, but drop the last paragraph",
             to=[ECHO_ADDR]),
        graph=g, store=store,
        run_brain=Brain("I'll take another pass at the wording."),
        echo_addrs=ECHO, slack=object(),
    )
    after = len(g.reply_alls) + len(g.replies)
    assert after > before, (
        "an approval that produces neither a send nor a reply is a dead end "
        "the owner cannot see"
    )


# --- the same person, a second address -----------------------------------------
#
# Emery emails from emery.example@example.org; the Neo account is
# emery@example.com. `connections.canonical_user` resolves the alias, and
# email_channel has to call it. Otherwise the request is owned by the
# example.org address in some paths and the example.com one in others, "send
# it" compares raw-address-to-canonical and does not match, and the reply
# stays parked.
#
# storage.SEED_ALIASES is empty (alias rows are seeded per deployment), so the
# `store` fixture adds them.

EMERY_ALIAS = "emery.example@example.org"


def test_the_store_already_knows_the_alias(store):
    """Guards the premise: if seeding ever changes, the tests below would
    pass for the wrong reason (unknown address resolving to itself)."""
    assert store.resolve_alias(EMERY_ALIAS) == EMERY


def test_a_send_from_the_other_address_fires_the_parked_reply(store):
    """THE BUG. Emery asks from his example.com account and confirms from his
    example.org one — the same human, two mailboxes. The approval must not be
    dropped with no send and no error."""
    g = RecordingGraph()
    _emery_asks(store, g)
    brain = Brain()
    res = EC.process_message(
        _msg(mid="m3", frm=EMERY_ALIAS, body="send it", to=[ECHO_ADDR]),
        graph=g, store=store, run_brain=brain, echo_addrs=ECHO, slack=object(),
    )
    assert brain.calls == 0, "a plain confirmation must not re-compose"
    group_sends = [r for r in g.reply_alls if len(r["to"]) != 1]
    assert group_sends, (
        f"Emery approved from his other address and nothing went to the "
        f"thread: {res.action}"
    )


def test_a_request_from_the_other_address_is_owned_by_the_person(store):
    """Ownership lands on emery@example.com even when the mail came from
    emery.example@example.org, so the thread has ONE owner however they write in."""
    g = RecordingGraph()
    EC.process_message(
        _msg(mid="m1", frm=EMERY_ALIAS,
             body="Adding Alex and Neo to run through the attachment and "
                  "look for any issues or pitfalls",
             to=[ECHO_ADDR, ALEX], cc=[TATUM]),
        graph=g, store=store, run_brain=Brain(), echo_addrs=ECHO,
        slack=object(),
    )
    found = EC._find_pending_group_reply(store, "conv-pilot")
    assert found is not None, "no draft was parked at all"
    _tn, _row, meta = found
    assert meta.get("group_confirm_requester") == EMERY, (
        "the request is owned by the PERSON, not the address they used"
    )


def test_the_confirm_goes_to_the_mailbox_he_wrote_from(store):
    """Identity is canonical; DELIVERY is as-addressed. Mailing the confirm to
    his canonical address because we resolved him there would just put it
    in a mailbox he isn't reading."""
    g = RecordingGraph()
    EC.process_message(
        _msg(mid="m1", frm=EMERY_ALIAS,
             body="Adding Alex and Neo to run through the attachment and "
                  "look for any issues or pitfalls",
             to=[ECHO_ADDR, ALEX], cc=[TATUM]),
        graph=g, store=store, run_brain=Brain(), echo_addrs=ECHO,
        slack=object(),
    )
    assert g.private_to() == [EMERY_ALIAS], (
        f"confirm went to {g.private_to()} — he wrote in from {EMERY_ALIAS}"
    )


def test_a_teammate_on_someone_else_s_thread_still_does_not_get_the_confirm(store):
    """Regression guard on the delivery rule above: it must redirect ONLY
    when the person owed the note is the person who just wrote in. Alex
    answering on Emery's thread must not be asked to approve it."""
    g = RecordingGraph()
    _emery_asks(store, g)
    before = len(g.private_to())
    EC.process_message(
        _msg(mid="m2", frm=ALEX, body="Respond as Acme.",
             to=[ECHO_ADDR, EMERY], cc=[TATUM]),
        graph=g, store=store, run_brain=Brain(), echo_addrs=ECHO,
        slack=object(),
    )
    assert ALEX not in g.private_to()[before:], (
        "Alex answered on Emery's thread and got asked to approve it"
    )


def test_an_alias_sender_is_not_onboarded_as_a_new_person(store):
    """`_send_onboarding_welcome` registers the sender as a user. Keyed on the
    raw address it would mint a SECOND account for the same human and split
    their tasks and connections across the two."""
    assert EC._canonical(EMERY_ALIAS, store) == EMERY
