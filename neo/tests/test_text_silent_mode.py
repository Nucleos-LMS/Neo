"""Reply-or-stay-silent heuristic for multi-user Slack channels (share-5).

Pins the classifier behavior + the on_message gate that decides when
Neo should reply in a shared channel vs stay quiet.

Mirrors neo/channels/voice/tests/test_silent_mode.py with the R-numbering
intentionally kept consistent across layers.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# (ALLOWED_USER_IDS is set per test in the fixture below: an import-time write
# leaked into every later test, because the Slack ACL reads it on each call.)
# Default to NORMAL mode for unit-level R4/R5 tests; conservative mode
# is exercised separately so the test for it is unambiguous.
os.environ["TEXT_SILENT_MODE"] = "normal"

from neo.channels.text_silent_mode import (  # noqa: E402
    Action,
    Mode,
    NEO_SLACK_BOT_USER_ID,
    classify_text,
    mode_from_env,
    record_bot_turn,
    seconds_since_bot_turn,
    _reset_for_tests,
    addressed_by_name,
    is_side_talk,
    mentions_name,
    side_talk_names,
    wake_names,
)


# Org config is pinned per test: the wake names / roster are ORG DATA, so the
# tests say exactly which org they model instead of reading a real state DB.
# Missing keys fall through to the registry default (what a fresh install sees).
_ORG: dict = {}


@pytest.fixture(autouse=True)
def _allow_the_test_user(monkeypatch):
    """neo.channels.slack.bot.ALLOWED_USERS is read once at import. If another test file imported
    bot first (env without ALLOWED_USER_IDS), the set is empty — and an empty
    allow-list now DENIES. Pin the user these events carry."""
    from neo.channels.slack import bot as bot_mod
    monkeypatch.setattr(bot_mod, "ALLOWED_USERS", {"UEXAMPLE01"})
    monkeypatch.setenv("ALLOWED_USER_IDS", "UEXAMPLE01")


@pytest.fixture(autouse=True)
def _pinned_org_config(monkeypatch):
    from neo.core import org_config
    _ORG.clear()

    def _get(key, default=org_config._MISSING, *, db=None):
        if key in _ORG:
            return _ORG[key]
        if default is not org_config._MISSING:
            return default
        return org_config.REGISTRY[key][1]

    monkeypatch.setattr(org_config, "get", _get)
    yield
    _ORG.clear()


def _org(**kv):
    _ORG.update(kv)


# -- classify_text() unit tests ----------------------------------------


def test_dm_always_responds():
    """1:1 DMs (channel_type='im') skip the silent-mode logic entirely."""
    # Even messages that would otherwise be SILENT (side-talk, pure ack)
    # respond when delivered as a DM.
    for txt in ("ok", "thanks", "Jordan, can you grab that?", ""):
        d = classify_text(
            txt, channel_members=2, seconds_since_bot_last=999.0, is_dm=True,
        )
        assert d.action == Action.RESPOND, f"DM with {txt!r} → {d}"
        assert d.reason == "R0_dm_unconditional"


def test_direct_mention_responds():
    """A direct <@bot_uid> mention always wakes the bot."""
    text = f"<@{NEO_SLACK_BOT_USER_ID}> can you draft a follow-up?"
    d = classify_text(
        text, channel_members=5, seconds_since_bot_last=999.0, is_dm=False,
    )
    assert d.action == Action.RESPOND
    assert d.reason == "R1_direct_mention"


def test_direct_mention_responds_in_conservative_mode_too():
    """Direct mention overrides conservative-mode suppression."""
    text = f"hey <@{NEO_SLACK_BOT_USER_ID}>, status?"
    d = classify_text(
        text, channel_members=5, seconds_since_bot_last=999.0, is_dm=False,
        mode=Mode.CONSERVATIVE,
    )
    assert d.action == Action.RESPOND
    assert d.reason == "R1_direct_mention"


def test_side_talk_to_harper_silent():
    """A message addressed to a teammate is side-talk; stay silent."""
    _org(slack_side_talk_names="Jordan, Jim")
    for text in (
        "Jordan, can you grab the prospectus?",
        "Hey Jordan — schedule with Jim?",
        "jordan can you check the calendar",
        "Jordan, what time were you thinking?",
    ):
        d = classify_text(
            text, channel_members=3, seconds_since_bot_last=999.0, is_dm=False,
        )
        assert d.action == Action.SILENT, f"{text!r} → {d}"
        assert d.reason == "R2_side_talk"


def test_pure_ack_silent():
    """One-word acknowledgements are listener back-channel — no reply."""
    for text in ("ok", "okay", "thanks", "Thanks!", "yeah", "got it",
                 "cool", "perfect", "yep", "k", "kk"):
        d = classify_text(
            text, channel_members=3, seconds_since_bot_last=5.0, is_dm=False,
        )
        assert d.action == Action.SILENT, f"{text!r} → {d}"
        assert d.reason == "R3_pure_ack"


def test_question_with_name_mention_responds():
    """A question that NAMES the assistant mid-sentence wakes it in normal
    mode (R4), without a formal <@>; legacy aliases are org config."""
    _org(assistant_name_aliases="echo, helperbot, helper bot, hb")
    for text in (
        "quick q for helperbot: what's on the calendar?",
        "did neo send the email?",
        "can echo pull the Q3 numbers?",
    ):
        d = classify_text(
            text, channel_members=3, seconds_since_bot_last=999.0, is_dm=False,
            mode=Mode.NORMAL,
        )
        assert d.action == Action.RESPOND, f"{text!r} → {d}"
        assert d.reason == "R4_name_mention_question"


def test_attention_window_question_responds():
    """A question within 30s of Neo's last turn is treated as continuation."""
    text = "what about the pricing line?"
    d = classify_text(
        text, channel_members=3, seconds_since_bot_last=12.0, is_dm=False,
        mode=Mode.NORMAL,
    )
    assert d.action == Action.RESPOND
    assert d.reason == "R5_attention_window_question"


