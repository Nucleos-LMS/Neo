"""A press on "may Neo send this?" is passed on with what Slack stamped on it."""
from __future__ import annotations

import importlib

import pytest


@pytest.fixture()
def bot(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-test")
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-test")
    return importlib.import_module("neo.channels.slack.bot")


@pytest.fixture()
def wired(bot, monkeypatch):
    seen = {"calls": [], "replies": [], "answer": {"ok": True, "detail": ""}}
    monkeypatch.setattr(bot, "_post_internal", lambda path, body, **kw: (
        seen["calls"].append((path, body)), seen["answer"])[1])
    monkeypatch.setattr(bot, "_resolve_requester_email", lambda uid: None)
    monkeypatch.setattr(bot.slack_transmit, "post", lambda **kw: (
        seen["replies"].append(kw), {"ok": True, "ts": "2.0"})[1])
    return seen


PRESS = {"user": {"id": "U0PERSON"}, "channel": {"id": "D0MINE"}, "message": {"ts": "1.0"},
         "container": {"channel_id": "D0WRONG", "message_ts": "8.0"},
         "actions": [{"action_id": "neo_send_yes", "value": "the-id"}]}


@pytest.mark.parametrize("approve", [True, False])
def test_who_and_where_come_from_slack(bot, wired, approve):
    bot._answer_send_question(PRESS, approve=approve)
    assert wired["calls"] == [("/internal/slack/send-answer", {
        "question": "the-id", "approve": approve, "slack_user_id": "U0PERSON",
        "channel": "D0MINE", "ts": "1.0", "edited": False})]
    assert wired["replies"] == []


def test_a_changed_message_is_reported_as_changed(bot, wired):
    bot._answer_send_question({**PRESS, "message": {"ts": "1.0", "edited": {"user": "U0NEOBOT"}}},
                              approve=True)
    assert wired["calls"][0][1]["edited"] is True


@pytest.mark.parametrize("answer", [None, {}, {"ok": False, "detail": "Only the person Neo asked."}])
def test_a_press_that_does_not_count_is_said(bot, wired, answer):
    wired["answer"] = answer
    bot._answer_send_question(PRESS, approve=True)
    assert "did not count" in wired["replies"][0]["text"]


def test_both_buttons_are_listened_to(bot, wired, monkeypatch):
    from neo.core.hooks import pretooluse_email_send as email
    monkeypatch.setattr(bot, "_spawn", lambda fn: fn())
    assert (email.YES_ACTION, email.NO_ACTION) == ("neo_send_yes", "neo_send_no")
    bot.on_send_yes(lambda: None, PRESS)
    bot.on_send_no(lambda: None, PRESS)
    assert [c[1]["approve"] for c in wired["calls"]] == [True, False]
