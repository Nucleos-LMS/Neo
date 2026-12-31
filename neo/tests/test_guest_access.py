"""Guest tier: externals invited via a shared thread get
role='guest' — shared-threads-only, no task creation. Full membership requires
an org-domain address or an explicit super-admin elevation.

External people must join as guests: a full member could open fresh tasks
against the org's Neo."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


from neo.core.storage import Store  # noqa: E402


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "state.db")
    s.add_org_domain("example.com", added_by="test")
    s.add_org_domain("example.org", added_by="test")
    return s


def test_external_invite_is_forced_to_guest(store):
    # Whatever role the caller asks for, an external lands as guest…
    u = store.add_invited_user("member_f.johnson@partner-ed.example", role="member")
    assert u["role"] == "guest"
    u = store.add_invited_user("member_g.sample@assoc.example", role="admin")
    assert u["role"] == "guest"


def test_org_domain_invite_keeps_requested_role(store):
    u = store.add_invited_user("newhire@example.com", role="member")
    assert u["role"] == "member"
    u = store.add_invited_user("consultant@example.org", role="admin")
    assert u["role"] == "admin"


def test_super_admin_can_elevate_external(store):
    # The Org-UI path (super-admin-gated) passes allow_external_elevated.
    u = store.add_invited_user(
        "partner@partner-ed.example", role="member", allow_external_elevated=True,
    )
    assert u["role"] == "member"


def test_guest_is_a_valid_role_for_set_user_role(store):
    store.add_invited_user("x@example.com", role="member")
    u = store.set_user_role("x@example.com", "guest")
    assert u["role"] == "guest"


def test_is_org_domain_email(store):
    assert store.is_org_domain_email("a@example.com") is True
    assert store.is_org_domain_email("b@Example.org") is True
    assert store.is_org_domain_email("c@partner-ed.example") is False
    assert store.is_org_domain_email("") is False


# --- Sharing a thread with an external must let them IN ---
# A task_shares row alone admits nobody: email_allowed_by_db accepts an org
# domain or a users row and nothing else. So a person invited to a shared
# thread got Neo's "sign in with this email address" invite and then "You're
# not on the guest list."


def test_invite_share_provisions_a_guest(store):
    assert store.get_user("person08@partner-ed.example") is None
    assert store.share_task(3036, "person08@partner-ed.example",
                            shared_by="alex@example.com", via="send-confirmed",
                            invite=True) is True
    u = store.get_user("person08@partner-ed.example")
    assert u is not None and u["role"] == "guest"
    # ...and that row is what the login gate actually reads.
    assert store.email_allowed_by_db("person08@partner-ed.example") is True


def test_invite_share_keeps_org_member_role(store):
    store.share_task(7, "newhire@example.com", via="manual", invite=True)
    assert store.get_user("newhire@example.com")["role"] == "member"


def test_passive_share_does_not_mint_a_user(store):
    """Harvested participants (whoever was on an email/Slack/Teams thread) are
    recorded, not invited — a CC line must not grow the org roster."""
    assert store.share_task(8, "mailbox1103@mail.example", via="email-thread") is True
    assert store.get_user("mailbox1103@mail.example") is None
    assert store.email_allowed_by_db("mailbox1103@mail.example") is False


def test_invite_share_is_idempotent_and_never_demotes(store):
    store.add_invited_user("boss@example.com", role="admin")
    store.share_task(9, "boss@example.com", via="manual", invite=True)
    assert store.get_user("boss@example.com")["role"] == "admin"
    # Re-sharing an existing participant still returns False (no new row) and
    # leaves the user untouched.
    assert store.share_task(9, "boss@example.com", via="manual", invite=True) is False
    assert store.get_user("boss@example.com")["role"] == "admin"


def test_guest_minted_by_share_can_reach_that_task(store):
    store.share_task(3036, "person08@partner-ed.example", via="send-confirmed", invite=True)
    assert store.task_shared_with(3036, "person08@partner-ed.example") is True
    assert store.task_shared_with(3037, "person08@partner-ed.example") is False
