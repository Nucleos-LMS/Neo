"""Sending as ECHO must work on a card whose draft lives in a connected Google
account — and the From picker must still be on screen to choose it.

A Gmail-backed card is built there so a PDF can ride along as a real
attachment. Two bugs could stop its sender being switched to Neo, one visible.

1. The card printed From as static text whenever the marker carried a `from`
   address. That branch exists so a card showing an EXISTING message prints
   its real sender; it did not distinguish that from an UNSENT draft pinned to
   a connected account, so it removed the only control for sending as Neo.
2. Underneath it, choosing Neo would have failed at Send anyway. The as-Neo
   path composes a fresh message from echo@ and carries the approved files
   over by reading them off the backing draft — through Microsoft Graph only.
   A Gmail draft id is not a Graph id, so the read raised and the send
   refused. Dropping the attachment would have been worse, but the right
   outcome is to read it from Gmail.
"""

import re
import sys
from neo.web.tests._modswap import modswap as _modswap  # noqa: E402
from email.message import EmailMessage
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]

from neo.domain import draft_send  # noqa: E402

CARD_TSX = (
    REPO / "web/src/components/live/EditableEmailDraftCard.tsx"
)


def _part(name: str, data: bytes, ctype: str = "application/pdf"):
    m = EmailMessage()
    maintype, _, subtype = ctype.partition("/")
    m.set_content(data, maintype=maintype, subtype=subtype, filename=name)
    return m


def _patch_gmail(monkeypatch, parts):
    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: object())
    monkeypatch.setattr(
        draft_send,
        "_gmail_fetch_draft",
        lambda svc, did: {"attachment_parts": parts},
    )


META = {
    "type": "email",
    "send_as": "echo",
    "send_via": "google_altpersonal",
    "from": "person02@example.com",
    "draft_id": "r-6265849623850799767",
}


def test_as_echo_reads_attachments_from_the_gmail_draft(monkeypatch):
    """The real failure: a Gmail-backed card sent as Neo must still carry the
    file the human approved, read out of Gmail rather than Graph."""
    _patch_gmail(monkeypatch, [_part("Itemized_Receipt.pdf", b"%PDF-1.4 fake")])

    def _no_graph(*a, **k):  # the old path — any Graph touch is the bug
        raise AssertionError("Graph must not be used for a Google-backed draft")

    _modswap(monkeypatch, "ms_graph", type("M", (), {"GraphClient": _no_graph}))

    out = draft_send._staging_attachments(META["draft_id"], META)
    assert [a["name"] for a in out] == ["Itemized_Receipt.pdf"]
    assert out[0]["content"] == b"%PDF-1.4 fake"
    assert out[0]["contentType"] == "application/pdf"


def test_oversize_gmail_attachment_refuses_rather_than_dropping(monkeypatch):
    """Fail loudly, same contract as the Graph path — never send short."""
    big = b"x" * (draft_send._ATTACH_MAX_BYTES + 1)
    _patch_gmail(monkeypatch, [_part("huge.pdf", big)])
    with pytest.raises(draft_send.DraftSendError) as e:
        draft_send._staging_attachments(META["draft_id"], META)
    assert "too large" in str(e.value)


def test_unreadable_gmail_draft_refuses_rather_than_dropping(monkeypatch):
    def _boom(svc, did):
        raise RuntimeError("draft not found")

    monkeypatch.setattr(draft_send, "_gmail_client", lambda meta, slug: object())
    monkeypatch.setattr(draft_send, "_gmail_fetch_draft", _boom)
    with pytest.raises(draft_send.DraftSendError):
        draft_send._staging_attachments(META["draft_id"], META)


def test_microsoft_backed_draft_still_reads_from_graph(monkeypatch):
    """The ordinary path is untouched: no send_via means the M365 mailbox."""
    seen = {}

    class _G:
        def __init__(self, *a, **k):
            pass

        def list_attachments(self, did):
            seen["listed"] = did
            return [{"id": "att1", "name": "a.pdf", "size": 10}]

        def get_attachment_content(self, did, aid):
            return ("a.pdf", "application/pdf", b"0123456789")

    _modswap(monkeypatch, "ms_graph", type("M", (), {"GraphClient": _G}))
    monkeypatch.setattr(draft_send, "_delegated_token_path", lambda meta: None)
    out = draft_send._staging_attachments("AAMkAD...", {"type": "email", "send_as": "echo"})
    assert seen["listed"] == "AAMkAD..."
    assert out[0]["content"] == b"0123456789"


def test_from_row_shows_the_picker_on_an_unsent_draft():
    """The visible half. The static-sender branch must be gated on the card
    NOT being a draft, so an unsent draft always keeps the You/Neo select."""
    src = CARD_TSX.read_text()
    row = src.split('<Row label="From">', 1)[1].split("</Row>", 1)[0]
    static_branch = row.split("?", 1)[0]
    assert "cardKind !== 'draft'" in static_branch, (
        "an unsent draft carrying a from address must still render the picker"
    )
    # And the "you" option names the account the draft actually sends from.
    assert re.search(r'value="user">\{`You — \$\{draftFromAddress\}`\}', row)
