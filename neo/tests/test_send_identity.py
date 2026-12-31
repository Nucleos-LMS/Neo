"""Determinism guard for email send identity.

The card's From selector and the actual sender MUST agree: a card
that says "You" must never send from echo@. ``resolve_send_as`` is the single
rule; this test mirrors the frontend's asSendAs() and asserts parity for every
case, so any future drift in the default fails here instead of in a live send.
"""
import os
import sys


from neo.domain.draft_send import resolve_send_as  # noqa: E402


def _card_from(send_as):
    """Mirror EditableEmailDraftCard.asSendAs(): echo only when exactly 'echo'."""
    return "echo" if send_as == "echo" else "user"


def test_send_identity_matches_card_for_every_case():
    # Byte-identical to the shipped card, so parity holds for ANY value.
    for send_as in (None, "", "user", "echo", "ECHO", "Neo", " echo ", "usr"):
        meta = {"type": "email_reply", "send_as": send_as}
        backend = resolve_send_as(meta)          # who it sends as
        card = _card_from(send_as)               # what the card displays
        assert backend == card, (send_as, backend, card)


def test_unset_defaults_to_user_not_echo():
    # Unset must be "user" (from Alex), never "echo".
    assert resolve_send_as({}) == "user"
    assert resolve_send_as({"type": "email_reply"}) == "user"


def test_explicit_echo_is_honored():
    assert resolve_send_as({"send_as": "echo"}) == "echo"
    # Only an exact "echo" is echo — matches the card, so no From surprise.
    assert resolve_send_as({"send_as": "ECHO"}) == "user"


def test_explicit_user_stays_user():
    assert resolve_send_as({"send_as": "user"}) == "user"


# --- Impersonation guard: send-as-user must use the OWNER's own mailbox, never
#     silently the primary user's token (the review swarm's CRITICAL finding). ---
import pytest  # noqa: E402
from neo.domain.draft_send import _delegated_token_path, DraftSendError  # noqa: E402


def test_delegated_token_primary_uses_default(monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    monkeypatch.delenv("NEO_PRINCIPAL_FAILOPEN", raising=False)
    # Primary → None → ms_graph's DEFAULT_TOKEN_PATH.
    assert _delegated_token_path({"_sender_email": "alex@example.com"}) is None
    # An unset sender is NOT the primary any more (multi-user phase 2): it is
    # refused, so nobody's send rides the primary's mailbox by accident...
    with pytest.raises(DraftSendError):
        _delegated_token_path({"_sender_email": ""})
    with pytest.raises(DraftSendError):
        _delegated_token_path({})
    # ...except behind the rollback switch, which restores the old mapping.
    monkeypatch.setenv("NEO_PRINCIPAL_FAILOPEN", "1")
    assert _delegated_token_path({"_sender_email": ""}) is None
    assert _delegated_token_path({}) is None


# identity/gating: the send path now resolves through the choke point
# connections.credentials_for (Rule 2) — these tests pin THAT seam.

def test_delegated_token_nonprimary_without_own_mailbox_refuses(monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    from neo.core import connections
    monkeypatch.setattr(
        connections, "credentials_for",
        lambda req, slug, **kw: connections.CredentialGrant(
            slug, req, None, None, "split", "none"),
    )
    # A teammate with no connected mailbox must be REFUSED, not sent as Alex.
    with pytest.raises(DraftSendError):
        _delegated_token_path({"_sender_email": "member_d@example.com"})


def test_delegated_token_nonprimary_with_own_mailbox_uses_it(monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    from neo.core import connections
    from pathlib import Path
    own = Path("/creds/users/member_d@example.com/ms_graph.json")
    monkeypatch.setattr(
        connections, "credentials_for",
        lambda req, slug, **kw: connections.CredentialGrant(
            slug, req, req, own, "split", "own"),
    )
    assert _delegated_token_path({"_sender_email": "member_d@example.com"}) == own


def test_delegated_token_org_leg_is_refused_for_send(monkeypatch):
    # An org/approval-gated mailbox grant is NOT auto-usable for a send-as-user
    # — only the sender's OWN mailbox may carry their name. Refuse.
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    from neo.core import connections
    from pathlib import Path
    monkeypatch.setattr(
        connections, "credentials_for",
        lambda req, slug, **kw: connections.CredentialGrant(
            slug, req, "org", Path("/creds/ms_graph_token.json"), "split", "org"),
    )
    with pytest.raises(DraftSendError):
        _delegated_token_path({"_sender_email": "member_d@example.com"})
