"""Sending a card AS ECHO must carry the approved draft's files.

A card can be approved showing two attachments and then sent as Neo. If the
delivered mail has `hasAttachments: false`, and the staging draft holding the
files is deleted by the same send, nothing survives to re-send.

The cause is structural: `send_as="echo"` does NOT send the approved draft. It
composes a FRESH message out of echo@'s own mailbox from the card's text and
recipients, so the files have to be carried onto that copy explicitly, the way
the Gmail path already does.

Second defect, same path: the reply-all branch re-derived recipients from
whatever copy of the thread echo@ happened to hold, so a card narrowed to ONE
recipient delivered to two.
"""
import sys
from pathlib import Path

import pytest


from neo.domain import draft_send  # noqa: E402


class _FakeDelegated:
    """The task owner's mailbox — where the staging draft lives."""

    def __init__(self, attachments=None, raise_on_content=False):
        self._atts = attachments if attachments is not None else [
            {"id": "A1", "name": "photo.jpg", "size": 1200,
             "contentType": "image/jpeg", "isInline": False},
            {"id": "A2", "name": "agreement.pdf", "size": 900,
             "contentType": "application/pdf", "isInline": False},
        ]
        self._raise = raise_on_content

    def list_attachments(self, message_id):
        return list(self._atts)

    def get_attachment_content(self, message_id, attachment_id):
        if self._raise:
            raise RuntimeError("Graph 500")
        a = next(x for x in self._atts if x["id"] == attachment_id)
        return a["name"], a["contentType"], b"x" * int(a["size"])


class _FakeAppClient:
    """echo@'s shared mailbox."""

    def __init__(self, thread_id="SENT-1"):
        self._thread_id = thread_id
        self.replied = None
        self.sent_fresh = None

    def list_inbox(self, *, top=25, since_iso=None):
        return []

    def list_sent(self, *, top=25):
        return [{"id": self._thread_id, "subject": "Sample enrollment"}] \
            if self._thread_id else []

    def reply_all_to_message(self, mid, *, body_html, cc=None, to=None,
                             attachments=None):
        self.replied = {"mid": mid, "cc": cc, "to": to,
                        "attachments": attachments or []}

    def send_mail(self, *, to, subject, body_html, cc=None, attachments=None):
        self.sent_fresh = {"to": to, "cc": cc, "subject": subject,
                           "attachments": attachments or []}


REAL_DRAFT_ID = "AAMkADAwMDAwMDAwLTAwMDA="


def _patch(monkeypatch, app_client, delegated):
    from neo.domain import email_app
    from neo.domain import ms_graph
    monkeypatch.setattr(email_app, "AppOnlyGraphClient", lambda: app_client)
    monkeypatch.setattr(email_app, "echo_mailbox", lambda: "echo@example.com")
    monkeypatch.setattr(ms_graph, "GraphClient",
                        lambda *a, **k: delegated)
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda meta: None)


def _meta(**over):
    meta = {
        "type": "email",
        "send_as": "echo",
        "subject": "Sample enrollment",
        "body": "Both documents are attached.",
        "to": ["quinn.example@example.com"],
        "cc": [],
        "draft_id": REAL_DRAFT_ID,
    }
    meta.update(over)
    return meta


class TestAttachmentsSurvive:
    def test_reply_all_carries_every_file(self, monkeypatch):
        app, deleg = _FakeAppClient(), _FakeDelegated()
        _patch(monkeypatch, app, deleg)

        draft_send._send_email_reply(_meta())

        assert app.replied is not None, "should have replied in-thread"
        names = [a["name"] for a in app.replied["attachments"]]
        assert names == ["photo.jpg", "agreement.pdf"]
        assert all(a["content"] for a in app.replied["attachments"])

    def test_fresh_send_carries_every_file(self, monkeypatch):
        # No matching thread in echo@'s mailbox -> the fresh-compose branch.
        app, deleg = _FakeAppClient(thread_id=None), _FakeDelegated()
        _patch(monkeypatch, app, deleg)

        draft_send._send_email_reply(_meta(subject="A brand new subject"))

        assert app.sent_fresh is not None
        assert [a["name"] for a in app.sent_fresh["attachments"]] == [
            "photo.jpg", "agreement.pdf"]

    def test_inline_images_are_not_re_attached(self, monkeypatch):
        """An inline image is part of the body, re-rendered from the card's
        text — attaching it again would deliver a stray duplicate file."""
        app = _FakeAppClient()
        deleg = _FakeDelegated(attachments=[
            {"id": "A1", "name": "sig.png", "size": 10,
             "contentType": "image/png", "isInline": True},
            {"id": "A2", "name": "real.pdf", "size": 20,
             "contentType": "application/pdf", "isInline": False},
        ])
        _patch(monkeypatch, app, deleg)

        draft_send._send_email_reply(_meta())

        assert [a["name"] for a in app.replied["attachments"]] == ["real.pdf"]

    def test_synthetic_card_has_no_staging_draft_to_read(self, monkeypatch):
        """A synthetic id isn't a mailbox draft; there are no files to carry
        and the send must not go looking for them."""
        app, deleg = _FakeAppClient(), _FakeDelegated()
        _patch(monkeypatch, app, deleg)

        draft_send._send_email_reply(_meta(draft_id="emailreply-2627"))

        assert app.replied["attachments"] == []


