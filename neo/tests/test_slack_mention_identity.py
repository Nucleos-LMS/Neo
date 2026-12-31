"""A Slack mention is an IDENTITY.

Before this, ``_strip_mentions`` dropped ANY run of leading mentions, so
``<@U0VICTIM> DM them this: …`` reached the brain as "DM them this: …" and the
recipient was gone. Only the bot's OWN mention may be stripped.

The text submitted to the session daemon was the humanized mirror
("@Vic Victim"), so the brain built Slack cards addressed to a display name.
The brain must receive the uid; the mirror may stay humanized.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[2]
# Reuse the fully stubbed one-inbound-DM fixture from the D2/S3 suite.
from neo.tests.test_slack_unified_submit import bot, turn, _wire_daemon  # noqa: E402,F401

_PURGE = lambda k: k == "neo" or k.startswith("neo.")  # noqa: E731


@pytest.fixture(autouse=True, scope="module")
def _this_tree():
    """Tests import the tree they live in (promotion-gate rule). The venv .pth
    pins the DEPLOYED checkout, so purge ``neo`` (pytest's rootdir puts
    this tree first) -- but only for THIS module: sys.modules and sys.path are
    restored afterwards, because a module-level purge left sibling suites
    holding stale ``neo`` objects (60+ errors in the neo suite)."""
    saved_mods, saved_path = dict(sys.modules), list(sys.path)
    for k in [k for k in sys.modules if _PURGE(k)]:
        del sys.modules[k]
    try:
        yield
    finally:
        for k in [k for k in sys.modules if k not in saved_mods]:
            del sys.modules[k]
        sys.modules.update(saved_mods)
        sys.path[:] = saved_path


BOT = "U0BOTSELF"
SIB = "U0NEOSIB"


# ---------------------------------------------------------------------------
# Strip only our own leading mention
# ---------------------------------------------------------------------------

def test_leading_foreign_mention_survives(bot):
    out = bot._strip_mentions("<@U0VICTIM> DM them this: 'standup moved'",
                              self_ids={BOT})
    assert out == "<@U0VICTIM> DM them this: 'standup moved'"


def test_leading_bot_mention_still_stripped(bot):
    assert bot._strip_mentions("<@U0BOTSELF> hi there", self_ids={BOT}) == "hi there"
    assert bot._strip_mentions("  <@U0BOTSELF>  <@U0BOTSELF> hi", self_ids={BOT}) == "hi"
    # the sibling bot counts as self too
    assert bot._strip_mentions("<@U0NEOSIB> hi", self_ids={BOT, SIB}) == "hi"


def test_bot_then_other_keeps_other(bot):
    assert bot._strip_mentions("<@U0BOTSELF> <@U0OTHER> hi",
                               self_ids={BOT}) == "<@U0OTHER> hi"
    # stripping stops at the first foreign mention, even if self follows
    assert bot._strip_mentions("<@U0BOTSELF> <@U0OTHER> <@U0BOTSELF> hi",
                               self_ids={BOT}) == "<@U0OTHER> <@U0BOTSELF> hi"


def test_labelled_bot_mention_stripped(bot):
    assert bot._strip_mentions("<@U0BOTSELF|echobot> hi", self_ids={BOT}) == "hi"


def test_unknown_self_strips_nothing(bot):
    # Can't tell who we are ⇒ never drop a mention (a lost recipient is worse
    # than a stray bot tag).
    assert bot._strip_mentions("<@U0VICTIM> hi", self_ids=set()) == "<@U0VICTIM> hi"


def test_default_resolves_self_ids(bot, monkeypatch):
    monkeypatch.setattr(bot, "_bot_user_id", lambda: BOT)
    monkeypatch.setattr(bot.slack_apps, "self_user_ids", lambda: {BOT, SIB})
    assert bot._strip_mentions("<@U0BOTSELF> <@U0VICTIM> DM them") == "<@U0VICTIM> DM them"


def test_mid_text_and_plain_unchanged(bot):
    assert bot._strip_mentions("  hello <@U0BOTSELF>  ", self_ids={BOT}) == "hello <@U0BOTSELF>"
    assert bot._strip_mentions("", self_ids={BOT}) == ""
    assert bot._strip_mentions(None, self_ids={BOT}) == ""


# ---------------------------------------------------------------------------
# The brain gets the uid; the mirror stays humanized
# ---------------------------------------------------------------------------

class _FakeSlack:
    NAMES = {"U0VICTIM": "Vic Victim", "U0SECOND": "Sam Second"}

    def users_info(self, user):
        if user not in self.NAMES:
            raise RuntimeError("user_not_found")
        return {"user": {"real_name": self.NAMES[user], "profile": {}}}


@pytest.fixture()
def names(monkeypatch):
    from neo.channels.slack import slack_api
    monkeypatch.setattr(slack_api, "_client", lambda: _FakeSlack())
    monkeypatch.setattr(slack_api, "_MENTION_NAME_CACHE", {})
    return slack_api


def test_identify_mentions_shape(names):
    out = names.identify_mentions("Message <@U0VICTIM>, <@U0SECOND|sam> and <@U0GONE>")
    assert out == "Message @Vic Victim (U0VICTIM), @Sam Second (U0SECOND) and <@U0GONE>"


def test_humanize_mentions_unchanged(names):
    # The human-facing mirror is byte-identical to before.
    assert names.humanize_mentions("Hi <@U0VICTIM> and <@U0GONE>") == \
        "Hi @Vic Victim and <@U0GONE>"


def test_slack_dm_submits_uid_to_brain(turn, names, monkeypatch):
    monkeypatch.setenv(turn.bot.SLACK_UNIFIED_ENV, "1")
    _wire_daemon(turn, monkeypatch)
    turn.event["text"] = "Send a Slack DM to <@U0VICTIM> saying the build is green."
    turn.bot._process(turn.event, turn.client)
    assert len(turn.submits) == 1
    _tn, body = turn.submits[0]
    assert "U0VICTIM" in body
    assert "@Vic Victim (U0VICTIM)" in body
    # ...while the web mirror stays readable for humans.
    bodies = [r["body"] for r in turn.store.list_vulcan_messages(_tn)]
    assert any("@Vic Victim" in b and "U0VICTIM" not in b for b in bodies), bodies


def test_module_under_test_is_this_tree(bot):
    assert Path(bot.__file__).resolve().is_relative_to(_REPO)
