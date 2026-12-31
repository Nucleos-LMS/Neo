"""``/api/connect/*`` — the wizard's backend, end to end over HTTP.

Hermetic: an empty credentials dir, which is exactly the situation that
produced the dead button — nothing provisioned, nothing connected.
"""
from __future__ import annotations

import sys
from pathlib import Path


import pytest  # noqa: E402

pytest.importorskip("authlib")
from fastapi.testclient import TestClient  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, info): self.userinfo = info
    async def authorize_access_token(self, request): return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, info): self.userinfo = info
    def create_client(self, name): return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "t.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g")
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    (tmp_path / "creds").mkdir(parents=True, exist_ok=True)
    from neo.web import connect_session
    connect_session._SESSIONS.clear()
    import neo.web.app as web_app_mod
    app = web_app_mod.create_app()
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "Alex"})
    c = TestClient(app, base_url="https://testserver")
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302
    return c


def test_signed_out_gets_401_not_a_ladder():
    import neo.web.app as web_app_mod
    app = web_app_mod.create_app()
    with TestClient(app, base_url="https://testserver") as c:
        assert c.get("/api/connect/salesforce").status_code == 401


def test_describe_returns_the_ladder_and_the_promise(client):
    r = client.get("/api/connect/salesforce")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["app"]["name"] == "Salesforce"
    # Screen 2: what Neo will be able to do, in the user's language.
    assert any("approval" in c for c in d["capabilities"])
    types = [m["type"] for m in d["methods"]]
    assert "oauth" in types and "browser" in types
    oauth = next(m for m in d["methods"] if m["type"] == "oauth")
    assert oauth["status"] == "unavailable"       # nothing provisioned here
    assert d["chosen"]["type"] == "browser"       # ...so Neo picks the floor
    assert d["status"] == "ready"


def test_start_then_advance_hands_back_a_live_stream(client):
    s = client.post("/api/connect/salesforce/session", json={}).json()
    assert s["state"] == "picking_method"
    assert s["method"]["type"] == "browser"
    a = client.post(f"/api/connect/sessions/{s['session_id']}/advance",
                    json={"runtime": "auto"}).json()
    assert a["state"] == "launching"
    assert a["stream_url"].startswith("/browser-session/salesforce?cs=")
    # The stream carries the session id so the window can report back.
    assert s["session_id"] in a["stream_url"]


def test_choosing_a_method_explicitly_is_honoured(client):
    """'Choose how Neo connects' is a quiet escape hatch, and it works."""
    s = client.post("/api/connect/salesforce/session",
                    json={"method": "oauth"}).json()
    assert s["method"]["type"] == "oauth"


def test_verify_probes_rather_than_assuming_success(client):
    """A closed window is not evidence a token landed."""
    s = client.post("/api/connect/salesforce/session", json={}).json()
    v = client.post(f"/api/connect/sessions/{s['session_id']}/verify").json()
    assert v["state"] == "failed" and v["reason"] == "not_connected"
    assert "couldn't confirm" in v["message"]


def test_fallback_walks_the_ladder(client):
    s = client.post("/api/connect/salesforce/session",
                    json={"method": "oauth"}).json()
    f = client.post(f"/api/connect/sessions/{s['session_id']}/fallback").json()
    assert f["method"]["type"] == "browser"


def test_another_user_cannot_drive_someone_elses_session(client, monkeypatch):
    s = client.post("/api/connect/salesforce/session", json={}).json()
    from neo.web import connect_session
    connect_session._SESSIONS[s["session_id"]].user = "skyler@example.com"
    assert client.get(f"/api/connect/sessions/{s['session_id']}").status_code == 404
    assert client.post(
        f"/api/connect/sessions/{s['session_id']}/advance", json={}
    ).status_code == 404


def test_request_access_files_it_with_whoever_can_fix_it(client):
    """Screen 10: when nothing is open, you get a request, not a shrug."""
    r = client.post("/api/connect/brex/request-access")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["ok"] and d["request_id"].startswith("connect-brex-")
    import neo.web.app as _a  # noqa: F401
    # It is RECORDED (change_requests), not mailed on anyone's behalf.
    store = client.app.state.store
    base = getattr(store, "_base", store)
    rec = base.get_change_request(d["request_id"])
    assert rec and rec["requester_id"] == "alex@example.com"
    assert "Brex" in rec["summary"]