def test_default_outside_attention_window_silent():
    """No mention, no recent bot turn, no obvious trigger → silent."""
    text = "I think the demo went well"
    d = classify_text(
        text, channel_members=3, seconds_since_bot_last=500.0, is_dm=False,
        mode=Mode.NORMAL,
    )
    assert d.action == Action.SILENT
    assert d.reason == "R6_default_silent"


def test_conservative_mode_only_direct_mention():
    """Conservative mode (default) suppresses R4 + R5; only R1 fires."""
    cases = [
        # (text, seconds_since_bot_last, expected_reason)
        ("did neo send the email?",         999.0, "R6_default_silent"),
        ("what about the pricing?",          5.0,  "R6_default_silent"),
        ("how should we handle that?",       2.0,  "R6_default_silent"),
    ]
    for text, ssb, expected_reason in cases:
        d = classify_text(
            text, channel_members=3, seconds_since_bot_last=ssb, is_dm=False,
            mode=Mode.CONSERVATIVE,
        )
        assert d.action == Action.SILENT, f"{text!r} should be SILENT in conservative: {d}"
        assert d.reason == expected_reason

    # R1 (direct mention) still wins in conservative mode
    d = classify_text(
        f"<@{NEO_SLACK_BOT_USER_ID}> ping?",
        channel_members=3, seconds_since_bot_last=999.0, is_dm=False,
        mode=Mode.CONSERVATIVE,
    )
    assert d.action == Action.RESPOND
    assert d.reason == "R1_direct_mention"


# -- mode_from_env --------------------------------------------------------


def test_mode_from_env_defaults_to_conservative():
    """Unset / unknown env value → conservative for safety."""
    saved = os.environ.pop("TEXT_SILENT_MODE", None)
    try:
        assert mode_from_env() is Mode.CONSERVATIVE
        os.environ["TEXT_SILENT_MODE"] = "bogus"
        assert mode_from_env() is Mode.CONSERVATIVE
        os.environ["TEXT_SILENT_MODE"] = "normal"
        assert mode_from_env() is Mode.NORMAL
        os.environ["TEXT_SILENT_MODE"] = "permissive"
        assert mode_from_env() is Mode.PERMISSIVE
    finally:
        if saved is not None:
            os.environ["TEXT_SILENT_MODE"] = saved
        else:
            os.environ.pop("TEXT_SILENT_MODE", None)


