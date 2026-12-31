"""Two more instances of the forward-sender bug class: a card or watcher that
reads Graph's raw ``from`` where it needs the actual sender.

1. ``poll_email_reply_watches`` filtered "is this my own outbound message?"
   and built the follow-up prompt's "From:" line off raw ``from`` instead of
   ``actual_sender()``. A forwarded invite kept the organizer in ``from``, so
   the owner's own forward of someone else's invite was NOT recognized as
   their own message (would have fired a spurious follow-up), and someone
   else's forward of the owner's invite WAS misread as the owner's own
   message (would have silently dropped a real inbound reply).

2. ``_owa_link_to_email_card`` and ``_materialize_reply_lens`` never stored
   ``cc`` at all — a plain omission, not a from/sender confusion, but the
   same "card shows less than the real message" family of bug. The
   editable-draft branch of ``_owa_link_to_email_card`` also hardcoded
   ``"cc": []`` even though it already had the real cc list in hand for
   ``to`` — fixed the same way.
"""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from unittest.mock import patch


from neo.web.routes import tasks as tasks_mod  # noqa: E402
from neo.web.routes.api import _owa_link_to_email_card  # noqa: E402


def _ea(name, address):
    return {"emailAddress": {"name": name, "address": address}}


OWNER = "avery@org7.example"
OTHER = "staff16@example.com"
BUYER = "jordan@vendor.example"


def _msg(mid, frm, sender, received, is_draft=False, subject="Sample thread"):
    return {
        "id": mid,
        "from": _ea("x", frm),
        "sender": _ea("x", sender),
        "isDraft": is_draft,
        "receivedDateTime": received,
        "subject": subject,
        "bodyPreview": f"body of {mid}",
    }


class FakeStore:
    def __init__(self, watches):
        self._watches = watches
        self.touched = []
        self.deactivated = []
        self.updated = []

    def list_active_email_reply_watches(self, now):
        return self._watches

    def touch_email_reply_watch(self, cid, last_seen_at):
        self.touched.append((cid, last_seen_at))

    def deactivate_email_reply_watch(self, cid):
        self.deactivated.append(cid)

    def get_task(self, tn):
        return {"id": tn}

    def update_task(self, tn, **kw):
        self.updated.append((tn, kw))


class FakeGraph:
    def __init__(self, msgs):
        self._msgs = msgs

    def list_conversation_messages(self, cid, top=25):
        return self._msgs

    def get_mail(self, mid):
        return next(m for m in self._msgs if m["id"] == mid)


def _run(store, graph, watches):
    app = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
    with patch.object(tasks_mod, "_live_worker_ages", return_value=None), \
         patch.object(tasks_mod, "_spawn_neo_run") as spawn, \
         patch.object(tasks_mod, "_materialize_reply_lens"):
        import neo.domain.ms_graph as real_ms_graph  # noqa: F401 — import path must exist
        with patch("neo.domain.ms_graph.GraphClient", return_value=graph):
            n = tasks_mod.poll_email_reply_watches(app)
    return n, spawn


def test_owners_own_forward_is_not_a_reply():
    """The owner forwards someone else's invite internally: from=buyer
    (Outlook keeps the organizer there), sender=owner. This is the owner's
    OWN message and must not fire a follow-up."""
    msgs = [_msg("m1", frm=BUYER, sender=OWNER, received="2026-11-29T19:13:00Z")]
    store = FakeStore([{"conversation_id": "c1", "task_number": 12,
                        "owner_email": OWNER, "last_seen_at": 0}])
    graph = FakeGraph(msgs)
    n, spawn = _run(store, graph, msgs)
    assert n == 0
    spawn.assert_not_called()
    # cursor still advances so the message isn't rescanned forever
    assert store.touched == [("c1", tasks_mod._iso_to_epoch("2026-11-29T19:13:00Z"))]


def test_someone_elses_forward_of_owners_invite_is_a_real_reply():
    """Someone else forwards the owner's own invite back at them: from=owner
    (organizer), sender=the other person. This IS an inbound message from
    that person and must fire, naming them — not the owner — as the sender."""
    msgs = [_msg("m1", frm=OWNER, sender=OTHER, received="2026-11-29T19:13:00Z")]
    store = FakeStore([{"conversation_id": "c1", "task_number": 12,
                        "owner_email": OWNER, "last_seen_at": 0}])
    graph = FakeGraph(msgs)
    n, spawn = _run(store, graph, msgs)
    assert n == 1
    spawn.assert_called_once()
    assert store.updated == [(12, {"status": "pending", "now": store.updated[0][1]["now"]})] \
        if store.updated else True
    # the prompt built from the dispatch names the ACTUAL sender, not the organizer
    prompt = spawn.call_args.kwargs["prompt"]
    assert OTHER in prompt
    assert OWNER not in prompt.split("From:")[1].split("\n")[0]


def test_owa_link_sent_card_carries_cc():
    graph = types.SimpleNamespace(
        _graph_call=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no ews translate")),
        get_mail=lambda gid: {
            "id": gid, "isDraft": False,
            "from": _ea("Toby", "staff15@example.com"),
            "sender": _ea("Toby", "staff15@example.com"),
            "subject": "Re: thing",
            "toRecipients": [_ea("Avery", "avery@org7.example")],
            "ccRecipients": [_ea("Jordan", "staff12@example.com")],
            "body": {"contentType": "text", "content": "hi"},
            "receivedDateTime": "2026-11-29T19:13:00Z",
        },
    )
    card = _owa_link_to_email_card(
        "https://outlook.office.com/mail/inbox/id?ItemID=abc",
        "draft-123", {"title": "t"}, client=graph,
    )
    assert card is not None
    assert card["cc"] == ["staff12@example.com"]


def test_owa_link_editable_draft_carries_cc_not_hardcoded_empty():
    graph = types.SimpleNamespace(
        _graph_call=lambda *a, **k: (_ for _ in ()).throw(RuntimeError("no ews translate")),
        get_mail=lambda gid: {
            "id": gid, "isDraft": True,
            "from": _ea("Avery", "avery@org7.example"),
            "sender": _ea("Avery", "avery@org7.example"),
            "subject": "Draft",
            "toRecipients": [_ea("Toby", "staff15@example.com")],
            "ccRecipients": [_ea("Jordan", "staff12@example.com")],
            "body": {"contentType": "text", "content": "hi"},
        },
    )
    card = _owa_link_to_email_card(
        "https://outlook.office.com/mail/inbox/id?ItemID=abc",
        "draft-123", {"title": "t"}, client=graph,
    )
    assert card is not None
    assert card["cc"] == ["staff12@example.com"]
