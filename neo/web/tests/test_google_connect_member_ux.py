"""Google connect for a member with more than one Google account.

  1. The connect always shows Google's account picker (prompt includes
     select_account) and still carries the card's login_hint.
  2. A second Google address gets its own slot instead of overwriting the
     first; the old single slot stays readable; listing shows each once.
  3. A sign-in-only token reads "Signed in only" with a Connect Gmail action.
  4. Status reports REFRESH health, not the access token's expiry.
  5. A Gmail/Google card named by product resolves to google_personal.
  10. The detail endpoint carries account, health, granted vs required scopes
      and the action hrefs; Disconnect can drop one address.

Reuses the fixtures of test_fix_connect_flow (same directory). Paths are
relative to this file.
"""
from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from .test_fix_connect_flow import (  # noqa: F401 -- pytest fixtures
    MEMBER, _offline_metadata, _sign_in, app, client, env,
)

FIRST = "member.work@school.example"
SECOND = "member.personal@gmail.example"
GMAIL_READ = "https://www.googleapis.com/auth/gmail.readonly"


def _connect(email, *, refresh="r", scope=f"openid email {GMAIL_READ}"):
    from neo.web.routes import auth as auth_routes
    req = SimpleNamespace(scope={"neo.connect_confirmed": True}, session={"user": {"email": MEMBER}},
                          app=SimpleNamespace(state=SimpleNamespace(store=None)))
    token = {"access_token": f"at-{email}", "refresh_token": refresh,
             "expires_in": 3600, "scope": scope, "userinfo": {"email": email}}
    resp = asyncio.run(auth_routes._handle_google_connect(
        req, {"slug": "google_personal", "user": MEMBER}, token))
    assert resp.status_code == 200, resp.body.decode()[:400]


def _status(slug="google_personal"):
    from neo.core import integrations_registry as reg
    return reg.status_for(reg.get_integration(slug), MEMBER)


# --- 1 ----------------------------------------------------------------------

def test_connect_always_shows_the_account_picker(client, app):
    _sign_in(client, app, MEMBER)
    _offline_metadata(app.state.oauth)
    r = client.get("/auth/google/connect/google_personal",
                   params={"login_hint": SECOND}, follow_redirects=False)
    assert r.status_code == 302
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert set(q["prompt"][0].split()) == {"consent", "select_account"}, q["prompt"]
    assert q["login_hint"] == [SECOND]
    assert q["access_type"] == ["offline"]


# --- 2 ----------------------------------------------------------------------

def test_second_google_account_does_not_overwrite_the_first(env):
    from neo.core import connections
    _connect(FIRST)
    _connect(SECOND)
    default = json.loads(connections.token_path(MEMBER, "google_personal").read_text())
    assert default["account"] == FIRST, "the first address stays the default"
    second = connections.token_path(MEMBER, "google_personal", account=SECOND)
    assert json.loads(second.read_text())["account"] == SECOND
    labels = [a["label"] for a in connections.list_accounts(MEMBER, "google_personal")]
    assert sorted(labels) == sorted([FIRST, SECOND]), "one row per address, no twins"
    # Reconnecting the first rewrites the default, still no duplicate.
    _connect(FIRST)
    labels = [a["label"] for a in connections.list_accounts(MEMBER, "google_personal")]
    assert sorted(labels) == sorted([FIRST, SECOND])


def test_a_legacy_single_slot_token_is_still_read(env):
    """Tokens written before per-address slots existed (no named slot)."""
    from neo.core import connections
    p = connections.token_path(MEMBER, "google_personal")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"access_token": "x", "refresh_token": "r",
                             "account": FIRST, "scope": GMAIL_READ,
                             "expires_at": int(time.time()) - 10}))
    connections.flag_path(MEMBER, "google_personal").touch()
    st = _status()
    assert [a["address"] for a in st["accounts"]] == [FIRST]
    # Adding a second address keeps the legacy one where it was.
    _connect(SECOND)
    assert json.loads(p.read_text())["account"] == FIRST
    assert sorted(a["address"] for a in _status()["accounts"]) == sorted([FIRST, SECOND])


def test_mail_accounts_lists_every_google_address(env):
    from neo.domain import capabilities
    _connect(FIRST)
    _connect(SECOND)
    got = capabilities.own_accounts(MEMBER, "mail", [("google_personal", "gmail")])
    assert sorted(a.label for a in got) == sorted([FIRST, SECOND]), got


# --- 3 ----------------------------------------------------------------------

