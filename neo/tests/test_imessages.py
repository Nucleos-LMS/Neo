"""Tests for the iMessage bridge store (neo/domain/imessages.py) and the
draft_send 'imessage' dispatch.

Policy under test: inbound texts are recorded only (idempotent by guid) and
never auto-task; outbound enters the outbox solely via queue_outbound, which
only draft_send's approved card and the self-chat mirror may call. Everything
runs against a temp SQLite file — no network, nothing sent.
"""
import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _prod_env(monkeypatch):
    # env_guard: these tests exercise the (mocked) transmit path.
    monkeypatch.setenv("VULCAN_ENV", "prod")
from neo.domain import imessages  # noqa: E402
from neo.domain import draft_send  # noqa: E402


@pytest.fixture(autouse=True)
def _tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(imessages, "DB_PATH", tmp_path / "imessage.db")


def _msg(**over):
    base = {
        "guid": "g-1",
        "chat_guid": "iMessage;-;+14155550100",
        "chat_identifier": "+14155550100",
        "handle": "+14155550100",
        "is_from_me": False,
        "is_group": False,
        "is_self_chat": False,
        "service": "iMessage",
        "text": "hey, did you get the lunch order?",
        "ts": 1_753_800_000,
    }
    base.update(over)
    return base


def test_record_messages_idempotent_by_guid():
    new = imessages.record_messages([_msg()])
    assert len(new) == 1 and new[0]["guid"] == "g-1"
    again = imessages.record_messages([_msg(), _msg(guid="g-2", text="second")])
    assert [r["guid"] for r in again] == ["g-2"]


def test_record_skips_empty_body_and_guid():
    new = imessages.record_messages([_msg(text=""), _msg(guid="")])
    assert new == []


def test_search_recent_and_chats():
    imessages.record_messages([
        _msg(),
        _msg(guid="g-2", chat_guid="iMessage;-;+16505550106",
             chat_identifier="+16505550106", handle="+16505550106",
             text="dinner friday?", ts=1_753_800_100),
    ])
    hits = imessages.search_messages("lunch")
    assert len(hits) == 1 and hits[0]["guid"] == "g-1"
    one = imessages.recent_messages(handle="+1650")
    assert len(one) == 1 and one[0]["body"] == "dinner friday?"
    chats = imessages.list_chats()
    assert len(chats) == 2
    assert chats[0]["chat_guid"] == "iMessage;-;+16505550106"  # newest first


@pytest.mark.allow_send
def test_outbox_roundtrip_and_loop_guard():
    row_id = imessages.queue_outbound(body="On my way!", handle="+14155550100")
    pending = imessages.pending_outbound()
    assert [p["id"] for p in pending] == [row_id]
    imessages.mark_outbound(row_id, ok=True)
    assert imessages.pending_outbound() == []
    # the relay of our own send must be recognized (whitespace/case-insensitive)
    assert imessages.was_recently_sent("  on my WAY! ")
    assert not imessages.was_recently_sent("something else")


@pytest.mark.allow_send
def test_queue_outbound_requires_body_and_target():
    with pytest.raises(ValueError):
        imessages.queue_outbound(body="  ", handle="+1415")
    with pytest.raises(ValueError):
        imessages.queue_outbound(body="hi")


@pytest.mark.allow_send
def test_draft_send_imessage_queues_outbox_row():
    draft = {"draft_meta_json": (
        '{"type":"imessage","to":"Riley","handle":"+14155550100",'
        '"body":"Running 10 late","draft_id":"imessage-1"}'
    )}
    for nobody in (None, "sam@example.com"):   # one phone, one person's
        with pytest.raises(draft_send.DraftSendError, match="phone account"):
            draft_send.send_draft(task={"task_number": 42}, draft=draft, sender_email=nobody)
    assert imessages.pending_outbound() == []
    draft_send.send_draft(task={"task_number": 42}, draft=draft, sender_email="alex@example.com")
    pending = imessages.pending_outbound()
    assert len(pending) == 1
    assert pending[0]["handle"] == "+14155550100"
    assert pending[0]["body"] == "Running 10 late"


@pytest.mark.allow_send
def test_draft_send_imessage_rejects_missing_target_or_body():
    with pytest.raises(draft_send.DraftSendError):
        draft_send.send_draft(task={}, draft={"draft_meta_json":
            '{"type":"imessage","body":"hi","draft_id":"x"}'})
    with pytest.raises(draft_send.DraftSendError):
        draft_send.send_draft(task={}, draft={"draft_meta_json":
            '{"type":"imessage","handle":"+1415","body":"","draft_id":"x"}'})
