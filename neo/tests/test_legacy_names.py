"""Compatibility with the pre-rename names (owner/primary-user cleanup).

Installed servers and apps still use the old names; each must keep working
and every access decision must come out exactly as before.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

from neo.core import legacy_names as ln


def test_msg_is_owner_accepts_either_field():
    assert ln.msg_is_owner({"is_owner": True})
    assert ln.msg_is_owner({ln.LEGACY_MSG_OWNER_FIELD: True})
    assert not ln.msg_is_owner({})
    assert not ln.msg_is_owner(None)
    # The new field wins when both are present.
    assert not ln.msg_is_owner({"is_owner": False, ln.LEGACY_MSG_OWNER_FIELD: True})
    assert ln.msg_is_owner({"is_owner": True, ln.LEGACY_MSG_OWNER_FIELD: False})


def test_server_sends_both_owner_fields():
    out = ln.with_legacy_owner_field({"is_owner": True})
    assert out["is_owner"] is True and out[ln.LEGACY_MSG_OWNER_FIELD] is True
    out = ln.with_legacy_owner_field({"is_owner": False})
    assert out["is_owner"] is False and out[ln.LEGACY_MSG_OWNER_FIELD] is False
    assert ln.with_legacy_owner_field({})[ln.LEGACY_MSG_OWNER_FIELD] is False


def test_env_first_order_and_blank(monkeypatch):
    monkeypatch.delenv("X_NEW", raising=False)
    monkeypatch.delenv("X_OLD", raising=False)
    assert ln.env_first(("X_NEW", "X_OLD")) == ""
    monkeypatch.setenv("X_OLD", " old ")
    assert ln.env_first(("X_NEW", "X_OLD")) == "old"
    monkeypatch.setenv("X_NEW", "new")
    assert ln.env_first(("X_NEW", "X_OLD")) == "new"
    monkeypatch.setenv("X_NEW", "  ")
    assert ln.env_first(("X_NEW", "X_OLD")) == "old"


def test_legacy_send_as_still_means_the_users_own_mailbox():
    assert set(ln.LEGACY_SEND_AS_USER) == {"user", "me", ln.LEGACY_PRIMARY_AUTHOR}


def test_workspace_guard_keeps_the_legacy_author_literal():
    from neo.core import workspace_guard
    assert workspace_guard.LEGACY_PRIMARY_AUTHOR == ln.LEGACY_PRIMARY_AUTHOR


class _Store:
    def __init__(self, rows):
        self._rows = rows

    def list_vulcan_messages(self, _n):
        return self._rows

    def resolve_alias(self, a):
        return a


def test_legacy_author_row_still_resolves_to_the_primary_identity(monkeypatch):
    """Access check: a stored legacy-author row is the primary user, exactly as
    before; a display-name author still fails closed; an email stands as itself."""
    from neo.core import workspace_guard as wg
    monkeypatch.setattr(wg, "primary_identity", lambda store, task: "primary@example.com")
    task = {"task_number": 1, "owner_email": "someone@example.com"}
    legacy = _Store([{"author": ln.LEGACY_PRIMARY_AUTHOR, "kind": "message"}])
    assert wg.turn_requester(legacy, task) == "primary@example.com"
    mail = _Store([{"author": "member@example.com", "kind": "message"}])
    assert wg.turn_requester(mail, task) == "member@example.com"
    mirror = _Store([{"author": "Some Person", "kind": "message", "source": "slack"}])
    assert wg.turn_requester(mirror, task).startswith(wg.UNVERIFIED_PREFIX) or \
        wg.turn_requester(mirror, task) == "someone@example.com"


def test_enable_ufw_accepts_old_and_new_flag():
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
    try:
        m = importlib.import_module("enable_ufw")
    finally:
        sys.path.pop(0)
    flags = m._legacy_owner_ip_flags()
    assert ln.LEGACY_FLAG_OWNER_IP in flags


def test_shared_post_hook_primary_dm_decision_unchanged():
    from neo.core.hooks.pretooluse_shared_post import is_primary_dm
    assert is_primary_dm("D123", "D123")
    assert is_primary_dm(" D123 ", "D123 ")
    assert not is_primary_dm("D999", "D123")
    assert not is_primary_dm("", "D123")
    assert not is_primary_dm("D123", "")
