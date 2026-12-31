"""The backup pollers share ONE Slack read budget.

Real failure: dm-poll + app-mention-poll + reaction-poll each read every
conversation once a minute (~112+ conversations.history calls/min against
Slack's ~50/min limit) and never backed off. The bot was rate-limited all day
(~54k ``ratelimited`` a day), so a turn's channel scan in an earlier task got
history from 5 of 114 channels and missed the post it was looking for.
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock
class _Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept: list[float] = []

    def __call__(self):
        return self.t

    def sleep(self, secs):
        self.slept.append(secs)
        self.t += secs


def test_budget_paces_reads_to_the_per_minute_cap():
    from neo.channels.slack import bot as bot_mod
    clk = _Clock()
    b = bot_mod._ReadBudget(30, clock=clk, sleep=clk.sleep)
    for _ in range(31):
        b.acquire()
    # 31 reads at 30/min take a full minute: never a burst over the cap.
    assert clk.t - 1000.0 == 60.0
    assert all(abs(s - 2.0) < 1e-9 for s in clk.slept)


def test_ratelimited_pushes_the_budget_back_by_retry_after():
    from neo.channels.slack import bot as bot_mod
    from slack_sdk.errors import SlackApiError
    from slack_sdk.web import SlackResponse

    clk = _Clock()
    b = bot_mod._ReadBudget(60, clock=clk, sleep=clk.sleep)
    resp = SlackResponse(client=None, http_verb="POST", api_url="x", req_args={},
                         data={"ok": False, "error": "ratelimited"},
                         headers={"Retry-After": "10"}, status_code=429)
    client = bot_mod._poller_client("xoxb-test", budget=b)
    calls = []

    def _boom(**kw):
        calls.append(kw)
        raise SlackApiError("ratelimited", resp)

    # Patch the underlying SDK method the subclass delegates to.
    import slack_sdk
    orig = slack_sdk.WebClient.conversations_history
    slack_sdk.WebClient.conversations_history = lambda self, **kw: _boom(**kw)
    try:
        try:
            client.conversations_history(channel="C1", limit=1)
        except SlackApiError:
            pass
        else:  # pragma: no cover
            raise AssertionError("error must still reach the poller's handler")
        b.acquire()
    finally:
        slack_sdk.WebClient.conversations_history = orig
    assert calls == [{"channel": "C1", "limit": 1}]
    # Next read waited out Retry-After instead of hammering Slack again.
    assert clk.slept and abs(clk.slept[-1] - 10.0) < 1e-9


def test_replies_go_through_the_same_budget():
    from neo.channels.slack import bot as bot_mod
    b = MagicMock()
    client = bot_mod._poller_client("xoxb-test", budget=b)
    import slack_sdk
    orig = slack_sdk.WebClient.conversations_replies
    slack_sdk.WebClient.conversations_replies = lambda self, **kw: {"ok": True}
    try:
        client.conversations_replies(channel="C1", ts="1.0")
    finally:
        slack_sdk.WebClient.conversations_replies = orig
    b.acquire.assert_called_once()


def test_every_poller_uses_the_budgeted_client():
    src = (Path(__file__).resolve().parents[2] / "neo/channels/slack/bot.py").read_text()
    assert src.count("client = _poller_client(bot_token)") == 3
    assert "client = _WC(token=bot_token)" not in src


def test_turn_reads_wait_out_one_429():
    from neo.channels.slack import slack_api
    from slack_sdk.http_retry.builtin_handlers import RateLimitErrorRetryHandler
    c = slack_api._wc("xoxb-test")
    assert any(isinstance(h, RateLimitErrorRetryHandler) for h in c.retry_handlers)
