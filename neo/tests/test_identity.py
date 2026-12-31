"""Identity layer tests: user_aliases storage + resolve_identity.

Covers the ownership-audit fixes: alias map (DB) seeded + idempotent, the
resolver's email/slack/teams/owner paths, and its fail-closed behavior for
identities that can't be proven to be anyone.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest


from neo.core.storage import Store  # noqa: E402


# Aliases are org data (user_aliases rows, seeded per deployment), never
# code -- so the tests insert their own, all on example domains.
EXAMPLE_ALIASES = (
    ("jamie.personal@example.net", "jamie@example.com", "test-audit"),
    ("sam.old@school.example.edu", "sam@example.com", "test-audit"),
    ("jordan@legacy.example.org", "jordan@example.com", "test-audit"),
    ("casey@legacy.example.org", "casey@example.com", "test-audit"),
    ("taylor example", "taylor@example.com", "test-profile"),
)


def _seed(s):
    for alias, canon, src in EXAMPLE_ALIASES:
        s.add_alias(alias, canon, source=src)
    return s


@pytest.fixture
def store(tmp_path):
    return _seed(Store(tmp_path / "state.db"))


@pytest.fixture
def identity(monkeypatch, tmp_path, store):
    """identity module wired to the temp state.db + a clean creds dir so the
    JSON identity registry (connections) starts empty."""
    monkeypatch.setenv("NEO_STATE_DB", str(store.db_path))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("ECHO_PRIMARY_USER", "alex@example.com")
    monkeypatch.setenv("ECHO_OWNER_USER_IDS", "UEXAMPLE01")
    from neo.core import connections
    importlib.reload(connections)
    from neo.core import identity
    importlib.reload(identity)
    return identity


# --------------------------------------------------------------------------- #
# Storage: user_aliases table + helpers
# --------------------------------------------------------------------------- #

def test_seed_aliases_present_and_idempotent(tmp_path):
    db = tmp_path / "state.db"
    s = _seed(Store(db))
    # The seeded aliases resolve…
    assert s.resolve_alias("jamie.personal@example.net") == "jamie@example.com"
    assert s.resolve_alias("sam.old@school.example.edu") == "sam@example.com"
    assert s.resolve_alias("jordan@legacy.example.org") == "jordan@example.com"
    assert s.resolve_alias("casey@legacy.example.org") == "casey@example.com"
    # …and re-seeding on a re-boot doesn't duplicate or clobber them.
    s2 = _seed(Store(db))
    rows = s2.list_aliases()
    assert len([r for r in rows if r["source"] == "test-audit"]) == 4


def test_add_and_resolve_alias_normalized(store):
    assert store.add_alias("  Bob.Old@Corp.COM ", "BOB@example.com") is True
    assert store.resolve_alias("bob.old@corp.com") == "bob@example.com"
    assert store.resolve_alias("BOB.OLD@CORP.COM") == "bob@example.com"
    # idempotent: second insert is a no-op, mapping unchanged
    assert store.add_alias("bob.old@corp.com", "someone.else@example.com") is False
    assert store.resolve_alias("bob.old@corp.com") == "bob@example.com"


def test_add_alias_rejects_garbage(store):
    assert store.add_alias("same@x.com", "same@x.com") is False   # self-map
    assert store.add_alias("", "a@b.com") is False
    assert store.add_alias("a@b.com", "") is False
    # canonical side MUST be an email — a name can't be a canonical identity
    assert store.add_alias("a@b.com", "not-an-email") is False
    assert store.resolve_alias("") is None


def test_name_form_aliases_supported(store):
    """NAME-form aliases (no '@') are real — they
    back outbound Slack resolution. Stored lowercased, whitespace collapsed."""
    assert store.add_alias("  Jordan   EXAMPLE ", "quinn.example@example.com",
                           source="test") is True
    assert store.resolve_alias("jordan example") == "quinn.example@example.com"
    assert store.resolve_alias("JORDAN  EXAMPLE") == "quinn.example@example.com"
    assert store.resolve_alias("jordan") is None  # partial names don't match


def test_seeded_name_alias_resolves(store):
    # Name-form alias (the failure shape) → the canonical email.
    assert store.resolve_alias("Taylor  Example") == "taylor@example.com"


def test_unknown_alias_resolves_to_none(store):
    assert store.resolve_alias("mailbox1115@mail.example") is None


def test_list_aliases_filters_by_canonical(store):
    store.add_alias("l1@x.com", "jamie@example.com")
    got = store.list_aliases("jamie@example.com")
    assert {r["alias"] for r in got} == {"jamie.personal@example.net", "l1@x.com"}


# --------------------------------------------------------------------------- #
# resolve_identity: email path (aliases + normalization)
# --------------------------------------------------------------------------- #

def test_email_alias_maps_to_canonical(identity, store):
    got = identity.resolve_identity(email="Casey@Legacy.Example.ORG", store=store)
    assert got == "casey@example.com"


def test_email_unknown_is_returned_normalized(identity, store):
    # An address we know nothing about is already canonical as far as we know.
    assert identity.resolve_identity(
        email="  Member_b@Example.com ", store=store) == "member_b@example.com"


def test_email_alias_works_without_explicit_store_via_env_db(identity):
    # No store passed → identity reads NEO_STATE_DB read-only.
    assert identity.resolve_identity(
        email="jamie.personal@example.net") == "jamie@example.com"


def test_connections_canonical_user_picks_up_db_alias(identity):
    # The EXTENDED seam: connections.canonical_user (used by token_path,
    # is_primary, the Teams sender mapping) consults user_aliases too.
    from neo.core import connections
    assert connections.canonical_user(
        email="jordan@legacy.example.org") == "jordan@example.com"


# --------------------------------------------------------------------------- #
# resolve_identity: slack path
# --------------------------------------------------------------------------- #

def test_slack_owner_id_is_primary(identity, store):
    assert identity.resolve_identity(
        slack_user_id="UEXAMPLE01", store=store) == "alex@example.com"


def test_slack_uid_resolves_profile_email_then_alias(identity, store, monkeypatch):
    from neo.channels.slack import slack_api
    monkeypatch.setattr(
        slack_api, "user_email",
        lambda uid: "sam.old@school.example.edu" if uid == "UEXAMPLE02" else None,
    )
    got = identity.resolve_identity(slack_user_id="UEXAMPLE02", store=store)
    assert got == "sam@example.com"


def test_slack_uid_without_email_fails_closed(identity, store, monkeypatch):
    from neo.channels.slack import slack_api
    monkeypatch.setattr(slack_api, "user_email", lambda uid: None)
    assert identity.resolve_identity(
        slack_user_id="UBOT000", store=store) is None


def test_slack_api_down_fails_closed(identity, store, monkeypatch):
    from neo.channels.slack import slack_api
    def boom(uid):
        raise RuntimeError("slack down")

    monkeypatch.setattr(slack_api, "user_email", boom)
    assert identity.resolve_identity(
        slack_user_id="U123456", store=store) is None


# --------------------------------------------------------------------------- #
# resolve_identity: teams / phone / nothing
# --------------------------------------------------------------------------- #

def test_teams_email_sender_resolves_with_alias(identity, store):
    assert identity.resolve_identity(
        teams_sender="Sam.Old@School.Example.edu",
        store=store) == "sam@example.com"


def test_teams_bare_aad_object_id_fails_closed(identity, store):
    assert identity.resolve_identity(
        teams_sender="29:1a2b3c4d5e", store=store) is None


def test_no_identity_at_all_is_none(identity, store):
    assert identity.resolve_identity(store=store) is None
    assert identity.resolve_identity(email="", slack_user_id="", store=store) is None


def test_phone_resolves_via_registry(identity, store):
    from neo.core import connections
    connections.register_identity("alex@example.com", phone="+15555550101")
    assert identity.resolve_identity(
        phone="+15555550101", store=store) == "alex@example.com"
    assert identity.resolve_identity(phone="+10000000000", store=store) is None


# --------------------------------------------------------------------------- #
# Read.AI recap attendee auto-share (owner unchanged)
# --------------------------------------------------------------------------- #

def test_recap_attendee_share_org_users_only(identity, store):
    from neo.web.automations import share_recap_with_attendees

    now = 1700000000
    store.add_org_domain("example.com")  # else add_invited_user forces guest
    store.add_org_domain("example.com")
    store.add_invited_user("jamie@example.com", "member", now)
    store.add_invited_user("mailbox1092@mail.example", "guest", now,
                           allow_external_elevated=False)
    tn, _ = store.get_or_create_task(
        thread_ts="readai-M1", session_uuid="s", conversation_id="readai-M1",
        local_task_id="readai-M1", user_message="Recap", now=now,
        task_kind="dm_claude", owner_email="alex@example.com",
    )
    meeting = {
        "owner_email": "jamie@example.com",
        "participants": [
            {"name": "Alex", "email": "jamie.personal@example.net"},  # alias → member
            {"name": "Alex", "email": "alex@example.com"},        # owner → skip
            {"name": "Guest", "email": "mailbox1092@mail.example"},         # guest → skip
            {"name": "Stranger", "email": "mailbox1116@mail.example"},     # unregistered
            {"name": "NoEmail"},
        ],
    }
    # dry-run first: reports without writing
    would = share_recap_with_attendees(store, tn, meeting, apply=False)
    assert would == ["jamie@example.com"]
    assert store.list_task_shares(tn) == []
    # apply: exactly the registered non-guest org user, via readai-attendee
    shared = share_recap_with_attendees(store, tn, meeting)
    assert shared == ["jamie@example.com"]
    rows = store.list_task_shares(tn)
    assert rows and rows[0]["email"] == "jamie@example.com"
    assert rows[0]["via"] == "readai-attendee"
    # owner untouched + idempotent re-run
    assert (store.get_task(tn) or {})["owner_email"] == "alex@example.com"
    assert share_recap_with_attendees(store, tn, meeting) == []
