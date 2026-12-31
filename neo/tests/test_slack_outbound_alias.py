"""Outbound Slack resolution via the identity alias map.

Regression: a Slack draft to a member's full name failed with
  Could not resolve '<Full Name>' to a Slack user (tried email lookup +
  real_name/display_name/name scan).
because their Slack profile name was only the first name. Reproduced here with
an example member, "Taylor Example". These tests reproduce that exact failure with a
fake Slack client, then prove the alias step fixes it, and cover the
auto-learn cache-write (users_info → name→email aliases).
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def _prod_env(monkeypatch):
    # env_guard: these tests exercise the (mocked) transmit path.
    monkeypatch.setenv("VULCAN_ENV", "prod")


from neo.core.storage import Store  # noqa: E402

MEMBER_UID = "UEXAMPLE03"
MEMBER_EMAIL = "taylor@example.com"


class FakeSlackClient:
    """Just enough of WebClient for resolve_user/send_dm: a workspace where
    the member's profile is only 'Taylor' — the shape that failed."""

    def __init__(self):
        self.lookups: list[str] = []
        self.members = [
            {
                "id": MEMBER_UID, "deleted": False, "is_bot": False,
                "real_name": "Taylor", "name": "taylor",
                "profile": {
                    "real_name": "Taylor", "real_name_normalized": "Taylor",
                    "display_name": "Taylor", "display_name_normalized": "Taylor",
                    "email": MEMBER_EMAIL,
                },
            },
            {
                "id": "UEXAMPLE01", "deleted": False, "is_bot": False,
                "real_name": "Alex Example", "name": "alex",
                "profile": {"real_name": "Alex Example",
                            "display_name": "Alex",
                            "email": "alex@example.com"},
            },
        ]

    def users_lookupByEmail(self, email):
        self.lookups.append(email)
        for m in self.members:
            if m["profile"].get("email") == (email or "").lower():
                return {"user": {"id": m["id"]}}
        raise RuntimeError("users_not_found")

    def users_list(self, limit=200, cursor=None):
        return {"members": list(self.members),
                "response_metadata": {"next_cursor": ""}}

    def users_info(self, user):
        for m in self.members:
            if m["id"] == user:
                return {"user": m}
        raise RuntimeError("user_not_found")

    def conversations_open(self, users):
        return {"channel": {"id": f"D-{users[0]}"}}

    def chat_postMessage(self, **kwargs):
        return {"ok": True, "ts": "123.456", **kwargs}


@pytest.fixture
def slack(monkeypatch):
    from neo.channels.slack import slack_api
    fake = FakeSlackClient()
    monkeypatch.setattr(slack_api, "_client", lambda: fake)
    slack_api._EMAIL_CACHE.clear()
    slack_api._DISPLAY_CACHE.clear()
    return slack_api, fake


@pytest.mark.allow_send
def test_2471_exact_failure_without_alias_map(slack, monkeypatch, tmp_path):
    """No alias map available → the original error, byte-for-byte."""
    slack_api, _fake = slack
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "missing.db"))
    with pytest.raises(ValueError) as ei:
        slack_api.send_dm("Taylor Example", "hello")
    assert str(ei.value) == (
        "Could not resolve 'Taylor Example' to a Slack user "
        "(tried email lookup + real_name/display_name/name scan)."
    )


@pytest.mark.allow_send
def test_2471_resolves_via_seeded_name_alias(slack, monkeypatch, tmp_path):
    """With the seeded alias map: name → canonical email → uid → DM sends."""
    slack_api, fake = slack
    store = Store(tmp_path / "state.db")
    # The deployment's alias rows (seeded per org, never in code).
    store.add_alias("taylor example", MEMBER_EMAIL, source="test-profile")
    monkeypatch.setenv("NEO_STATE_DB", str(store.db_path))

    assert slack_api.resolve_user("Taylor Example") == MEMBER_UID
    assert MEMBER_EMAIL in fake.lookups  # went through the email step

    # messy spacing/casing normalizes to the same alias key
    assert slack_api.resolve_user("  taylor   EXAMPLE ") == MEMBER_UID

    resp = slack_api.send_dm("Taylor Example", "hello")
    assert resp["ok"] is True
    assert resp["channel"] == f"D-{MEMBER_UID}"


def test_email_alias_input_also_resolves(slack, monkeypatch, tmp_path):
    """An OLD-address input whose Slack-registered email is the org login
    resolves through the same alias step (old address → current login)."""
    slack_api, fake = slack
    store = Store(tmp_path / "state.db")
    store.add_alias("casey@legacy.example.org", "casey@example.com", source="test-audit")
    monkeypatch.setenv("NEO_STATE_DB", str(store.db_path))
    fake.members.append({
        "id": "UCASEY", "deleted": False, "is_bot": False,
        "real_name": "Casey Example", "name": "casey",
        "profile": {"real_name": "Casey Example", "display_name": "Casey",
                    "email": "casey@example.com"},
    })
    assert slack_api.resolve_user("casey@legacy.example.org") == "UCASEY"


def test_auto_learn_records_name_aliases(slack, monkeypatch, tmp_path):
    """users_info success → real_name/display_name recorded as aliases of the
    profile email (idempotent cache-write), so the NEXT outbound resolution
    of that written name works with no Slack round-trip dependency."""
    slack_api, fake = slack
    store = Store(tmp_path / "state.db")
    monkeypatch.setenv("NEO_STATE_DB", str(store.db_path))
    fake.members.append({
        "id": "UMORGAN", "deleted": False, "is_bot": False,
        "real_name": "Morgan Example", "name": "morgan",
        "profile": {"real_name": "Morgan Example", "display_name": "morgan",
                    "email": "morgan.personal@example.net"},
    })
    assert store.resolve_alias("morgan example") is None
    assert slack_api.user_email("UMORGAN") == "morgan.personal@example.net"
    assert store.resolve_alias("Morgan Example") == "morgan.personal@example.net"
    # idempotent: second lookup rewrites nothing (INSERT OR IGNORE)
    slack_api._EMAIL_CACHE.clear()
    assert slack_api.user_email("UMORGAN") == "morgan.personal@example.net"
    rows = [r for r in store.list_aliases("morgan.personal@example.net")]
    assert {r["alias"] for r in rows} == {"morgan example", "morgan"}
    # a bot profile never learns aliases
    fake.members.append({
        "id": "UBOT1", "deleted": False, "is_bot": True,
        "real_name": "Robo Bot",
        "profile": {"real_name": "Robo Bot", "email": "bot@example.com"},
    })
    assert slack_api.user_email("UBOT1") is None
    assert store.resolve_alias("robo bot") is None
