"""Email cards name who actually SENT a message.

An external organizer's meeting invite, forwarded internally by a colleague, came
back from Graph with ``from`` = the organizer (Outlook keeps the organizer there)
and ``sender`` = the colleague who forwarded it. Every card read ``from``, so the
whole thread trail showed the organizer, and a reply drafted off it was addressed
to the organizer instead of the colleague who asked the question.
"""
from __future__ import annotations

import sys
from pathlib import Path


from neo.domain.ms_graph import actual_sender  # noqa: E402
from neo.web.routes.api import (  # noqa: E402
    _actual_sender_ea,
    _graph_msg_to_thread_item,
)


def _ea(name, address):
    return {"emailAddress": {"name": name, "address": address}}


FORWARDED_INVITE = {
    "id": "AAMk-fwd",
    "from": _ea("Jordan Example (Projects)", "Jordan.Example@vendor.example"),
    "sender": _ea("Morgan Example", "staff16@example.com"),
    "subject": "FW: Project kickoff",
    "sentDateTime": "2026-11-29T19:13:00Z",
    "body": {"contentType": "text", "content": "Who is joining?"},
}

PLAIN = {
    "id": "AAMk-plain",
    "from": _ea("Riley Example", "staff15@example.com"),
    "sender": _ea("Riley Example", "staff15@example.com"),
    "body": {"contentType": "text", "content": "hi"},
}


def test_forwarded_invite_names_the_forwarder():
    who = actual_sender(FORWARDED_INVITE)
    assert who["address"] == "staff16@example.com"
    assert who["name"] == "Morgan Example"
    assert who["on_behalf_of"] == "Jordan Example (Projects)"


def test_ordinary_mail_is_unchanged():
    who = actual_sender(PLAIN)
    assert who == {"name": "Riley Example", "address": "staff15@example.com",
                   "on_behalf_of": ""}


def test_case_only_difference_is_not_on_behalf():
    m = {"from": _ea("Riley", "staff15@example.com"), "sender": _ea("Riley", "staff15@example.com")}
    assert actual_sender(m)["on_behalf_of"] == ""
    assert actual_sender(m)["address"] == "staff15@example.com"


def test_exchange_legacy_dn_never_displaces_an_address():
    m = {"from": _ea("Avery", "avery@org7.example"),
         "sender": _ea("Avery", "/O=EXCHANGELABS/OU=EXCHANGE ADMINISTRATIVE GROUP/CN=RECIPIENTS/CN=AB58")}
    assert actual_sender(m)["address"] == "avery@org7.example"


def test_missing_from_falls_back_to_sender():
    m = {"sender": _ea("Morgan Example", "staff16@example.com")}
    assert actual_sender(m)["address"] == "staff16@example.com"
    assert actual_sender({})["address"] == ""


def test_thread_trail_row_shows_the_forwarder():
    row = _graph_msg_to_thread_item(FORWARDED_INVITE, [])
    assert row["from"]["email"] == "staff16@example.com"
    assert row["from"]["name"] == "Morgan Example"
    assert row["from"]["on_behalf_of"] == "Jordan Example (Projects)"
    plain = _graph_msg_to_thread_item(PLAIN, [])
    assert plain["from"] == {"name": "Riley Example", "email": "staff15@example.com"}


def test_card_sender_helper_is_graph_shaped():
    assert _actual_sender_ea(FORWARDED_INVITE) == {
        "name": "Morgan Example", "address": "staff16@example.com"}
