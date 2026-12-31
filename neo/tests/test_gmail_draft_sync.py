"""Gmail-backed draft cards: edit in place, sync both ways, never lose an
attachment.

Regression on a Gmail thread: the card could not edit a Gmail draft, sending
stripped its attachments, and the card did not show them.

Three root causes, one provider gap:
  1. _provider_update_draft's docstring promised Gmail but only tried Graph
     clients — every card edit on a Gmail-backed draft 502'd.
  2. _send_gmail rebuilt a bare text+html message and drafts().update REPLACES
     the whole MIME — attachments were destroyed in the instant before send.
  3. The live-mirror in /drafts/{id}/status explicitly skipped Gmail ("the
     card is authoritative"), so Gmail-side edits and attachments never
     reached the card.

These tests run against a fake Gmail service; no network.
"""
from __future__ import annotations

import base64
import email
import sys
from email import policy
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import pytest
from neo.domain import draft_send  # noqa: E402


def _raw_draft_with_attachment(body="original body from gmail",
                               subject="Re: Project plan",
                               attach_name="quote.pdf",
                               attach_bytes=b"%PDF-1.4 fake"):
    outer = MIMEMultipart("mixed")
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(body, "plain"))
    alt.attach(MIMEText(f"<p>{body}</p>", "html"))
    outer.attach(alt)
    part = MIMEBase("application", "pdf")
    part.set_payload(attach_bytes)
    email.encoders.encode_base64(part)
    part.add_header("Content-Disposition", "attachment", filename=attach_name)
    outer.attach(part)
    outer["To"] = "jordan.sample@example.net"
    outer["Subject"] = subject
    outer["In-Reply-To"] = "<msg-123@hotmail.com>"
    outer["References"] = "<msg-100@hotmail.com> <msg-123@hotmail.com>"
    return base64.urlsafe_b64encode(outer.as_bytes()).decode()


class _FakeDrafts:
    def __init__(self, raw):
        self._raw = raw
        self.updates = []
        self.sends = []

    def get(self, userId, id, **kw):
        raw = self._raw
        return type("R", (), {"execute": lambda s: {
            "id": id, "message": {"raw": raw, "threadId": "thr-9"}}})()

    def update(self, userId, id, body):
        self.updates.append(body)
        return type("R", (), {"execute": lambda s: {"id": id}})()

    def send(self, userId, body):
        self.sends.append(body)
        return type("R", (), {"execute": lambda s: {"id": body.get("id")}})()


class _FakeSvc:
    def __init__(self, raw):
        self.drafts_api = _FakeDrafts(raw)

    def users(self):
        svc = self

        class _U:
            def drafts(self):
                return svc.drafts_api

            def messages(self):
                raise AssertionError("real drafts must send via drafts().send")
        return _U()


def _pushed_message(fake):
    pushed = fake.drafts_api.updates or fake.drafts_api.sends
    assert pushed, "neither an update nor a send"
    raw = pushed[-1]["message"]["raw"]
    return email.message_from_bytes(
        base64.urlsafe_b64decode(raw.encode()), policy=policy.default)


def _attachment_names(msg):
    return [p.get_filename() for p in msg.walk()
            if p.get_filename() or str(p.get("Content-Disposition") or ""
                                       ).lower().startswith("attachment")]


# --- 1. SEND preserves attachments + threading ----------------------------------

def test_send_preserves_attachments_and_reply_headers(monkeypatch):
    fake = _FakeSvc(_raw_draft_with_attachment())
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: fake)
    draft_send._send_gmail({
        "send_via": "google_altpersonal", "draft_id": "r-abc123xyz",
        "body": "edited body from the card", "subject": "Re: Project plan",
        "to": ["jordan.sample@example.net"],
    })
    msg = _pushed_message(fake)
    assert _attachment_names(msg) == ["quote.pdf"], (
        "the attachment must survive the pre-send WYSIWYG update"
    )
    # The card's edited body is what ships…
    texts = [p.get_content() for p in msg.walk()
             if p.get_content_type() == "text/plain"]
    assert any("edited body from the card" in t for t in texts)
    # …threaded as a reply, in the same Gmail thread.
    assert msg["In-Reply-To"] == "<msg-123@hotmail.com>"
    assert "References" in msg
    (sent,) = fake.drafts_api.sends      # one call, the checked message in it
    assert sent["message"]["threadId"] == "thr-9" and sent["id"] == "r-abc123xyz"
    assert fake.drafts_api.updates == []


def test_send_without_attachments_stays_plain_alternative(monkeypatch):
    outer = MIMEMultipart("alternative")
    outer.attach(MIMEText("plain draft", "plain"))
    outer["To"] = "x@y.com"
    raw = base64.urlsafe_b64encode(outer.as_bytes()).decode()
    fake = _FakeSvc(raw)
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: fake)
    draft_send._send_gmail({
        "send_via": "google_altpersonal", "draft_id": "r-noatt",
        "body": "hello", "to": ["x@y.com"],
    })
    msg = _pushed_message(fake)
    assert msg.get_content_type() == "multipart/alternative"
    assert _attachment_names(msg) == []


# --- 2. EDIT: pull-before-push, unedited fields keep remote values --------------

