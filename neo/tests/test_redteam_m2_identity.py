"""An empty identity is never a super admin, Slack
drops bot / subtype / userless mentions, and an empty allow-list denies.

The exploit chain these pin shut: a Slack workflow or webhook post that
@mentions Neo carries no ``user`` field; ``on_mention`` passed it through
(the allow-list was empty, i.e. open), the mirror stored it as the owner
the legacy author literal, ``turn_requester`` read that as "primary user" (None), and
``requester_role(None)`` answered "super_admin" — a fully unrestricted turn.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import sys
from pathlib import Path

import pytest


from neo.channels.slack import bot  # noqa: E402
from neo.channels.slack import slack_api  # noqa: E402
from neo.core import engine, org_config  # noqa: E402
from neo.core import workspace_guard as wg  # noqa: E402


class FakeStore:
    def __init__(self, msgs=()):
        self._msgs = list(msgs)

    def get_user(self, email):
        return {"boss@example.com": {"role": "super_admin"},
                "mem@example.com": {"role": "member"}}.get(email)

    def list_vulcan_messages(self, task_number, since_id=0):
        return list(self._msgs)

    def resolve_alias(self, email):
        return email


# ----- empty identity ---------------------------------------------------------

@pytest.mark.parametrize("who", [None, "", "  "])
def test_empty_requester_has_no_role_and_is_not_super_admin(who):
    assert wg.requester_role(who, FakeStore()) is None
    assert wg.requester_is_super_admin(who, FakeStore()) is False


def test_empty_requester_gets_the_workspace_guard(tmp_path):
    active = wg.ensure_workspace_guard(tmp_path, owner_email=None,
                                       store=FakeStore(), requester_email="")
    assert active is True
    assert (tmp_path / ".claude" / "settings.json").exists()


def test_engine_scrubs_env_for_no_identity():
    assert engine._is_super_admin(None, None) is False
    assert engine._is_super_admin("", None) is False
    assert engine._is_super_admin("", FakeStore()) is False
    assert engine._is_super_admin("boss@example.com", FakeStore()) is True


def test_only_a_named_system_job_with_no_requester_is_the_sentinel():
    # The internal sentinel: no person AND a job named in SYSTEM_JOBS.
    assert engine._is_system_job(None, "triage") is True
    assert engine._is_system_job("", "promote_gate") is True
    # A person's turn is judged as that person, job or not.
    assert engine._is_system_job("someone@example.com", "triage") is False
    # No job, or a name outside the table, is just "no identity".
    assert engine._is_system_job(None, None) is False
    assert engine._is_system_job("", "") is False
    assert engine._is_system_job(None, "not_a_real_job") is False
    assert engine._unrestricted(None, None, None) is False
    assert engine._unrestricted(None, None, "triage") is True


def test_legacy_owner_author_resolves_to_the_primary_email(monkeypatch):
    monkeypatch.setattr(org_config, "primary_user_email",
                        lambda **kw: "boss@example.com")
    st = FakeStore([{"author": LEGACY_PRIMARY_AUTHOR, "source": "slack", "kind": "message"}])
    who = wg.turn_requester(st, {"task_number": 1, "owner_email": None})
    assert who == "boss@example.com"
    assert wg.requester_is_super_admin(who, st) is True


def test_legacy_owner_author_with_no_primary_and_no_owner_fails_closed(monkeypatch):
    monkeypatch.setattr(org_config, "primary_user_email", lambda **kw: "")
    st = FakeStore([{"author": LEGACY_PRIMARY_AUTHOR, "source": "slack", "kind": "message"}])
    who = wg.turn_requester(st, {"task_number": 1, "owner_email": None})
    assert who is None
    assert wg.requester_is_super_admin(who, st) is False


def test_userless_slack_author_is_never_the_owner_literal():
    assert slack_api.resolve_display_author("") != LEGACY_PRIMARY_AUTHOR
    assert slack_api.resolve_display_author(None) != LEGACY_PRIMARY_AUTHOR


# ----- on_mention filtering ---------------------------------------------------

def _drive_on_mention(monkeypatch, event):
    dispatched = []
    monkeypatch.setattr(bot, "ALLOWED_USERS", set())
    monkeypatch.setattr(bot, "SLACK_ALLOW_ALL", True)   # ACL wide open on purpose
    monkeypatch.setattr(bot._access, "allow_all", lambda: True)  # the ACL reads the setting, not the module flag
    monkeypatch.setattr(bot, "_self_user_ids", lambda: {"UEXAMPLEBOT"})
    monkeypatch.setattr(bot, "_try_claim_event", lambda ev, **kw: True)

    class _T:
        def __init__(self, target=None, args=(), **kw):
            self.args = args

        def start(self):
            dispatched.append(self.args)
    monkeypatch.setattr(bot.threading, "Thread", _T)
    bot.on_mention(event=event, client=object())
    return dispatched


BASE = {"type": "app_mention", "channel": "C1", "ts": "7.7",
        "text": "<@UEXAMPLEBOT> do the thing"}


@pytest.mark.parametrize("extra", [
    {"user": "UHUMAN1", "bot_id": "B123"},
    {"user": "UHUMAN1", "subtype": "bot_message"},
    {"user": "UHUMAN1", "subtype": "message_changed"},
    {},                      # workflow / webhook post: no user at all
    {"user": ""},
    {"user": "UEXAMPLEBOT"},  # our own bot user
])
def test_untrusted_mentions_are_dropped_before_processing(monkeypatch, extra):
    assert _drive_on_mention(monkeypatch, dict(BASE, **extra)) == []


def test_a_human_mention_still_dispatches(monkeypatch):
    assert len(_drive_on_mention(monkeypatch, dict(BASE, user="UHUMAN1"))) == 1


# ----- allow-list default -----------------------------------------------------

def test_empty_allow_list_denies_by_default(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USERS", set())
    monkeypatch.setattr(bot, "SLACK_ALLOW_ALL", False)
    assert bot._is_allowed("UHUMAN1") is False


def test_explicit_allow_all_flag_opens_it(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USERS", set())
    monkeypatch.setattr(bot, "SLACK_ALLOW_ALL", True)
    monkeypatch.setattr(bot._access, "allow_all", lambda: True)
    assert bot._is_allowed("UHUMAN1") is True
    assert bot._is_allowed("") is False   # no id is never allowed


def test_listed_users_only(monkeypatch):
    monkeypatch.setattr(bot, "ALLOWED_USERS", {"UHUMAN1"})
    monkeypatch.setattr(bot, "SLACK_ALLOW_ALL", True)
    assert bot._is_allowed("UHUMAN1") is True
    assert bot._is_allowed("UOTHER") is False
