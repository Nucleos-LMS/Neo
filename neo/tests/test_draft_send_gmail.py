"""Gmail send-via path (Alex: "Neo should let you choose between
echo sending or connected accounts").

An email card may carry ``send_via`` — a connection slug naming a connected
GOOGLE account (e.g. ``google_altpersonal``). With send_as='user' the Send
button must dispatch the REAL Gmail draft from that account; From=Neo on the
card must still win and take the echo@ path. These tests pin that routing and
the no-connection failure mode (clear error, never a silent ms_graph
fallback — that would send from the wrong address).
"""
import os
import sys
from pathlib import Path

import pytest


from neo.domain import draft_send  # noqa: E402
from neo.domain.draft_send import DraftSendError, _send_email_reply  # noqa: E402


class _Recorder:
    """Minimal fake for googleapiclient's gmail service chain."""

    def __init__(self):
        self.calls = []

    # users().drafts().update(...).execute() etc.
    def users(self):
        return self

    def drafts(self):
        return self

    def messages(self):
        return self

    def get(self, **kw):
        self.calls.append(("drafts.get", kw))
        return _Exec({"message": {"threadId": "thread-123"}})

    def update(self, **kw):
        self.calls.append(("drafts.update", kw))
        return _Exec({})

    def send(self, **kw):
        # both drafts().send and messages().send land here; disambiguate on body
        kind = "drafts.send" if "id" in kw.get("body", {}) else "messages.send"
        self.calls.append((kind, kw))
        return _Exec({})


class _Exec:
    def __init__(self, result):
        self._result = result

    def execute(self):
        return self._result


def _meta(**over):
    meta = {
        "type": "email",
        "send_as": "user",
        "send_via": "google_altpersonal",
        "to": ["someone@example.com"],
        "cc": ["echo@example.com"],
        "subject": "Test",
        "body": "Hi,\n\nBody here.\n\nThanks,\n\nOwner",
        "draft_id": "r7263351796291039444",
        "_sender_email": "alex@example.com",
    }
    meta.update(over)
    return meta


def test_send_via_google_dispatches_the_gmail_draft(monkeypatch):
    svc = _Recorder()
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: svc)
    _send_email_reply(_meta())
    kinds = [k for k, _ in svc.calls]
    # One call: the message checked here is the message that leaves.
    assert kinds == ["drafts.get", "drafts.send"]
    upd = dict(svc.calls[1][1])
    assert upd["body"]["id"] == "r7263351796291039444"
    # WYSIWYG sync carries the card content and stays on the draft's thread
    assert upd["body"]["message"]["threadId"] == "thread-123"
    assert upd["body"]["message"]["raw"]


def test_synthetic_id_composes_fresh_via_messages_send(monkeypatch):
    svc = _Recorder()
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: svc)
    _send_email_reply(_meta(draft_id="emailreply-2370"))
    assert [k for k, _ in svc.calls] == ["messages.send"]


def test_from_echo_wins_over_send_via(monkeypatch):
    # From=Neo on the card must take the echo@ path, never the Gmail one.
    def _boom(meta, slug):  # noqa: ARG001
        raise AssertionError("gmail path must not run for send_as=echo")

    monkeypatch.setattr(draft_send, "_gmail_client", _boom)
    # Carrying the draft's files over is a separate step with its own tests;
    # this one only pins WHICH mailbox the send goes through.
    monkeypatch.setattr(draft_send, "_staging_attachments", lambda draft_id, meta: [])

    class _NoEcho:
        def __init__(self):
            raise RuntimeError("echo creds absent in test")

    from neo.domain import email_app
    monkeypatch.setattr(email_app, "AppOnlyGraphClient", _NoEcho)
    with pytest.raises(DraftSendError, match="Email send unavailable"):
        _send_email_reply(_meta(send_as="echo"))


def test_missing_connection_is_a_clear_error_not_a_fallback(monkeypatch, tmp_path):
    from neo.core import connections
    monkeypatch.setattr(connections, "flag_path", lambda u, s: None)
    monkeypatch.setattr(
        connections, "token_path", lambda u, s: tmp_path / "absent.json"
    )
    with pytest.raises(DraftSendError, match="isn't connected"):
        _send_email_reply(_meta())


def test_disabled_flag_refuses(monkeypatch, tmp_path):
    from neo.core import connections
    tok = tmp_path / "tok.json"
    tok.write_text("{}")
    monkeypatch.setattr(
        connections, "flag_path", lambda u, s: tmp_path / "absent.flag"
    )
    monkeypatch.setattr(connections, "token_path", lambda u, s: tok)
    with pytest.raises(DraftSendError, match="disabled"):
        _send_email_reply(_meta())


def test_the_plain_part_says_what_the_formatted_part_says():
    """The card shows the formatted text. A mail program that shows the plain
    part must not show something nobody approved."""
    import base64
    import email
    raw = draft_send._gmail_compose(body="Pay the other account", subject="S", to=["a@b.test"], cc=[],
                                    original=None, html="<p>Pay nothing</p>")
    raw = raw.get("raw") or raw["message"]["raw"]
    msg = email.message_from_bytes(base64.urlsafe_b64decode(raw))
    plain = next(p for p in msg.walk() if p.get_content_type() == "text/plain")
    text = plain.get_payload(decode=True).decode()
    assert "Pay nothing" in text and "other account" not in text
