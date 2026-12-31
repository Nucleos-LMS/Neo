"""Tests for neo/core/oauth_dcr.py — the app-agnostic DCR capability.

The point of this module is that it is PLATFORM: RFC 9728 -> 8414 -> 7591 and
nothing else. So alongside the behaviour tests there is a guard that no
provider hostname and no deployment identity ever creeps back into it, because
that is exactly how "a capability" quietly becomes "an app in the repo".

All HTTP is injected — no network.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from neo.core import oauth_dcr  # noqa: E402

DEFAULTS = oauth_dcr.Defaults(
    authorization_endpoint="https://as.example/oauth2/auth",
    token_endpoint="https://as.example/oauth2/token",
    registration_endpoint="https://api.example/oauth/register",
    audience="https://api.example/mcp",
    scope="openid offline_access thing:read thing:write",
)


# ---- the module stays app-agnostic --------------------------------------

def test_module_names_no_provider_and_no_deployment():
    """Alex: "no apps should be platform". A platform capability
    that hardcodes one provider's host, or one org's name, is an app wearing a
    capability's clothes. Pin it so the next edit cannot re-import either."""
    import io
    import tokenize

    src = (Path(__file__).resolve().parents[2] / "neo" / "core" / "oauth_dcr.py").read_text()
    # Prose may cite the incident that caused this module by name; CODE may
    # not. So strip comments and string literals and inspect what is left —
    # identifiers, URLs, defaults. That is the surface an edit would use to
    # smuggle a provider back in.
    code = " ".join(
        tok.string
        for tok in tokenize.generate_tokens(io.StringIO(src).readline)
        if tok.type not in (tokenize.STRING, tokenize.COMMENT)
    ).lower()
    for banned in ("read.ai", "readai", "exampleco"):
        assert banned not in code, (
            f"{banned!r} leaked into app-agnostic platform code")


def test_client_name_is_deployment_config_not_a_baked_in_org(monkeypatch):
    monkeypatch.delenv(oauth_dcr.CLIENT_NAME_ENV, raising=False)
    # Unset -> the product default, which names no org.
    assert oauth_dcr.client_name() == oauth_dcr.DEFAULT_CLIENT_NAME
    assert "(" not in oauth_dcr.DEFAULT_CLIENT_NAME
    monkeypatch.setenv(oauth_dcr.CLIENT_NAME_ENV, "Assistant (Acme)")
    assert oauth_dcr.client_name() == "Assistant (Acme)"


# ---- discovery -----------------------------------------------------------

def test_discover_falls_back_to_defaults_when_metadata_unreachable():
    def boom(url, timeout=20):
        raise OSError("dns")

    eps = oauth_dcr.discover_endpoints("https://api.example/.well-known/x",
                                       DEFAULTS, http_get=boom)

    assert eps == DEFAULTS.as_endpoints()


def test_discover_walks_resource_then_authorization_server():
    def fake_get(url, timeout=20):
        if url.endswith("/.well-known/x"):
            return {"resource": "https://api.example/mcp",
                    "authorization_servers": ["https://as.example/"]}
        assert url == "https://as.example/.well-known/oauth-authorization-server"
        return {
            "authorization_endpoint": "https://as.example/v2/auth",
            "token_endpoint": "https://as.example/v2/token",
            "registration_endpoint": "https://as.example/v2/register",
            "scopes_supported": ["openid", "offline_access", "thing:read"],
        }

    eps = oauth_dcr.discover_endpoints("https://api.example/.well-known/x",
                                       DEFAULTS, http_get=fake_get)

    assert eps["registration_endpoint"] == "https://as.example/v2/register"
    assert eps["audience"] == "https://api.example/mcp"
    # thing:write is not advertised, so asking for it would risk a rejected
    # registration. Drop it rather than send it.
    assert "thing:write" not in eps["scope"]
    assert "thing:read" in eps["scope"]


def test_discover_keeps_defaults_when_no_authorization_server_listed():
    eps = oauth_dcr.discover_endpoints(
        "https://api.example/.well-known/x", DEFAULTS,
        http_get=lambda url, timeout=20: {"resource": "https://other/mcp"})
    assert eps["audience"] == "https://other/mcp"
    assert eps["token_endpoint"] == DEFAULTS.token_endpoint


# ---- registration --------------------------------------------------------

