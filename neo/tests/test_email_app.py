"""Tests for the app-only Graph client (neo/domain/email_app.py).

All HTTP is mocked via the _http_request seam — no network, no real creds.
Covers: client-credentials token fetch + caching, 401 re-acquire+retry,
mailbox-scoped paths, the 403-before-consent failure mode, and the reply/send
payload shapes.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest


from neo.domain.email_app import (  # noqa: E402
    AppOnlyGraphClient,
    GraphAppCredentialError,
    GraphAppError,
    addr_of,
    addrs_of,
)


def _client(**kw):
    return AppOnlyGraphClient(
        tenant_id="tid", client_id="cid", client_secret="secret",
        mailbox="echo@example.com", **kw,
    )


def test_missing_creds_raises():
    c = AppOnlyGraphClient(tenant_id="", client_id="", client_secret="",
                           mailbox="echo@example.com")
    with pytest.raises(GraphAppCredentialError):
        c._access_token()


def test_token_fetch_and_cache(monkeypatch):
    c = _client(now_fn=lambda: 1000.0)
    calls = []

    def fake_http(method, url, *, data=None, json_body=None, headers=None):
        calls.append((method, url))
        if "oauth2/v2.0/token" in url:
            return 200, json.dumps({"access_token": "AT1", "expires_in": 3600}), b""
        raise AssertionError("unexpected")

    monkeypatch.setattr(c, "_http_request", fake_http)
    assert c._access_token() == "AT1"
    # Cached: second call doesn't re-hit the token endpoint.
    assert c._access_token() == "AT1"
    assert sum(1 for m, u in calls if "token" in u) == 1


def test_401_reacquires_and_retries(monkeypatch):
    c = _client(now_fn=lambda: 1000.0)
    token_hits = {"n": 0}
    graph_hits = {"n": 0}

    def fake_http(method, url, *, data=None, json_body=None, headers=None):
        if "oauth2/v2.0/token" in url:
            token_hits["n"] += 1
            return 200, json.dumps(
                {"access_token": f"AT{token_hits['n']}", "expires_in": 3600}), b""
        graph_hits["n"] += 1
        if graph_hits["n"] == 1:
            return 401, json.dumps({"error": "expired"}), b""
        return 200, json.dumps({"value": [{"id": "m1"}]}), b""

    monkeypatch.setattr(c, "_http_request", fake_http)
    msgs = c.list_inbox()
    assert msgs == [{"id": "m1"}]
    assert token_hits["n"] == 2        # initial + re-acquire after 401
    assert graph_hits["n"] == 2


def test_403_before_consent_raises_graphapperror(monkeypatch):
    c = _client(now_fn=lambda: 1000.0)

    def fake_http(method, url, *, data=None, json_body=None, headers=None):
        if "oauth2/v2.0/token" in url:
            return 200, json.dumps({"access_token": "AT", "expires_in": 3600}), b""
        return 403, json.dumps({"error": {"code": "Authorization_RequestDenied"}}), b""

    monkeypatch.setattr(c, "_http_request", fake_http)
    with pytest.raises(GraphAppError) as ei:
        c.list_inbox()
    assert ei.value.status == 403


def test_mailbox_scoped_path(monkeypatch):
    c = _client(now_fn=lambda: 1000.0)
    seen = {}

    def fake_http(method, url, *, data=None, json_body=None, headers=None):
        if "oauth2/v2.0/token" in url:
            return 200, json.dumps({"access_token": "AT", "expires_in": 3600}), b""
        seen["url"] = url
        seen["json"] = json_body
        return 202, "", b""

    monkeypatch.setattr(c, "_http_request", fake_http)
    c.reply_to_message("MID", body_html="<b>hi</b>")
    assert "/users/echo%40example.com/messages/MID/reply" in seen["url"]
    assert seen["json"] == {"comment": "<b>hi</b>"}


@pytest.mark.allow_send
def test_send_mail_payload(monkeypatch):
    c = _client(now_fn=lambda: 1000.0)
    seen = {}

    def fake_http(method, url, *, data=None, json_body=None, headers=None):
        if "oauth2/v2.0/token" in url:
            return 200, json.dumps({"access_token": "AT", "expires_in": 3600}), b""
        seen["url"] = url
        seen["json"] = json_body
        return 202, "", b""

    monkeypatch.setattr(c, "_http_request", fake_http)
    c.send_mail(to=["a@x.com"], subject="Hi", body_html="<p>x</p>", cc=["b@x.com"])
    assert "/users/echo%40example.com/sendMail" in seen["url"]
    msg = seen["json"]["message"]
    assert msg["toRecipients"][0]["emailAddress"]["address"] == "a@x.com"
    assert msg["ccRecipients"][0]["emailAddress"]["address"] == "b@x.com"


@pytest.mark.allow_send
def test_mutating_call_blocked_under_pytest_with_real_transport():
    """The send-isolation guard must still fire.

    TWO guards now stand here and either one satisfies this test: the
    module's own transport check (non-GET under pytest with the real
    `_http_request`), and `env_guard.assert_can_send`, which
    refuses any send while pytest runs. `send_mail` trips the latter first, so
    the assertion matches the substring both messages share.
    """
    c = _client(now_fn=lambda: 1000.0)
    assert "_http_request" not in c.__dict__  # real, class-level transport
    with pytest.raises(RuntimeError, match="under pytest"):
        c.send_mail(to=["a@x.com"], subject="Hi", body_html="<p>x</p>")
    with pytest.raises(RuntimeError, match="under pytest"):
        c.reply_to_message("MID", body_html="<b>hi</b>")


def test_addr_helpers():
    assert addr_of({"emailAddress": {"address": "A@B.com"}}) == "a@b.com"
    assert addr_of(None) == ""
    assert addrs_of([
        {"emailAddress": {"address": "x@y.com"}},
        {"emailAddress": {"address": ""}},
    ]) == ["x@y.com"]
