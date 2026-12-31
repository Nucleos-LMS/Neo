"""A CDN block in front of a provider must never reject a valid API key.

The failure pinned here: a valid API key comes back as ``HTTP 403: error
code: 1010``. That is not the provider. It is the CDN in front of it, which
can refuse urllib's default ``Python-urllib/3.x`` User-Agent outright, so the
request never reaches the provider and the provider never sees the key.

A validator must not read that 403 as "the provider refused this key" and
throw the key away. Two things fix it, and both are tested here:

  1. send an honest User-Agent on every validator probe, so the request
     actually reaches the provider; and
  2. when a 401/403 is a bare CDN block rather than a provider's auth
     response, STORE the key unverified instead of rejecting it — a WAF's
     opinion is not evidence about the key.

Nothing here weakens a real rejection: a provider 401 with a JSON body still
refuses the key.
"""
from __future__ import annotations

import pytest

import sys
from pathlib import Path


from neo.core import integrations_registry as registry, public_http  # noqa: E402


def test_probe_sends_a_real_user_agent(monkeypatch):
    """urllib's default UA is what Cloudflare bans, so never send it."""
    seen: dict[str, str] = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def getcode(self):
            return 200

        def read(self):
            return b"{}"

    def _fake_urlopen(req, timeout=None):
        seen.update(req.headers)
        return _Resp()

    monkeypatch.setattr(public_http, "open_same_host", _fake_urlopen)
    registry._http_get_with_auth("https://example.com/x", {"Authorization": "Bearer k"})

    ua = seen.get("User-agent") or seen.get("User-Agent") or ""
    assert ua, "no User-Agent sent — Cloudflare bans the urllib default"
    assert "urllib" not in ua.lower()
    # The caller's own headers still survive the merge.
    assert seen.get("Authorization") == "Bearer k"


def test_caller_may_override_the_user_agent(monkeypatch):
    captured: dict[str, str] = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def getcode(self):
            return 200

        def read(self):
            return b"{}"

    monkeypatch.setattr(
        public_http,
        "open_same_host",
        lambda req, timeout=None: (captured.update(req.headers), _Resp())[1],
    )
    registry._http_get_with_auth("https://example.com/x", {"User-Agent": "Mine/2"})
    assert (captured.get("User-agent") or captured.get("User-Agent")) == "Mine/2"


def test_edge_block_is_not_an_auth_refusal():
    # Cloudflare's bare body, the exact one Alex saw.
    assert registry._is_edge_block(403, "error code: 1010")
    assert registry._is_edge_block(403, "\nerror code: 1020\n")
    # A provider's real auth refusal is NOT an edge block.
    assert not registry._is_edge_block(
        401, '{"statusCode":401,"message":"Unauthorized","code":10120}'
    )
    assert not registry._is_edge_block(401, "")
    # Only 401/403 are ever in question.
    assert not registry._is_edge_block(500, "error code: 1010")


def _drata_validator():
    """Drata is a shipped app now: its key check lives in its own plugin."""
    from neo.core import app_plugins
    return app_plugins.hook("drata", "validate_key")


def test_drata_asks_a_path_that_needs_a_key(monkeypatch):
    """The API's root answers 200 to anybody (seen 2026-12-28), so a check
    against it would save every wrong key as good."""
    def api(url, headers):
        return (401, "Unauthorized") if "/public/" in url else (200, "")
    monkeypatch.setattr(registry, "_http_get_with_auth", api)
    with pytest.raises(registry.KeyRotationError, match="401"):
        registry.rotate_api_key(registry.get_integration("drata"), "a-bad-key",
                                "alex@example.com")


def test_drata_keeps_a_key_when_cloudflare_blocks_the_probe(monkeypatch):
    monkeypatch.setattr(
        registry, "_http_get_with_auth", lambda url, headers: (403, "error code: 1010")
    )
    ok, msg = _drata_validator()("a-perfectly-good-key")
    assert ok is True, "a CDN block must not throw away the user's key"
    assert "not verified" in msg


def test_drata_still_rejects_a_key_the_api_itself_refused(monkeypatch):
    monkeypatch.setattr(
        registry,
        "_http_get_with_auth",
        lambda url, headers: (
            401,
            '{"statusCode":401,"message":"Unauthorized","code":10120}',
        ),
    )
    ok, _ = _drata_validator()("a-bad-key")
    assert ok is False