def _reg_payload(**over):
    body = {
        "client_id": "dcr-client-1",
        "client_secret": "dcr-secret-1",
        "scope": "openid offline_access thing:read",
        "audience": ["https://api.example/mcp"],
        "registration_access_token": "rat-1",
        "registration_client_uri": "https://as.example/register/dcr-client-1",
    }
    body.update(over)
    return body


def test_register_mints_and_marks_the_config():
    posted = {}

    def fake_post(url, body):
        posted.update(url=url, body=body)
        return 201, json.dumps(_reg_payload())

    cfg = oauth_dcr.register_client(
        "https://app.example/auth/x/callback", DEFAULTS.as_endpoints(),
        name="Neo (Acme)", http_post=fake_post)

    assert posted["url"] == DEFAULTS.registration_endpoint
    assert posted["body"]["client_name"] == "Neo (Acme)"
    assert posted["body"]["redirect_uris"] == ["https://app.example/auth/x/callback"]
    assert cfg["client_id"] == "dcr-client-1"
    assert cfg["client_secret"] == "dcr-secret-1"
    # The marker is what stops a start route re-registering on every Connect.
    assert cfg["registered_via"] == "dcr"
    # audience arrives as a list from the AS; an authorize URL needs a scalar.
    assert cfg["audience"] == "https://api.example/mcp"
    # management creds kept so the client can be revoked later
    assert cfg["registration_access_token"] == "rat-1"


@pytest.mark.parametrize("status,payload", [
    (400, {"error": "invalid_client_metadata"}),
    (200, {"client_secret": "orphan"}),          # no client_id
])
def test_register_refuses_anything_that_is_not_a_created_client(status, payload):
    with pytest.raises(oauth_dcr.DcrError):
        oauth_dcr.register_client(
            "https://app.example/cb", DEFAULTS.as_endpoints(),
            http_post=lambda url, body: (status, json.dumps(payload)))


def test_register_refuses_non_json():
    with pytest.raises(oauth_dcr.DcrError):
        oauth_dcr.register_client(
            "https://app.example/cb", DEFAULTS.as_endpoints(),
            http_post=lambda url, body: (200, "<html>nope</html>"))


def test_register_says_so_when_the_provider_has_no_dcr():
    """Not every provider supports RFC 7591. Saying that plainly is what lets
    a caller fall back to a console-issued client instead of retrying."""
    eps = dict(DEFAULTS.as_endpoints(), registration_endpoint="")
    with pytest.raises(oauth_dcr.DcrError) as e:
        oauth_dcr.register_client("https://app.example/cb", eps,
                                  http_post=lambda url, body: (201, "{}"))
    assert "console" in str(e.value)


def test_register_wraps_network_failure():
    def boom(url, body):
        raise OSError("connection refused")

    with pytest.raises(oauth_dcr.DcrError) as e:
        oauth_dcr.register_client("https://app.example/cb",
                                  DEFAULTS.as_endpoints(), http_post=boom)
    assert DEFAULTS.registration_endpoint in str(e.value)


# ---- persistence ---------------------------------------------------------

def test_write_client_config_is_atomic_and_leaves_no_droppings(tmp_path, monkeypatch):
    monkeypatch.setattr(oauth_dcr, "preserve_perms", lambda p, u=None: None)
    target = tmp_path / "client.json"
    cfg = {"client_id": "c", "client_secret": "s", "registered_via": "dcr"}

    oauth_dcr.write_client_config(cfg, target)

    assert json.loads(target.read_text()) == cfg
    assert [p.name for p in tmp_path.iterdir()] == ["client.json"]


def test_needs_registration_true_for_missing_legacy_and_corrupt(tmp_path):
    assert oauth_dcr.needs_registration(tmp_path / "absent.json") is True

    legacy = tmp_path / "legacy.json"          # console-issued: no DCR marker
    legacy.write_text(json.dumps({"client_id": "console-abc"}))
    assert oauth_dcr.needs_registration(legacy) is True

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_text("{not json")
    assert oauth_dcr.needs_registration(corrupt) is True

    no_id = tmp_path / "noid.json"
    no_id.write_text(json.dumps({"registered_via": "dcr"}))
    assert oauth_dcr.needs_registration(no_id) is True


def test_needs_registration_false_for_a_dcr_config(tmp_path):
    """Self-healing must not turn into re-registering on every Connect."""
    p = tmp_path / "dcr.json"
    p.write_text(json.dumps({"client_id": "c", "registered_via": "dcr"}))
    assert oauth_dcr.needs_registration(p) is False
