"""Code outside the Slack runtime posts through the org's ONE Slack app.

EchoBot's token is REVOKED here (Slack answers invalid_auth); only the Neo
app works. Every direct reader of the old SLACK_BOT_TOKEN must then post with
the Neo token, and with NO working app must log and do nothing (no crash).
A fake ``slack_sdk.WebClient`` stands in for Slack: nothing leaves the box.
"""
from __future__ import annotations

import logging

import pytest
import slack_sdk
from slack_sdk.errors import SlackApiError

from neo.channels.slack import apps as slack_apps

ECHO_TOK = "xoxb-echo-REVOKED"
NEO_TOK = "xoxb-neo-works"
NEO_APP = "xapp-neo-works"
REVOKED = {ECHO_TOK}


class FakeWebClient:
    made: list[str] = []

    def __init__(self, token=None, **kw):
        self.token = token
        FakeWebClient.made.append(token)

    def auth_test(self):
        if self.token in REVOKED:
            raise SlackApiError("revoked", {"ok": False, "error": "invalid_auth"})
        return {"ok": True, "user_id": "UX"}

    def chat_postMessage(self, **kw):  # never reached by these tests
        return {"ok": True}


@pytest.fixture(autouse=True)
def _world(monkeypatch):
    from neo.core import app_secrets
    monkeypatch.setattr(app_secrets, "get", lambda name: "")
    monkeypatch.setattr(slack_sdk, "WebClient", FakeWebClient)
    monkeypatch.setenv("SLACK_BOT_TOKEN", ECHO_TOK)
    monkeypatch.setenv("SLACK_APP_TOKEN", "xapp-echo-REVOKED")
    monkeypatch.setenv("SLACK_NEO_BOT_TOKEN", NEO_TOK)
    monkeypatch.setenv("SLACK_NEO_APP_TOKEN", NEO_APP)
    monkeypatch.setenv("NEO_DM_CHANNEL", "D0TEST")
    slack_apps._warned.clear()
    getattr(slack_apps, "_verdicts", {}).clear()
    slack_apps._unusable.clear()
    REVOKED.clear(); REVOKED.add(ECHO_TOK)
    FakeWebClient.made.clear()
    yield
    getattr(slack_apps, "_verdicts", {}).clear()
    slack_apps._unusable.clear()


def _no_neo(monkeypatch):
    monkeypatch.delenv("SLACK_NEO_BOT_TOKEN")
    monkeypatch.delenv("SLACK_NEO_APP_TOKEN")


def test_email_channel_posts_with_neo_token():
    from neo.channels import email_channel
    assert email_channel._slack_client().token == NEO_TOK


def test_email_send_poll_posts_with_neo_token():
    from neo.channels.email import send_poll
    assert send_poll._slack_client().token == NEO_TOK


def test_email_watchdog_alerts_with_neo_token():
    from neo.channels.email import watchdog
    assert watchdog._slack().token == NEO_TOK


def test_triage_uses_neo_token():
    from neo.domain import triage
    assert triage._bot_token() == NEO_TOK


@pytest.mark.allow_send
def test_slack_api_send_retries_on_neo_when_echo_token_revoked(monkeypatch):
    """The owned wrapper's send: Slack says token_revoked for EchoBot's token,
    the post is redone once with the Neo token and EchoBot is retired."""
    from neo.channels.slack import slack_api
    sent = []

    class Web(FakeWebClient):
        def chat_postMessage(self, **kw):
            sent.append(self.token)
            if self.token in REVOKED:
                raise SlackApiError("revoked", {"ok": False, "error": "token_revoked"})
            return {"ok": True, "ts": "1.1"}

    monkeypatch.setattr(slack_api, "WebClient", Web)
    slack_api.post_message("C0TEST", "hello")
    assert sent == [ECHO_TOK, NEO_TOK]
    sent.clear()
    slack_api.post_message("C0TEST", "again")      # echo stays retired
    assert sent == [NEO_TOK]


@pytest.mark.allow_send
def test_slack_api_with_every_token_dead_raises_not_loops(monkeypatch):
    from neo.channels.slack import slack_api
    REVOKED.add(NEO_TOK)
    sent = []

    class Web(FakeWebClient):
        def chat_postMessage(self, **kw):
            sent.append(self.token)
            raise SlackApiError("revoked", {"ok": False, "error": "token_revoked"})

    monkeypatch.setattr(slack_api, "WebClient", Web)
    with pytest.raises(Exception):
        slack_api.post_message("C0TEST", "hello")
    assert len(sent) <= 2


def test_approval_hooks_use_neo_token():
    from neo.core.hooks import pretooluse_email_send as h
    assert h._hook_bot_token({"SLACK_BOT_TOKEN": ECHO_TOK}) == NEO_TOK


def test_release_qa_and_swarm_review_use_neo_token():
    from tools import release_qa, swarm_review
    assert release_qa._slack_token() == NEO_TOK
    assert swarm_review._slack_token() == NEO_TOK


def test_slack_host_starts_on_the_neo_app_alone(monkeypatch):
    from neo.channels import slack_host
    monkeypatch.delenv("SLACK_BOT_TOKEN"); monkeypatch.delenv("SLACK_APP_TOKEN")
    assert slack_host._tokens_ok() is True


def test_org_seed_does_not_vault_the_revoked_token():
    from tools import org_seed
    steps = org_seed.provider_plan()
    assert not [s for s in steps if s["kind"] == "secret" and "slack" in s["name"]
                and s["value"] == ECHO_TOK]


def test_no_working_app_is_quiet_and_visible(monkeypatch, caplog):
    """Both tokens dead: nothing posts, nothing raises, one warning says why."""
    REVOKED.add(NEO_TOK)
    from neo.channels import email_channel
    from neo.channels.email import send_poll, watchdog
    from neo.domain import triage
    from neo.core.hooks import pretooluse_email_send as h
    from tools import release_qa
    with caplog.at_level(logging.WARNING):
        assert email_channel._slack_client() is None
        assert send_poll._slack_client() is None
        assert watchdog._slack() is None
        assert triage._bot_token() == ""
        assert h._hook_bot_token({"SLACK_BOT_TOKEN": ECHO_TOK}) == ""
        assert release_qa._slack_token() == ""
    assert any("no working Slack" in r.getMessage() for r in caplog.records)
    assert ECHO_TOK not in caplog.text and NEO_TOK not in caplog.text


def test_nothing_configured_is_quiet(monkeypatch, caplog):
    for k in ("SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_NEO_BOT_TOKEN", "SLACK_NEO_APP_TOKEN"):
        monkeypatch.delenv(k)
    from neo.channels import slack_host
    from neo.channels.email import watchdog
    with caplog.at_level(logging.WARNING):
        assert watchdog._slack() is None
        assert slack_host._tokens_ok() is False
    assert any("not starting" in r.getMessage() for r in caplog.records)


def test_network_failure_is_not_a_revocation(monkeypatch):
    """auth.test unreachable says nothing about the token: still used."""
    class Down(FakeWebClient):
        def auth_test(self):
            raise OSError("network down")
    monkeypatch.setattr(slack_sdk, "WebClient", Down)
    assert slack_apps.working_bot_token() == ECHO_TOK


def test_echo_still_preferred_when_it_works():
    REVOKED.clear()
    assert slack_apps.working_bot_token() == ECHO_TOK
