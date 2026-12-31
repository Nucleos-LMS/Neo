"""A press in Slack sends the whole card, so the message shows the whole card
or has no Send at all."""
from __future__ import annotations

import json

import pytest

from neo.core import card_view
from neo.core.storage import Store
from neo.domain import email_html
from neo.domain.app_plugins.slack import cards
from neo.web.routes import tasks

OWNER = "alex@example.com"
MAIL = {"type": "email", "subject": "Q1", "to": ["drew@example.com"], "body": "Hello."}


def _card(meta: dict) -> tuple[str, bool, str]:
    r = cards.blocks_for(kind="draft", meta=meta, task_number=1, draft_id="d", mark="m",
                         app_base_url="https://neo.example.com")
    send = any(e.get("action_id") == cards.SEND_ACTION_ID
               for b in r["blocks"] if b["type"] == "actions" for e in b["elements"])
    text = "\n".join(b["text"]["text"] for b in r["blocks"] if b["type"] == "section")
    return text, send, json.dumps(r, ensure_ascii=False)


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    return Store(tmp_path / "state.db")


def _drawn(store, meta: dict) -> dict:
    ts = "1790000000.000500"
    tn, _ = store.get_or_create_task(thread_ts=ts, session_uuid="u", conversation_id="D1", local_task_id=ts,
                                     user_message="x", now=1, owner_email=OWNER)
    store.append_vulcan_message(task_number=tn, author="echo", source="vulcan", kind="draft", draft_id="d",
                                draft_meta_json=json.dumps(meta), now=1)
    return tasks._as_drawn_in_chat(store, tn, "d", OWNER)[0]


def test_formatted_text_is_drawn_only_where_it_is_what_goes(store):
    # A message card sends its plain words, whatever else it carries.
    meta = {"type": "slack", "channel": "C1", "body": "wire 100", "body_html": "<p>lunch?</p>"}
    text, _, _ = _card(_drawn(store, meta))
    assert "wire 100" in text and "lunch?" not in text


def test_a_mails_old_formatted_text_is_not_drawn(store):
    old = email_html.pin({**MAIL, "body": "lunch?", "body_html": "<p>lunch?</p>"}) \
        if hasattr(email_html, "pin") else {
            **MAIL, "body": "lunch?", "body_html": "<p>lunch?</p>",
            "body_html_basis": email_html.fingerprint("lunch?")}
    now = {**old, "body": "wire 100"}
    text, _, _ = _card(_drawn(store, now))
    assert "wire 100" in text and "lunch?" not in text
    new = tasks._carry_card_meta(old, {"type": "email", "body": "wire 100"})
    assert new["body"] == "wire 100" and "body_html" not in new and "body_html_basis" not in new
    # A re-emit that says nothing about the text keeps it.
    assert tasks._carry_card_meta(old, {"type": "email", "cc": ["a@example.com"]})["body_html"] == "<p>lunch?</p>"


@pytest.mark.parametrize("meta", [
    {"type": "share", "kind": "app", "slug": "books", "grantee": "eve@example.org", "body": "ok?"},
    {"type": "access_request", "scope": "standing", "body": "ok?"},
    {"type": "calendar", "title": "Sync", "attendees": ["eve@example.org"], "body": "ok?"},
    {"type": "calendar", "subject": "Sync", "to": "eve@example.org", "body": "ok?"},
    {"type": "teams", "channel": "general", "body": "ok?"},
    {"type": "buffer", "channels": ["x"], "link": "https://example.org", "body": "ok?"},
    {"type": "imessage", "chat_guid": "x", "body": "ok?"},
    {"type": "social_delete", "post_url": "https://example.org/1", "body": "ok?"},
    {"type": "youtube", "video": "a.mp4", "body": "ok?"},
    {"type": "cart", "checkout_url": "https://example.org", "body": "ok?"},
    {"type": "something_new", "body": "ok?"},
])
def test_a_card_that_does_more_than_its_words_is_sent_from_the_app(meta):
    text, send, whole = _card(meta)
    assert not send and "Open it in the app" in whole and "ok?" in text


def test_a_card_that_does_not_fit_is_sent_from_the_app():
    text, send, whole = _card({**MAIL, "body": "word " * 200 + "END"})
    assert send and "END" in text
    text, send, whole = _card({**MAIL, "body": "word " * 1000 + "END"})
    assert not send and "END" not in text and "only the start" in whole
    # Longer only once Slack's own characters are written out.
    _, send, whole = _card({**MAIL, "body": "&" * 1500})
    assert not send and "only the start" in whole
    _, send, _ = _card({**MAIL, "subject": "s" * 3000})
    assert not send


def test_a_mail_says_who_it_goes_to_and_who_from():
    assert _card(MAIL)[1]
    assert not _card({k: v for k, v in MAIL.items() if k != "to"})[1]
    text, send, _ = _card({**MAIL, "send_as": "echo"})
    assert send and "*From:* " in text and "your own account" not in text
    text, _, _ = _card({**MAIL, "send_as": "user", "send_via": "google_work"})
    assert "*From:* you, from your own account" in text and "google_work" in text


def test_a_value_cannot_write_a_line_of_its_own_or_hide():
    text, _, _ = _card({**MAIL, "to": ["drew@example.com\n*Cc:* nobody"], "body": "a\u202eb\u200bc \U0001f468\u200d\U0001f469"})
    assert "\n*Cc:*" not in text
    assert "\u202e" not in text and "\u200b" not in text and "\U0001f468\u200d\U0001f469" in text


def test_a_self_fix_is_still_approved_in_slack():
    assert _card({"type": "selfmod", "branch": "selfmod/x", "commit_count": 1})[1]
    assert card_view.elsewhere({"type": "selfmod"}) == ""
