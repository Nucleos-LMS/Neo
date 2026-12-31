"""A chat-channel display name is not an identity.

Slack and Teams mirror rows store the sender's DISPLAY text as ``author``.
turn_requester used to send any non-email author to the task OWNER, so a
member posting via Slack/Teams into a super-admin-owned thread got an
UNGUARDED turn acting as the owner; and a member whose display name was
the legacy author label or an email got primary/owner semantics outright.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import sys
from pathlib import Path
from neo.core.workspace_guard import (  # noqa: E402
    UNVERIFIED_PREFIX,
    ensure_workspace_guard,
    requester_is_super_admin,
    safe_channel_author,
    turn_requester,
)


class _Store:
    def __init__(self, msgs):
        self._msgs = msgs

    def list_vulcan_messages(self, task_number, since_id=0):
        return list(self._msgs)

    def get_user(self, email):
        return {"alex@example.com": {"role": "super_admin"},
                "jordan@example.com": {"role": "member"}}.get(email)


TASK = {"task_number": 9, "owner_email": "alex@example.com"}


def test_slack_display_name_row_fails_closed(tmp_path):
    st = _Store([{"author": "Jordan Member", "source": "slack", "kind": "message"}])
    req = turn_requester(st, TASK)
    assert req == UNVERIFIED_PREFIX + "jordan member"
    assert requester_is_super_admin(req, st) is False
    assert ensure_workspace_guard(tmp_path, owner_email=TASK["owner_email"],
                                  store=st, requester_email=req) is True


def test_teams_display_name_row_fails_closed():
    st = _Store([{"author": "Jordan Member", "source": "teams", "kind": "message"}])
    assert turn_requester(st, TASK).startswith(UNVERIFIED_PREFIX)


def test_system_authors_still_fall_back_to_owner():
    # reminders / cross-task posts are written by Neo, not typed display text
    for row in ({"author": "reminder", "source": "vulcan"},
                {"author": "task:12", "source": "vulcan"}):
        st = _Store([dict(row, kind="message")])
        assert turn_requester(st, TASK) == "alex@example.com"


def test_owner_and_email_rows_unchanged(monkeypatch):
    # The legacy owner literal resolves to the primary user's REAL email (here
    # no primary is configured, so the task owner) — never a bare None, which
    # no longer means super admin.
    from neo.core import org_config
    monkeypatch.setattr(org_config, "primary_user_email", lambda **kw: "")
    st = _Store([{"author": LEGACY_PRIMARY_AUTHOR, "source": "slack", "kind": "message"}])
    assert turn_requester(st, TASK) == "alex@example.com"
    st = _Store([{"author": "jordan@example.com", "source": "teams", "kind": "message"}])
    assert turn_requester(st, TASK) == "jordan@example.com"


def test_safe_channel_author_blocks_impersonating_names():
    for bad in (LEGACY_PRIMARY_AUTHOR, f" {LEGACY_PRIMARY_AUTHOR.upper()} ", "alex@example.com", "echo", "vulcan",
                "reminder", "task:5", "unverified:x", ""):
        out = safe_channel_author(bad, "U123")
        assert out == "user-U123", bad
        assert "@" not in out and out.lower() not in (LEGACY_PRIMARY_AUTHOR, "echo")
    assert safe_channel_author("Jordan Member", "U123") == "Jordan Member"
    assert "@" not in safe_channel_author(LEGACY_PRIMARY_AUTHOR, "jordan@example.com")


def test_slack_resolve_display_author_sanitizes(monkeypatch):
    from neo.channels.slack import slack_api
    class _C:
        def users_info(self, user):
            return {"user": {"real_name": "owner@example.com"}}

    monkeypatch.setattr(slack_api, "_client", lambda: _C())
    monkeypatch.setattr(slack_api, "_learn_aliases_from_profile", lambda p: None)
    slack_api._DISPLAY_CACHE.pop("UEVIL", None)
    assert slack_api.resolve_display_author("UEVIL") == "user-UEVIL"
    slack_api._DISPLAY_CACHE.pop("UEVIL", None)
