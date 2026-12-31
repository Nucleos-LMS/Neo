"""Reply-all has to mean the thread, not echo@'s copy of it.

A reply-all could drop Cc recipients while the task thread still said "sent
the reply to the whole thread".

Nothing was hardcoded and nothing crashed. Graph's ``replyAll`` addresses the
recipients of the ONE message it anchors on, and echo@ is almost never a
recipient of the real group thread: people FORWARD a thread to Neo, or reply
to Neo directly. A five-person thread arrives in echo@'s mailbox as a
two-person message, so "reply-all" faithfully reached two people.

Two defects, two guards here: union the conversation's participants back in,
and report the recipients the send ACTUALLY used instead of claiming the
whole thread.
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
# Relative to THIS file, never the deployed tree — the promotion gate runs the
# suite in a detached worktree.
sys.path.insert(0, str(_REPO))

from neo.domain import email_app                 # noqa: E402
from neo.channels import email_channel as ec       # noqa: E402

EMERY = "emery@example.com"
KAI = "kai.example@example.com"
TATUM = "member_b@example.com"
GRAY = "grayson.example@example.com"
ALEX = "alex@example.com"


class _Graph:
    """Neo's mailbox holds a two-person copy of a five-person thread."""

    def __init__(self, participants=(EMERY, KAI, TATUM, GRAY)):
        self._participants = list(participants)
        self.reply_all = []
        self.participant_calls = []

    def conversation_participants(self, conversation_id, *, exclude=None, top=50):
        self.participant_calls.append(conversation_id)
        return list(self._participants)

    def reply_all_to_message(self, mid, *, body_html, cc=None, to=None,
                             attachments=None):
        self.reply_all.append({"mid": mid, "to": to, "cc": cc})
        # What Graph auto-addressed from echo@'s narrow copy, plus our cc.
        return {"to": to or [EMERY], "cc": list(cc or [])}


class _Store:
    def __init__(self):
        self.messages = []

    def update_vulcan_draft(self, *a, **k):
        pass

    def update_task(self, *a, **k):
        pass

    def append_vulcan_message(self, *, task_number, author, source, body, now):
        self.messages.append({"author": author, "body": body})


class _Ctx:
    message_id = "AAMk-send-it"
    conversation_id = "conv-1"
    subject = "Re: FW: Sample Project"
    from_addr = ALEX
    body = "send it"


def _meta(**over):
    m = {
        "type": "email_reply",
        "group_anchor_message_id": "AAMk-emery-to-echo",
        "group_confirm_requester": ALEX,
        "body": "Emery,\n\nHere's how I'd answer Riley. Quote a round number.",
    }
    m.update(over)
    return m


def _fire(graph, store, **kw):
    return ec._fire_confirmed_group_reply(
        _Ctx(), graph=graph, store=store, task_number=12,
        draft_row={"draft_id": "emailreply-x"}, meta=_meta(), **kw,
    )


def test_everyone_on_the_thread_is_carried_back_onto_the_reply():
    g, s = _Graph(), _Store()
    _fire(g, s)
    cc = [a.lower() for a in (g.reply_all[0]["cc"] or [])]
    for who in (TATUM, GRAY):
        assert who in cc, f"{who} was on the thread and must not be dropped"
    assert g.participant_calls == ["conv-1"]


def test_the_person_who_asked_gets_their_own_copy():
    """The approver is not always a recipient of the send — without their own
    copy they have to ask whether it went at all."""
    g, s = _Graph(participants=(EMERY, KAI)), _Store()
    _fire(g, s)
    assert ALEX in [a.lower() for a in (g.reply_all[0]["cc"] or [])]


def test_a_narrowed_send_stays_narrow():
    """'Send it to Riley only' must not re-inflate to the whole thread. G1:
    the narrowed set comes off the CARD (recipients_revised, staged by a
    [SEND_PARKED] revision) — there is no fire-time parameter for it."""
    g, s = _Graph(), _Store()
    ec._fire_confirmed_group_reply(
        _Ctx(), graph=g, store=s, task_number=12,
        draft_row={"draft_id": "emailreply-x"},
        meta=_meta(recipients_revised={"to": [EMERY], "cc": []}),
    )
    assert g.reply_all[0]["to"] == [EMERY]
    assert not (g.reply_all[0]["cc"] or []), "narrowing means narrowing"
    assert not g.participant_calls, "no participant lookup when narrowed"


def test_the_confirmation_names_who_it_went_to():
    g, s = _Graph(), _Store()
    _fire(g, s)
    said = [m["body"] for m in s.messages if m["author"] == "echo"][0]
    assert "whole thread" not in said, "that claim was false and unverified"
    assert TATUM in said and EMERY in said


def test_confirmation_falls_back_when_graph_did_not_say():
    assert "sent" in ec._sent_confirmation(None).lower()
    assert "To: " not in ec._sent_confirmation({"to": [], "cc": []})


# --- the participant lookup itself ---------------------------------------------

class _FakeAppGraph(email_app.AppOnlyGraphClient):
    def __init__(self, messages):
        self.mailbox = "neo@example.com"
        self._messages = messages
        self.paths = []

    def _graph_call(self, method, path, **kw):
        self.paths.append(path)
        return {"value": self._messages}

    def _mailbox_path(self, suffix):
        return f"/users/{self.mailbox}/{suffix}"


def _msg(frm, to=(), cc=()):
    return {
        "from": {"emailAddress": {"address": frm}},
        "toRecipients": [{"emailAddress": {"address": a}} for a in to],
        "ccRecipients": [{"emailAddress": {"address": a}} for a in cc],
    }


def test_participants_union_across_every_message_of_the_conversation():
    g = _FakeAppGraph([
        _msg(EMERY, to=["neo@example.com"], cc=[KAI]),
        _msg(ALEX, to=["neo@example.com"]),
        _msg("neo@example.com", to=[EMERY], cc=[KAI]),
    ])
    got = g.conversation_participants("conv-1")
    assert set(got) == {EMERY, KAI, ALEX}, "union of senders and recipients"
    assert "neo@example.com" not in got, "the mailbox is not a participant"
    assert len(got) == len(set(got)), "deduped"


def test_participants_are_filtered_by_exclude():
    g = _FakeAppGraph([_msg(EMERY, to=[KAI, TATUM])])
    assert set(g.conversation_participants("c", exclude=[KAI.upper()])) == {EMERY, TATUM}


def test_no_conversation_id_means_no_graph_call():
    g = _FakeAppGraph([_msg(EMERY)])
    assert g.conversation_participants("") == []
    assert not g.paths


def test_a_failed_lookup_never_blocks_the_send():
    class _Boom(_FakeAppGraph):
        def _graph_call(self, *a, **k):
            raise RuntimeError("Graph 503")

    assert _Boom([]).conversation_participants("conv-1") == []