class TestRefusesRatherThanDropping:
    def test_unreadable_attachment_refuses_the_send(self, monkeypatch):
        """Silently sending without the file is the bug. Fail loudly: the
        staging draft still holds the files, so the human can retry."""
        app = _FakeAppClient()
        deleg = _FakeDelegated(raise_on_content=True)
        _patch(monkeypatch, app, deleg)

        with pytest.raises(draft_send.DraftSendError) as e:
            draft_send._send_email_reply(_meta())

        assert "photo.jpg" in str(e.value)
        assert app.replied is None and app.sent_fresh is None

    def test_oversize_attachment_refuses_with_the_way_out(self, monkeypatch):
        app = _FakeAppClient()
        deleg = _FakeDelegated(attachments=[
            {"id": "A1", "name": "huge.pdf", "size": 9 * 1024 * 1024,
             "contentType": "application/pdf", "isInline": False},
        ])
        _patch(monkeypatch, app, deleg)

        with pytest.raises(draft_send.DraftSendError) as e:
            draft_send._send_email_reply(_meta())

        msg = str(e.value)
        assert "huge.pdf" in msg
        assert "your own address" in msg, "must name the path that works"
        assert app.replied is None


class TestApprovedRecipientsWin:
    def test_real_draft_to_overrides_thread_inheritance(self, monkeypatch):
        """replyAll re-addresses from echo@'s copy of the thread, which may
        list people the card did not. A real draft's To is what was on screen,
        so it wins."""
        app, deleg = _FakeAppClient(), _FakeDelegated()
        _patch(monkeypatch, app, deleg)

        draft_send._send_email_reply(_meta())

        assert app.replied["to"] == ["quinn.example@example.com"]

    def test_synthetic_card_goes_only_to_the_people_on_the_card(self, monkeypatch):
        """The message a reply hangs on is a field a turn wrote. Its people are
        not on the card, so the person who pressed Send never approved them."""
        app, deleg = _FakeAppClient(), _FakeDelegated()
        _patch(monkeypatch, app, deleg)

        draft_send._send_email_reply(_meta(draft_id="emailreply-2627"))

        assert app.replied["to"] == ["quinn.example@example.com"]

    def test_a_card_that_names_nobody_is_not_sent(self, monkeypatch):
        app, deleg = _FakeAppClient(), _FakeDelegated()
        _patch(monkeypatch, app, deleg)

        with pytest.raises(draft_send.DraftSendError, match="names no recipient"):
            draft_send._send_email_reply(_meta(draft_id="emailreply-2627", to=[]))

        assert app.replied is None

    @pytest.mark.parametrize("cc", [[], ["avery.example@example.com"]])
    @pytest.mark.parametrize("thread", ["SENT-1", None])
    def test_nobody_gets_a_copy_the_card_does_not_name(self, monkeypatch, thread, cc):
        """Neo used to add its own mailbox and the first administrator to Cc by
        itself. Whoever pressed Send never saw that, and the administrator got
        to read another member's mail."""
        app, deleg = _FakeAppClient(thread_id=thread), _FakeDelegated()
        _patch(monkeypatch, app, deleg)
        monkeypatch.setattr(draft_send._neo_oc(), "primary_user_email",
                            lambda *a, **k: "first.admin@example.com")

        draft_send._send_email_reply(_meta(cc=list(cc)))

        sent = app.replied or app.sent_fresh
        assert sent["to"] == ["quinn.example@example.com"]
        assert (sent["cc"] or []) == cc
