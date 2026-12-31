"""The Slack draft card must name a GROUP DM, and let you retarget to one.

Alex: a card aimed at the Neo+Alex+Blair+Finley
group DM printed the raw ``C0EXAMPLEAB`` and its destination picker had nothing
to offer, so the field read as dead. Two causes, pinned here:

  * ``list_channels`` asked Slack for ``public_channel,private_channel`` only,
    so an MPIM was never in the list to resolve an id against.
  * ``resolve_channel`` tested an id with ``_SLACK_ID_RE`` (a USER id, U/W), so
    a conversation id never short-circuited and came back None.
"""
import sys
import types
from pathlib import Path

import pytest


from neo.channels.slack import slack_api  # noqa: E402


class _FakeClient:
    """Enough of WebClient for list_channels / resolve_channel."""

    def __init__(self, conversations):
        self._conv = conversations
        self.types_asked: list[str] = []

    def auth_test(self):
        return {"user_id": "UBOT"}

    def conversations_list(self, *, types, limit=200, cursor=None,
                           exclude_archived=True):
        self.types_asked.append(types)
        want = set(types.split(","))
        chans = [
            c for c in self._conv
            if ("mpim" in want and c.get("is_mpim"))
            or ("private_channel" in want and c.get("is_private") and not c.get("is_mpim"))
            or ("public_channel" in want and not c.get("is_private"))
        ]
        return {"channels": chans, "response_metadata": {"next_cursor": ""}}

    def conversations_members(self, *, channel, limit=50):
        return {"members": {"C0GROUP": ["UBOT", "UOWNER", "ULES"]}.get(channel, [])}

    def users_info(self, *, user):
        return {"user": {"real_name": {"UOWNER": "Alex Example",
                                       "ULES": "Blair Example"}.get(user, user)}}


CONVERSATIONS = [
    {"id": "C0EXAMPLE1", "name": "general", "is_private": False, "is_member": True},
    {"id": "C0GROUP", "name": "mpdm-echobot--alex--example.blair-1",
     "is_private": True, "is_member": True, "is_mpim": True},
]


@pytest.fixture(autouse=True)
def _fake_slack(monkeypatch):
    client = _FakeClient(CONVERSATIONS)
    monkeypatch.setattr(slack_api, "_client", lambda: client)
    monkeypatch.setattr(slack_api, "_CHANNEL_CACHE", {})
    monkeypatch.setattr(slack_api, "_CONVO_LABEL_CACHE", {})
    monkeypatch.setattr(slack_api, "_DISPLAY_CACHE", {})
    monkeypatch.setattr(slack_api, "_BOT_USER_ID", None)
    return client


def test_list_channels_asks_slack_for_group_dms(_fake_slack):
    slack_api.list_channels()
    assert _fake_slack.types_asked, "conversations_list was never called"
    assert all("mpim" in t for t in _fake_slack.types_asked), (
        "list_channels must request mpim — without it a group DM can never be "
        f"resolved from its id. Asked: {_fake_slack.types_asked}"
    )


def test_group_dm_is_labelled_with_its_people_not_machine_name():
    by_id = {c["id"]: c for c in slack_api.list_channels()}
    gdm = by_id["C0GROUP"]
    assert gdm["kind"] == "group_dm"
    # The people, minus Neo itself — never the raw mpdm- string.
    assert gdm["name"] == "Alex Example, Blair Example"
    assert "mpdm-" not in gdm["name"]
    assert by_id["C0EXAMPLE1"]["kind"] == "channel"


def test_group_dm_sorts_after_channels():
    kinds = [c["kind"] for c in slack_api.list_channels()]
    assert kinds == sorted(kinds, key=lambda k: k != "channel")


def test_resolve_channel_passes_a_conversation_id_through():
    assert slack_api.resolve_channel("C0EXAMPLEAB") == "C0EXAMPLEAB"
    assert slack_api.resolve_channel("#C0EXAMPLEAB") == "C0EXAMPLEAB"


def test_resolve_channel_does_not_mistake_a_name_for_an_id():
    """MUTATION GUARD. The id test must run on the RAW string, not an
    upper-cased one: "general".upper() is "GENERAL", which satisfies the
    [CGD][A-Z0-9]+ class and would send the message to a channel id that does
    not exist. These names must resolve by LOOKUP or not at all."""
    assert slack_api.resolve_channel("general") == "C0EXAMPLE1"
    assert slack_api.resolve_channel("GENERAL") == "C0EXAMPLE1"
    for miss in ("growth1", "develop7", "candidates2"):
        assert slack_api.resolve_channel(miss) is None, miss


def test_group_dm_label_survives_a_slack_error(monkeypatch, _fake_slack):
    """A members lookup that fails must not blank the destination."""
    def boom(**_kw):
        raise RuntimeError("missing_scope")
    monkeypatch.setattr(_fake_slack, "conversations_members", boom)
    monkeypatch.setattr(slack_api, "_CONVO_LABEL_CACHE", {})
    gdm = next(c for c in slack_api.list_channels() if c["kind"] == "group_dm")
    assert gdm["name"] == "mpdm-echobot--alex--example.blair-1"