# -- record_bot_turn / seconds_since_bot_turn -----------------------------


def test_bot_turn_tracker_records_and_reads_back():
    _reset_for_tests()
    now = time.time()
    assert seconds_since_bot_turn("C1", "100.0", now=now) == 999.0
    record_bot_turn("C1", "100.0", now=now - 8.0)
    elapsed = seconds_since_bot_turn("C1", "100.0", now=now)
    assert 7.9 <= elapsed <= 8.1
    # Distinct (channel, thread) keys are independent
    assert seconds_since_bot_turn("C2", "100.0", now=now) == 999.0


# -- on_message gate integration ------------------------------------------


def _make_event(*, text: str, channel_type: str = "mpim", user="UEXAMPLE01",
                channel="G_SHARED", ts="200.0", thread_ts=None):
    e = {
        "text": text,
        "channel": channel,
        "channel_type": channel_type,
        "user": user,
        "ts": ts,
    }
    if thread_ts:
        e["thread_ts"] = thread_ts
    return e


def test_on_message_silent_skip_does_not_spawn_worker():
    """A multi-user channel message without a mention must skip Claude spawn
    and log the reason code."""
    _reset_for_tests()
    from neo.channels.slack import bot as bot_mod
    say = MagicMock()
    client = MagicMock()
    event = _make_event(text="I think the demo went well")

    spawn = MagicMock()
    with patch.object(bot_mod.threading, "Thread", spawn), \
         patch.object(bot_mod.slack_transmit, "post", say), \
         patch.object(bot_mod, "log") as mock_log:
        bot_mod.on_message(event, client, MagicMock())

    spawn.assert_not_called()
    assert say.call_count == 0
    # At least one log call should carry the skip marker. The marker changed
    # from "channel-silent[...]" to "group-channel[...]" in a later change, which
    # replaced the silent_mode confidence classifier with a stricter rule:
    # engage in a group channel ONLY on an explicit @EchoBot mention. The
    # behavior this test guards (no worker spawn, no reply) is unchanged --
    # only the log string moved.
    log_msgs = [c.args[0] for c in mock_log.info.call_args_list if c.args]
    assert any("group-channel" in m and "skipping" in m for m in log_msgs), (
        f"expected group-channel skip log; got {log_msgs}"
    )


def test_on_message_direct_mention_spawns_worker(monkeypatch):
    """A direct @Neo mention in a multi-user channel still spawns Claude."""
    _reset_for_tests()
    # bot.py resolves its own uid from config; pin it to the id the mention uses.
    monkeypatch.setenv("SLACK_BOT_USER_ID", NEO_SLACK_BOT_USER_ID)
    from neo.channels.slack import bot as bot_mod
    say = MagicMock()
    client = MagicMock()
    event = _make_event(text=f"<@{NEO_SLACK_BOT_USER_ID}> can you summarize the thread?")

    spawn = MagicMock()
    with patch.object(bot_mod.threading, "Thread", spawn), \
         patch.object(bot_mod.slack_transmit, "post", say):
        bot_mod.on_message(event, client, MagicMock())

    spawn.assert_called_once()


def test_on_message_dm_bypasses_silent_mode():
    """1:1 DMs (channel_type='im') always spawn — silent_mode never gates them."""
    _reset_for_tests()
    from neo.channels.slack import bot as bot_mod
    say = MagicMock()
    client = MagicMock()
    # Text that WOULD be SILENT in a channel ("ok")
    event = _make_event(text="ok", channel_type="im", channel="D_OWNER")

    spawn = MagicMock()
    with patch.object(bot_mod.threading, "Thread", spawn), \
         patch.object(bot_mod.slack_transmit, "post", say):
        bot_mod.on_message(event, client, MagicMock())

    spawn.assert_called_once()