def test_sign_in_only_token_reads_signed_in_only(env):
    from neo.core import connections
    p = connections.token_path(MEMBER, "google_primary")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"access_token": "x", "account": MEMBER,
                             "expires_at": int(time.time()) + 3000,
                             "scope": "openid email profile"}))
    st = _status("google_primary")
    assert st["status"] != "connected"
    assert st["signed_in_only"] is True
    assert st["status_label"] == "Signed in only"
    assert st["connect_action"]["label"] == "Connect Gmail"
    assert st["connect_action"]["href"].startswith("/auth/google/connect/google_personal")
    assert "gmail" in st["connect_action"]["href"]
    assert st["refresh_health"] is None and st["can_read_mail"] is False
    # No refresh token = no health: the access-token expiry is not shown,
    # even though the blob carries one.
    assert st["expires_at"] is None


# --- 4 ----------------------------------------------------------------------

def test_refresh_health_not_access_token_expiry(env):
    from neo.core import connections
    _connect(FIRST)
    p = connections.token_path(MEMBER, "google_personal")
    blob = json.loads(p.read_text())
    blob["expires_at"] = int(time.time()) - 86400  # access token long gone
    p.write_text(json.dumps(blob))
    st = _status()
    assert st["status"] == "connected", st
    assert st["refresh_health"] == "ok" and st["refresh_label"] == "Refresh OK"
    blob["last_refresh_error"] = "invalid_grant"
    p.write_text(json.dumps(blob))
    assert _status()["refresh_health"] == "failing"
    blob.pop("last_refresh_error")
    blob.pop("refresh_token")
    p.write_text(json.dumps(blob))
    assert _status()["refresh_health"] == "no_refresh_token"


def test_can_read_mail_per_address(env):
    _connect(FIRST)
    _connect(SECOND, scope="openid email https://www.googleapis.com/auth/calendar.readonly")
    rows = {a["address"]: a for a in _status()["accounts"]}
    assert rows[FIRST]["can_read_mail"] is True
    assert rows[SECOND]["can_read_mail"] is False


# --- 5 ----------------------------------------------------------------------

@pytest.mark.parametrize("alias", ["gmail", "google", "google_calendar", "Google-Mail"])
def test_google_card_alias_resolves_to_personal_connect(client, app, alias):
    _sign_in(client, app, MEMBER)
    r = client.get(f"/api/integrations/{alias}/status")
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert body["slug"] == "google_personal"
    assert body["start_route"] == "/auth/google/connect/google_personal"


def test_unknown_non_google_slug_still_404s(client, app):
    _sign_in(client, app, MEMBER)
    assert client.get("/api/integrations/not_a_thing/status").status_code == 404


def test_card_guidance_names_the_real_slug():
    from pathlib import Path
    cards = Path(__file__).resolve().parents[2] / "core" / "cards"
    for name in ("connect.md", "email.md"):
        text = (cards / name).read_text()
        assert "a personal-Google connection\"" not in text, name
    assert '"google_personal"' in (cards / "connect.md").read_text()


# --- 10 ---------------------------------------------------------------------

def test_detail_endpoint_carries_the_connection_panel(client, app, env):
    _sign_in(client, app, MEMBER)
    _connect(FIRST)
    body = client.get("/api/integrations/google_personal/status").json()
    c = body["connection"]
    assert c["account"] == FIRST
    assert c["refresh_health"] == "ok"
    assert GMAIL_READ in c["granted_scopes"]
    assert "https://www.googleapis.com/auth/calendar.events" in c["missing_scopes"]
    acts = c["actions"]
    assert acts["reauthorize"].endswith("login_hint=" + FIRST)
    assert acts["grant_more"] == acts["reauthorize"]
    assert acts["switch_account"] == "/auth/google/connect/google_personal"
    assert acts["add_account"] == "/auth/google/connect/google_personal"
    rows = client.get("/api/integrations").json()["rows"]
    gp = next(r for r in rows if r["slug"] == "google_personal")
    assert gp["connection"]["account"] == FIRST


def test_connection_detail_for_a_non_google_row_is_generic():
    from neo.web.routes.api import connection_detail
    c = connection_detail({"slug": "clickup", "identity": "(api key)", "scopes": []})
    assert c["required_scopes"] == [] and c["actions"] == {}


def test_disconnect_one_address_keeps_the_other(client, app, env):
    from neo.core import connections
    _sign_in(client, app, MEMBER)
    _connect(FIRST)
    _connect(SECOND)
    r = client.post(f"/api/integrations/google_personal/disconnect?account={SECOND}")
    assert r.status_code == 200 and "moved" not in r.json() and ": disconnected" in r.json()["message"], r.text
    assert [a["address"] for a in _status()["accounts"]] == [FIRST]
    # Disconnecting the default also drops its twin and re-points the default.
    _connect(SECOND)
    r = client.post("/api/integrations/google_personal/disconnect")
    assert r.status_code == 200
    left = connections.list_accounts(MEMBER, "google_personal")
    assert [a["label"] for a in left] == [SECOND]
    assert left[0]["is_default"] is True
    grant = connections.credentials_for(MEMBER, "google_personal")
    assert grant.token_path and json.loads(grant.token_path.read_text())["account"] == SECOND
