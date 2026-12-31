"""A broken Read.AI connection re-registers its OAuth client before consent.

The failure: Read.AI's authorization server kept minting valid
tokens for client client-abc while api.read.ai rejected every one of them
with ``invalid_token`` -- "no longer recognized by the server ... your client
should automatically re-register". Because consent still succeeded, "just
reconnect" looked like the fix. It was not: the next sync
401'd again after every reconnect.

So Connect on a BROKEN connection mints a fresh client first. The invariants
are unchanged from the first version of this file; what moved is WHERE the
registration lives. It used to be `readai._register_client`, ~70 lines of
RFC 7591 inline in this route with the org's own client name and callback
hostname baked into it. Registration is not a Read.AI feature -- it is
something any provider advertising a ``registration_endpoint`` supports -- so
it is now `neo/core/oauth_dcr.py`, and this route only decides WHEN to call
it. These tests hold the route to the same four promises across that move:
re-register when broken, never when healthy, never lose the old config, and
never let a registration failure block the consent flow.
"""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.core import oauth_dcr  # noqa: E402
from neo.domain.app_plugins.readai import connect as readai  # noqa: E402

OLD = {
    "client_id": "stale-client-id",
    "client_secret": "stale-secret",
    "redirect_uri": "https://example.test/auth/readai/callback",
    "scope": "openid offline_access meeting:read mcp:execute",
    "authorization_endpoint": "https://authn.read.ai/oauth2/auth",
    "token_endpoint": "https://authn.read.ai/oauth2/token",
    "registered_via": "dcr",
}


@pytest.fixture
def creds(tmp_path, monkeypatch):
    client = tmp_path / "readai_oauth_client.json"
    token = tmp_path / "readai_token.json"
    client.write_text(json.dumps(OLD))
    monkeypatch.setattr(readai, "CLIENT_CONFIG_PATH", client)
    monkeypatch.setattr(readai, "TOKEN_OUT_PATH", token)
    monkeypatch.setattr(readai, "_grant_service_read", lambda *p: None)
    return client, token


# --- when to re-register ----------------------------------------------------

def test_stale_when_the_token_carries_a_refresh_error(creds):
    _client, token = creds
    token.write_text(json.dumps(
        {"access_token": "x", "last_refresh_error": "invalid_grant"}))
    assert readai._client_is_stale() is True


def test_healthy_and_missing_tokens_are_not_stale(creds):
    _client, token = creds
    assert readai._client_is_stale() is False        # no token file at all
    token.write_text(json.dumps({"access_token": "x", "expires_at": 9999999999}))
    assert readai._client_is_stale() is False


def test_a_dcr_minted_client_does_not_re_register_on_its_own(creds):
    """The staleness signal is the ONLY thing that re-registers a healthy,
    DCR-minted client. Without it every Connect would burn a new client."""
    client, _token = creds
    assert oauth_dcr.needs_registration(client) is False


def test_a_legacy_console_client_is_replaced(creds):
    """No ``registered_via: dcr`` marker means the client predates DCR -- the
    hand-registered one Read.AI stopped honouring."""
    client, _token = creds
    legacy = dict(OLD)
    legacy.pop("registered_via")
    client.write_text(json.dumps(legacy))
    assert oauth_dcr.needs_registration(client) is True


# --- the registration itself ------------------------------------------------

def _endpoints():
    """What discover_endpoints() resolves to -- the well-known walk, or the
    provider defaults when it blips. Never a bare registration_endpoint."""
    return {
        "registration_endpoint": "https://api.read.ai/oauth/register",
        "authorization_endpoint": OLD["authorization_endpoint"],
        "token_endpoint": OLD["token_endpoint"],
        "scope": OLD["scope"],
    }


def test_registration_swaps_the_identity_and_keeps_everything_else(creds):
    client, _token = creds
    posted = {}

    def fake_post(url, json_body):
        posted["url"], posted["body"] = url, json_body
        return 201, json.dumps(
            {"client_id": "new-client-id", "client_secret": "new-secret"})

    cfg = oauth_dcr.register_client(
        OLD["redirect_uri"], _endpoints(), http_post=fake_post)
    oauth_dcr.write_client_config(cfg, client)

    assert posted["url"] == "https://api.read.ai/oauth/register"
    assert posted["body"]["redirect_uris"] == [OLD["redirect_uri"]]
    saved = json.loads(client.read_text())
    assert saved["client_id"] == "new-client-id"
    assert saved["client_secret"] == "new-secret"
    # Endpoints, redirect and scope are ours, not the registration response's.
    assert saved["redirect_uri"] == OLD["redirect_uri"]
    assert saved["scope"] == OLD["scope"]
    assert saved["token_endpoint"] == OLD["token_endpoint"]
    assert saved["authorization_endpoint"] == OLD["authorization_endpoint"]
    # The marker that stops the NEXT Connect re-registering a healthy client.
    assert saved["registered_via"] == "dcr"


def test_the_previous_client_is_kept_for_a_manual_undo(creds):
    """A registration that turns out not to be the problem must be undoable:
    the overwritten secret exists nowhere else."""
    client, _token = creds
    oauth_dcr.write_client_config({**OLD, "client_id": "new-client-id"}, client)

    prev = client.with_name(client.name + ".prev")
    assert json.loads(prev.read_text())["client_id"] == "stale-client-id"


def test_a_registration_with_no_credentials_is_refused(creds):
    client, _token = creds
    with pytest.raises(oauth_dcr.DcrError):
        oauth_dcr.register_client(
            OLD["redirect_uri"], _endpoints(),
            http_post=lambda u, b: (201, json.dumps({"client_name": "Neo"})))
    # The working config must survive a bad response untouched.
    assert json.loads(client.read_text())["client_id"] == "stale-client-id"


def test_a_registration_failure_does_not_block_consent(creds, monkeypatch):
    """Fail open: if the provider won't register us, Connect still runs with
    the client we already have. An attempt with a stale client is no worse
    than dead-ending someone who just wants to reconnect."""
    client, _token = creds
    from neo.domain.app_plugins.readai import client as readai_search
    monkeypatch.setattr(
        readai_search, "register_client",
        lambda *a, **k: (_ for _ in ()).throw(oauth_dcr.DcrError("nope")))
    monkeypatch.setattr(readai, "_redirect_uri", lambda request: OLD["redirect_uri"])

    cfg = readai._ensure_client(object(), force=True)

    assert cfg is not None and cfg["client_id"] == "stale-client-id"