def test_on_message_silent_skip_makes_zero_outbound_calls():
    """When the classifier says SILENT, nothing must be POSTED to Slack.

    The read-only solo-channel membership probe (conversations_members)
    is allowed — it doesn't write anything and is what decides whether
    the classifier applies at all.
    """
    _reset_for_tests()
    from neo.channels.slack import bot as bot_mod
    bot_mod._SOLO_CHANNEL_CACHE.clear()
    say = MagicMock()
    client = MagicMock()
    # 3 members → genuinely multi-human, classifier applies.
    client.conversations_members.return_value = {
        "members": ["UBOT", "UEXAMPLE01", "UHARPER"],
    }
    event = _make_event(text="Jordan, can you grab the prospectus?")

    spawn = MagicMock()
    with patch.object(bot_mod.threading, "Thread", spawn), \
         patch.object(bot_mod.slack_transmit, "post", say):
        bot_mod.on_message(event, client, MagicMock())

    spawn.assert_not_called()
    assert say.call_count == 0, "a SILENT classification must post nothing"
    posts = [c for c in client.method_calls if c[0] != "conversations_members"]
    assert posts == [], f"unexpected client calls: {posts}"


def test_on_message_solo_channel_bypasses_silent_mode():
    """A private channel with only the bot + one human is functionally a
    DM — messages spawn the worker without an @mention."""
    _reset_for_tests()
    from neo.channels.slack import bot as bot_mod
    bot_mod._SOLO_CHANNEL_CACHE.clear()
    say = MagicMock()
    client = MagicMock()
    client.conversations_members.return_value = {"members": ["UBOT", "UEXAMPLE01"]}
    # Text that WOULD be SILENT under the classifier (pure ack).
    event = _make_event(
        text="ok", channel_type="private_channel", channel="C_SOLO", ts="300.0",
    )

    spawn = MagicMock()
    with patch.object(bot_mod.threading, "Thread", spawn), \
         patch.object(bot_mod.slack_transmit, "post", say):
        bot_mod.on_message(event, client, MagicMock())

    spawn.assert_called_once()


def test_on_message_solo_check_failure_keeps_classifier():
    """If the membership probe errors, fall back to classifier gating —
    never let an API hiccup turn a busy channel into respond-to-everything."""
    _reset_for_tests()
    from neo.channels.slack import bot as bot_mod
    bot_mod._SOLO_CHANNEL_CACHE.clear()
    say = MagicMock()
    client = MagicMock()
    client.conversations_members.side_effect = RuntimeError("slack down")
    event = _make_event(
        text="ok", channel_type="private_channel", channel="C_ERR", ts="301.0",
    )

    spawn = MagicMock()
    with patch.object(bot_mod.threading, "Thread", spawn), \
         patch.object(bot_mod.slack_transmit, "post", say):
        bot_mod.on_message(event, client, MagicMock())

    spawn.assert_not_called()


# -- wake by NAME (lane heyneo) -------------------------------
#
# The product is Neo. "Neo, can you..." / "hey neo" in a shared thread is
# spoken TO the assistant; before this it only woke on fixed legacy aliases and
# the group gate needed a literal <@uid>.

_ADDRESSES = (
    "Neo, can you check the deploy?",
    "hey neo",
    "Hey Neo can you pull the invoice?",
    "@neo draft a reply",
    "neo: what's on my calendar",
    "Neo can you summarize this thread?",
    "Neo?",
    "can you take a look, neo?",
)
_NOT_THE_ASSISTANT = (
    "the neon sign is broken",
    "neoprene sleeves for the laptops",
    "Neo4j query is slow",
    "Neo4j, is it up?",
    "I moved it under neo/core",
    "neo.app is down for everyone",
    "neo-pixel strip",
)


def test_neo_by_name_is_a_direct_address_in_any_mode():
    for mode in (Mode.CONSERVATIVE, Mode.NORMAL):
        for text in _ADDRESSES:
            d = classify_text(text, channel_members=4,
                              seconds_since_bot_last=999.0, is_dm=False, mode=mode)
            assert d.action == Action.RESPOND, f"{mode} {text!r} → {d}"
            assert d.reason == "R1b_name_address"


def test_lookalike_words_never_wake():
    for text in _NOT_THE_ASSISTANT:
        assert not addressed_by_name(text), text
        assert not mentions_name(text), text
        d = classify_text(text + "?", channel_members=4,
                          seconds_since_bot_last=999.0, is_dm=False, mode=Mode.NORMAL)
        assert d.action == Action.SILENT, f"{text!r} → {d}"


