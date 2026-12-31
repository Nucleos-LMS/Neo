"""Browser notifications with the real pywebpush: what leaves is readable by
the subscribed browser and by nobody else, and the instance says so in the log
when keys are set but the package is missing."""
from __future__ import annotations

import base64
import json
import logging
import os
import types

import pytest

pytest.importorskip("fastapi")

from neo.web.routes import push  # noqa: E402


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


@pytest.fixture
def keys(monkeypatch):
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    pub = k.public_key().public_bytes(s.Encoding.X962, s.PublicFormat.UncompressedPoint)
    monkeypatch.setenv("VAPID_PUBLIC_KEY", _b64(pub))
    monkeypatch.setenv("VAPID_PRIVATE_KEY",
                       _b64(k.private_numbers().private_value.to_bytes(32, "big")))
    monkeypatch.setenv("VAPID_SUBJECT", "mailto:alex@example.com")


class _Store:
    def __init__(self, sub):
        self.subs = [sub]

    def list_push_subscriptions_for_user(self, email):
        return list(self.subs)

    def delete_push_subscription(self, endpoint):
        self.subs = [s for s in self.subs if s["endpoint"] != endpoint]


@pytest.fixture
def browser():
    from cryptography.hazmat.primitives import serialization as s
    from cryptography.hazmat.primitives.asymmetric import ec
    k = ec.generate_private_key(ec.SECP256R1())
    secret = os.urandom(16)
    pub = k.public_key().public_bytes(s.Encoding.X962, s.PublicFormat.UncompressedPoint)
    return types.SimpleNamespace(key=k, secret=secret, sub={
        "endpoint": "https://push.example/abc", "p256dh": _b64(pub), "auth": _b64(secret)})


@pytest.fixture
def wire(monkeypatch):
    """Catch the HTTP request pywebpush makes; nothing leaves the machine."""
    import requests
    seen = types.SimpleNamespace(calls=[], status=201)

    def post(*a, **kw):
        seen.calls.append((a[0] if a else kw.get("url"), kw))
        r = requests.Response()
        r.status_code, r._content = seen.status, b""
        return r
    monkeypatch.setattr(requests, "post", post)
    monkeypatch.setattr(requests.Session, "post", lambda self, *a, **kw: post(*a, **kw))
    monkeypatch.setattr(push, "valid_endpoint", lambda url: True)
    return seen


def test_a_notification_is_encrypted_for_the_browser(keys, browser, wire):
    pytest.importorskip("pywebpush")
    import http_ece
    assert push.push_enabled() is True
    assert push.notify_user(_Store(browser.sub), "alex@example.com", "Hello", "There", "/app/") == 1
    (url, kw), = wire.calls
    assert url == browser.sub["endpoint"]
    body = kw["data"]
    assert b"Hello" not in body
    clear = http_ece.decrypt(body, private_key=browser.key, auth_secret=browser.secret,
                             version="aes128gcm")
    assert json.loads(clear) == {"title": "Hello", "body": "There", "url": "/app/"}
    headers = {k.lower(): v for k, v in kw["headers"].items()}
    assert headers["authorization"].startswith("vapid ")


def test_a_dropped_subscription_is_removed(keys, browser, wire):
    pytest.importorskip("pywebpush")
    wire.status = 410
    store = _Store(browser.sub)
    assert push.notify_user(store, "alex@example.com", "Hello", "There") == 0
    assert store.subs == []


def test_keys_without_the_package_are_logged_once(keys, monkeypatch, caplog):
    monkeypatch.setattr(push, "_pywebpush", lambda: None)
    monkeypatch.setattr(push, "_said_missing", False, raising=False)
    with caplog.at_level(logging.WARNING, logger="neo.web.push"):
        assert push.push_enabled() is False
        assert push.push_enabled() is False
    said = [r.getMessage() for r in caplog.records if "pywebpush" in r.getMessage()]
    assert len(said) == 1
    assert os.environ["VAPID_PRIVATE_KEY"] not in said[0]


def test_no_keys_is_a_choice_and_stays_quiet(monkeypatch, caplog):
    monkeypatch.delenv("VAPID_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("VAPID_PRIVATE_KEY", raising=False)
    monkeypatch.setattr(push, "_pywebpush", lambda: None)
    monkeypatch.setattr(push, "_said_missing", False, raising=False)
    with caplog.at_level(logging.WARNING, logger="neo.web.push"):
        assert push.push_enabled() is False
    assert not caplog.records