def test_update_pushes_card_edit_and_keeps_attachments(monkeypatch):
    fake = _FakeSvc(_raw_draft_with_attachment())
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: fake)
    out = draft_send.gmail_update_draft(
        {"send_via": "google_altpersonal", "draft_id": "r-abc",
         "_sender_email": "alex@example.com"},
        body="tightened wording",
    )
    msg = _pushed_message(fake)
    assert _attachment_names(msg) == ["quote.pdf"]
    assert out["attachments"][0]["name"] == "quote.pdf"
    texts = [p.get_content() for p in msg.walk()
             if p.get_content_type() == "text/plain"]
    assert any("tightened wording" in t for t in texts)


def test_update_of_cc_alone_keeps_the_remote_body(monkeypatch):
    """Bidirectional rule: Alex polishes the body in the Gmail app, then adds
    a Cc on the card — the Gmail-side body must NOT be clobbered by the
    card's stale copy."""
    fake = _FakeSvc(_raw_draft_with_attachment(body="polished in gmail app"))
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: fake)
    draft_send.gmail_update_draft(
        {"send_via": "google_altpersonal", "draft_id": "r-abc",
         "body": "stale card copy", "to": ["jordan.sample@example.net"]},
        cc=["drew@example.com"],  # ONLY the cc was edited
    )
    msg = _pushed_message(fake)
    texts = [p.get_content() for p in msg.walk()
             if p.get_content_type() == "text/plain"]
    assert any("polished in gmail app" in t for t in texts), (
        "unedited fields must keep the REMOTE value"
    )
    assert "drew@example.com" in (msg["Cc"] or "")


# --- 3. FETCH: what the status mirror feeds the card ---------------------------

def test_fetch_surfaces_text_and_attachment_chips(monkeypatch):
    fake = _FakeSvc(_raw_draft_with_attachment())
    got = draft_send._gmail_fetch_draft(fake, "r-abc")
    assert got["text"] == "original body from gmail"
    assert got["threadId"] == "thr-9"
    a = got["attachments"][0]
    assert a["name"] == "quote.pdf"
    assert a["size"] == len(b"%PDF-1.4 fake")
    assert a["contentType"] == "application/pdf"
    assert a["id"] == "gmail:0"


# --- 4. the PATCH seam dispatches gmail -----------------------------------------

def test_provider_update_dispatches_gmail(monkeypatch):
    import json as _json
    import neo.web.routes.tasks as vt

    calls = []
    from neo.domain import draft_send as ds
    monkeypatch.setattr(ds, "gmail_update_draft",
                        lambda meta, **kw: calls.append((meta, kw)) or {})
    draft = {"draft_meta_json": _json.dumps({
        "type": "email", "send_via": "google_altpersonal",
        "draft_id": "r-real123",
    })}

    class _NoUpdater:  # the prod send module exposes no update_draft
        pass

    vt._provider_update_draft(bot=_NoUpdater(), task={"owner_email": "alex@example.com"},
                              draft=draft, fields={"body": "new"})
    assert len(calls) == 1
    meta, kw = calls[0]
    assert kw["body"] == "new" and kw["subject"] is None
    assert meta["_sender_email"] == "alex@example.com"


# --- 5. attachment ids + download ------------------------------------------------

def test_fetched_attachments_carry_downloadable_ids(monkeypatch):
    fake = _FakeSvc(_raw_draft_with_attachment())
    got = draft_send._gmail_fetch_draft(fake, "r-abc")
    assert got["attachments"][0]["id"] == "gmail:0"


def test_attachment_content_returns_the_right_bytes(monkeypatch):
    fake = _FakeSvc(_raw_draft_with_attachment(
        attach_name="quote.pdf", attach_bytes=b"%PDF-1.4 realbytes"))
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: fake)
    name, ctype, raw = draft_send.gmail_attachment_content(
        {"send_via": "google_altpersonal", "draft_id": "r-abc",
         "_sender_email": "alex@example.com"}, "gmail:0")
    assert name == "quote.pdf"
    assert ctype == "application/pdf"
    assert raw == b"%PDF-1.4 realbytes"


def test_stale_attachment_index_raises_keyerror(monkeypatch):
    fake = _FakeSvc(_raw_draft_with_attachment())
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: fake)
    with pytest.raises(KeyError):
        draft_send.gmail_attachment_content(
            {"send_via": "google_x", "draft_id": "r-abc",
             "_sender_email": "n@x.com"}, "gmail:9")


# --- 6. send stamps From so a reply we authored isn't tagged "received" ---------

def test_send_stamps_from_with_the_sending_account(monkeypatch, tmp_path):
    fake = _FakeSvc(_raw_draft_with_attachment())
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: fake)
    monkeypatch.setattr(draft_send, "_gmail_account_email",
                        lambda meta: "person02@example.com")
    meta = {"send_via": "google_altpersonal", "draft_id": "r-abc",
            "from": "jordan.sample@example.net",  # inherited from the source reply
            "body": "reply text", "to": ["jordan.sample@example.net"]}
    draft_send._send_gmail(meta)
    assert meta["from"] == "person02@example.com", (
        "the sending account is the real From — not the person we replied to"
    )