def test_cancel_drops_the_attempt(client):
    s = client.post("/api/connect/salesforce/session", json={}).json()
    assert client.post(f"/api/connect/sessions/{s['session_id']}/cancel").json()["ok"]
    assert client.get(f"/api/connect/sessions/{s['session_id']}").status_code == 404


def test_integrations_payload_carries_the_ladder_for_every_app(client):
    """The page needs ONE status per app — the best method's — not one row
    per credential method with a button that may be a dead end."""
    d = client.get("/api/integrations").json()
    apps = {a["id"]: a for a in d["catalog"]["apps"]}
    sf = apps.get("salesforce")
    assert sf, sorted(apps)
    assert sf["status"] in ("ready", "connected", "expired", "needs_setup")
    assert sf["status_label"]
    assert any(m["type"] == "browser" for m in sf["methods"])


def test_an_api_key_app_runs_the_same_wizard(client):
    """Screen 13: a paste-a-key app is a RUNG, not a different surface.

    ``advance`` on an api_key method parks the session in ``gathering`` with
    the reason the wizard keys its key screen off. Before this the wizard
    fell through to the live-browser screen, which for an api_key method has
    no stream and no redirect — a blank panel with nowhere to type.
    """
    d = client.get("/api/connect/hubspot").json()
    assert d["chosen"]["type"] == "api_key"
    s = client.post("/api/connect/hubspot/session", json={}).json()
    a = client.post(f"/api/connect/sessions/{s['session_id']}/advance",
                    json={}).json()
    assert a["state"] == "gathering" and a["reason"] == "api_key"
    assert not a["stream_url"] and not a["redirect_url"]


def test_the_key_screen_knows_where_to_get_the_key(client):
    """A bare password box assumes you already know where the vendor hides
    the key. The registry's own self-onboarding copy rides the method."""
    d = client.get("/api/connect/hubspot").json()
    m = next(m for m in d["methods"] if m["type"] == "api_key")
    assert "key_help" in m and "key_url" in m
    assert m["key_url"], "hubspot's registry row declares a key_url"


def test_a_blocked_card_in_a_thread_is_offered_the_fork_too(client):
    """The Connections PAGE reads a ladder; a [CONNECT_CARD] reads one slug.

    Without this the card for a never-provisioned connector still rendered a
    live Connect that could only 503 — the same dead button, second surface.
    The status probe now carries why it's blocked and which method on the
    same app actually works.
    """
    r = client.get("/api/integrations/salesforce/status")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["app_id"] == "salesforce"
    assert d["blocked_reason"], "an unprovisioned oauth client is a named wall"
    assert d["who_can_fix"] == "super_admin"
    assert d["alternative"]["type"] == "browser"
    assert d["alternative"]["start_route"] == "/browser-session/salesforce"


def test_a_healthy_connector_carries_no_fork(client):
    """The fork is for blocked methods only — an api_key connector the user
    can fill in themselves is not blocked and must not be dressed as such."""
    d = client.get("/api/integrations/hubspot/status").json()
    assert not d["blocked_reason"] and d["alternative"] is None


def test_the_sign_in_window_forwards_runtime_and_session(client):
    """The streamed window must carry BOTH ids onto its websocket.

    ``runtime`` is the older of the two and it was silently dropped: the page
    template reads ``data-runtime``, the route never put ``runtime`` in the
    template context, and Jinja renders an undefined as "". So every
    "run this on my Mac" link (browser_session.py builds
    ``?runtime=<device>``) actually opened a session on the VPS, with no
    error anywhere. ``cs`` is what lets the Connect wizard follow the
    sign-in it opened.
    """
    r = client.get("/browser-session/salesforce?runtime=Owners-Mac-mini.local"
                   "&cs=abc123")
    assert r.status_code == 200, r.text
    assert 'data-runtime="Owners-Mac-mini.local"' in r.text
    assert 'data-cs="abc123"' in r.text