def test_passing_mention_is_not_an_address():
    """Naming the assistant mid-sentence is not talking TO it."""
    for text in ("I told Jordan about Neo", "neo handled that yesterday",
                 "echo $PATH", "echo hello world"):
        assert not addressed_by_name(text), text


def test_wake_names_follow_org_config():
    """Default = the product name + legacy aliases; a renamed assistant
    wakes on its own name; aliases are org data."""
    assert wake_names()[:1] == ("neo",)
    assert {"echo", "echobot"} <= set(wake_names())
    assert addressed_by_name("echobot, status?")
    assert addressed_by_name("echo bot, status?")
    assert not addressed_by_name("helperbot, status?")   # not a product default

    _org(assistant_name="Ava", assistant_name_aliases="helperbot, hb")
    assert addressed_by_name("Ava, can you check?")
    assert addressed_by_name("hey neo")                 # the product name stays
    assert addressed_by_name("helperbot, status?")
    assert addressed_by_name("hb, did it go out?")
    assert not addressed_by_name("echo, status?")       # org dropped the alias
    assert not addressed_by_name("Avalanche, status?")


def test_side_talk_roster_is_org_config_and_off_when_unset():
    """No hardcoded roster: with none configured, name-based side-talk
    detection is off; a configured roster drives it."""
    assert side_talk_names() == ()
    for text in ("Jordan, can you grab the prospectus?", "Harper, ping me",
                 "Hey Alex, thoughts?"):
        assert not is_side_talk(text), text
        d = classify_text(text, channel_members=3, seconds_since_bot_last=999.0,
                          is_dm=False, mode=Mode.NORMAL)
        assert d.reason != "R2_side_talk", f"{text!r} → {d}"

    _org(slack_side_talk_names="Riley, Avery Example")
    assert is_side_talk("Riley, can you send it?")
    assert is_side_talk("hey avery example what do you think")
    assert not is_side_talk("Jordan, can you grab the prospectus?")


def test_roster_cannot_shadow_the_assistant():
    """A roster entry equal to a wake name is ignored -- "Neo, ..." stays
    an address, never side-talk."""
    _org(slack_side_talk_names="neo, Jordan")
    assert side_talk_names() == ("jordan",)
    d = classify_text("Neo, can you check?", channel_members=3,
                      seconds_since_bot_last=999.0, is_dm=False)
    assert d.reason == "R1b_name_address"


def test_on_message_name_address_spawns_worker(monkeypatch):
    """The strict group-channel gate accepts "Neo, ..." like an @-mention."""
    _reset_for_tests()
    monkeypatch.setenv("SLACK_BOT_USER_ID", NEO_SLACK_BOT_USER_ID)
    from neo.channels.slack import bot as bot_mod
    client = MagicMock()
    spawn = MagicMock()
    with patch.object(bot_mod.threading, "Thread", spawn), \
         patch.object(bot_mod, "_is_solo_channel", return_value=False), \
         patch.object(bot_mod, "_try_claim_event", return_value=True), \
         patch.object(bot_mod.slack_transmit, "post", MagicMock()):
        bot_mod.on_message(_make_event(text="hey neo, can you summarize this thread?"),
                           client, MagicMock())
    spawn.assert_called_once()


def test_on_message_passing_name_still_skips(monkeypatch):
    _reset_for_tests()
    monkeypatch.setenv("SLACK_BOT_USER_ID", NEO_SLACK_BOT_USER_ID)
    from neo.channels.slack import bot as bot_mod
    spawn = MagicMock()
    with patch.object(bot_mod.threading, "Thread", spawn), \
         patch.object(bot_mod, "_is_solo_channel", return_value=False), \
         patch.object(bot_mod, "_try_claim_event", return_value=True), \
         patch.object(bot_mod.slack_transmit, "post", MagicMock()):
        bot_mod.on_message(_make_event(text="the neon sign in the lobby is out"),
                           MagicMock(), MagicMock())
    spawn.assert_not_called()
