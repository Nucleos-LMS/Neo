"""Tests for neo/channels/voice/phone_auth.py (PSTN caller → account, slice 1).

The invariant under test is FAIL CLOSED: resolve_caller returns an email only
for a canonical, registered, VERIFIED number whose account still exists —
every other shape (anonymous caller-ID, malformed number, unverified row,
deleted account) resolves to None, and registration/verification respect the
one-number-one-account and actor-permission rules.

Paths are relative to __file__ — never a hardcoded tree (the promotion gate
runs suites in a detached worktree).
"""
import sqlite3
import sys
from pathlib import Path

import pytest


from neo.channels.voice import phone_auth  # noqa: E402


@pytest.fixture()
def db(tmp_path, monkeypatch):
    """Isolated state DB with a users table and three accounts."""
    path = tmp_path / "state.db"
    monkeypatch.setenv("NEO_STATE_DB", str(path))
    conn = sqlite3.connect(str(path))
    conn.execute("CREATE TABLE users (email TEXT PRIMARY KEY, role TEXT)")
    conn.executemany(
        "INSERT INTO users (email, role) VALUES (?, ?)",
        [
            ("avery@org7.example", "super_admin"),
            ("staff29@example.com", "member"),
            ("staff22@example.com", "member"),
        ],
    )
    conn.commit()
    conn.close()
    return path


# ---------------------------------------------------------------- normalize

@pytest.mark.parametrize(
    "raw,canon",
    [
        ("+14135550100", "+14135550100"),
        ("(413) 555-0100", "+14135550100"),
        ("413.555.0100", "+14135550100"),
        ("4135550100", "+14135550100"),
        ("14135550100", "+14135550100"),
        ("+44 20 7946 0958", "+442079460958"),
        (" +1 413-555-0100 ", "+14135550100"),
    ],
)
def test_normalize_canonical_forms(raw, canon):
    assert phone_auth.normalize(raw) == canon


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "",
        "   ",
        "anonymous",
        "Restricted",
        "unknown",
        "withheld",
        "+266696687",  # Twilio's literal "anonymous"
        "555-0100",  # 7 digits, no country context — ambiguous
        "123456789",  # 9 digits
        "26669668712345678",  # > 15 digits with +? no — no plus, 17 digits
        "ext. abc",
    ],
)
def test_normalize_rejects_non_identities(raw):
    assert phone_auth.normalize(raw) is None


def test_normalize_plus_length_bounds():
    assert phone_auth.normalize("+123456") is None  # 6 digits, too short
    assert phone_auth.normalize("+" + "1" * 16) is None  # 16 digits, too long


# ----------------------------------------------------------------- register

def test_register_self_then_resolution_requires_verification(db):
    out = phone_auth.register("staff29@example.com", "(413) 555-0100", actor="staff29@example.com")
    assert out == {"number": "+14135550100", "email": "staff29@example.com", "verified": False}
    # registered but UNVERIFIED → still nobody
    assert phone_auth.resolve_caller("+14135550100") is None
    assert phone_auth.mark_verified("+14135550100", actor="staff29@example.com")
    assert phone_auth.resolve_caller("4135550100") == "staff29@example.com"


def test_register_on_other_account_needs_super_admin(db):
    with pytest.raises(PermissionError):
        phone_auth.register("staff22@example.com", "+14135550101", actor="staff29@example.com")
    # super admin may
    out = phone_auth.register("staff22@example.com", "+14135550101", actor="avery@org7.example")
    assert out["email"] == "staff22@example.com"


def test_register_refuses_number_owned_by_another_account(db):
    phone_auth.register("staff29@example.com", "+14135550100", actor="staff29@example.com")
    with pytest.raises(ValueError):
        phone_auth.register("staff22@example.com", "+14135550100", actor="avery@org7.example")
    # re-registering to the SAME account is idempotent, not an error
    out = phone_auth.register("staff29@example.com", "413-555-0100", actor="avery@org7.example")
    assert out["number"] == "+14135550100"


def test_register_unknown_account_or_bad_number_refused(db):
    with pytest.raises(ValueError):
        phone_auth.register("ghost@org7.example", "+14135550100", actor="avery@org7.example")
    with pytest.raises(ValueError):
        phone_auth.register("staff22@example.com", "anonymous", actor="staff22@example.com")


# ------------------------------------------------------------ verify / remove

def test_mark_verified_permissions(db):
    phone_auth.register("staff22@example.com", "+14135550102", actor="staff22@example.com")
    with pytest.raises(PermissionError):
        phone_auth.mark_verified("+14135550102", actor="staff29@example.com")
    assert phone_auth.mark_verified("+14135550102", actor="avery@org7.example")
    assert phone_auth.resolve_caller("+14135550102") == "staff22@example.com"


def test_mark_verified_unknown_number_false(db):
    assert phone_auth.mark_verified("+14135550107", actor="avery@org7.example") is False


def test_unregister_permissions_and_effect(db):
    phone_auth.register("staff22@example.com", "+14135550103", actor="staff22@example.com")
    phone_auth.mark_verified("+14135550103", actor="staff22@example.com")
    with pytest.raises(PermissionError):
        phone_auth.unregister("+14135550103", actor="staff29@example.com")
    assert phone_auth.unregister("+14135550103", actor="staff22@example.com")
    assert phone_auth.resolve_caller("+14135550103") is None
    assert phone_auth.unregister("+14135550103", actor="staff22@example.com") is False


# ------------------------------------------------------------- resolve_caller

def test_resolve_caller_fail_closed_shapes(db):
    # nothing registered at all
    assert phone_auth.resolve_caller("+14135550100") is None
    # anonymous / malformed never resolve
    assert phone_auth.resolve_caller("anonymous") is None
    assert phone_auth.resolve_caller(None) is None
    assert phone_auth.resolve_caller("+266696687") is None


def test_resolve_caller_deleted_account_is_none(db):
    phone_auth.register("staff22@example.com", "+14135550104", actor="staff22@example.com")
    phone_auth.mark_verified("+14135550104", actor="staff22@example.com")
    assert phone_auth.resolve_caller("+14135550104") == "staff22@example.com"
    conn = sqlite3.connect(str(db))
    conn.execute("DELETE FROM users WHERE email='staff22@example.com'")
    conn.commit()
    conn.close()
    assert phone_auth.resolve_caller("+14135550104") is None


def test_resolve_caller_no_users_table_fails_closed(tmp_path, monkeypatch):
    path = tmp_path / "bare.db"
    monkeypatch.setenv("NEO_STATE_DB", str(path))
    # user_phones row exists but there is NO users table → None, never a crash
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE user_phones (number TEXT PRIMARY KEY, email TEXT NOT NULL,"
        " verified_at INTEGER, created_at INTEGER NOT NULL, created_by TEXT NOT NULL)"
    )
    conn.execute(
        "INSERT INTO user_phones VALUES ('+14135550100','staff22@example.com',1,1,'staff22@example.com')"
    )
    conn.commit()
    conn.close()
    assert phone_auth.resolve_caller("+14135550100") is None


# ------------------------------------------------------------- list_numbers

def test_list_numbers(db):
    assert phone_auth.list_numbers("staff22@example.com") == []
    phone_auth.register("staff22@example.com", "+14135550105", actor="staff22@example.com")
    rows = phone_auth.list_numbers("staff22@example.com")
    assert rows[0]["number"] == "+14135550105" and rows[0]["verified"] is False
    phone_auth.mark_verified("+14135550105", actor="staff22@example.com")
    assert phone_auth.list_numbers("staff22@example.com")[0]["verified"] is True
    assert phone_auth.list_numbers("") == []
