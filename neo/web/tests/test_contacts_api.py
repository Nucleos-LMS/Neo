"""Integration tests for GET /api/contacts — the federated contact typeahead.

Pins the contract the inline draft editor's pill autocomplete depends on:
auth-gated, a min-length guard so a single keystroke never fans out, federation
across only the user's ENABLED contacts apps (the contacts_apps setting), dedupe
by email, and — critically — graceful degradation: a broken/raising source is
skipped, never a 500.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

import neo.web.routes.api as api_mod  # noqa: E402


class _FakeOAuthClient:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo):
        self.userinfo = userinfo

    def create_client(self, name):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def vulcan_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "contacts-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")


@pytest.fixture
def app(vulcan_env):
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email="alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _enable(app, apps, email="alex@example.com"):
    import time
    store = app.state.store
    base = store._base if hasattr(store, "_base") else store
    base.set_user_settings(email, {"contacts_apps": apps}, now=int(time.time()))


def _sources(**fns):
    return fns


def test_contacts_401_when_anonymous(client):
    r = client.get("/api/contacts?q=jane", headers={"accept": "application/json"})
    assert r.status_code == 401


def test_short_query_never_fans_out(client, app, monkeypatch):
    _login(client, app)
    hit = {"n": 0}

    def _boom(q, email):
        hit["n"] += 1
        raise AssertionError("should not be called for short q")

    monkeypatch.setattr(api_mod, "_CONTACT_SOURCES", _sources(ms_graph=_boom))
    r = client.get("/api/contacts?q=a", headers={"accept": "application/json"})
    assert r.status_code == 200
    assert r.json() == {"contacts": []}
    assert hit["n"] == 0


def test_federates_and_dedupes_by_email(client, app, monkeypatch):
    _login(client, app)
    _enable(app, ["ms_graph", "slack"])

    def graph(q, email):
        return [{"name": "Jane Roe", "email": "jane@acme.com"},
                {"name": "Bob Lee", "email": "bob@acme.com"}]

    def slack(q, email):
        return [{"name": "Jane R.", "email": "JANE@acme.com"}]  # dup (case-diff)

    monkeypatch.setattr(api_mod, "_CONTACT_SOURCES", _sources(ms_graph=graph, slack=slack))
    r = client.get("/api/contacts?q=jane", headers={"accept": "application/json"})
    assert r.status_code == 200
    contacts = r.json()["contacts"]
    emails = [c["email"] for c in contacts]
    assert emails.count("jane@acme.com") == 1        # deduped across sources
    assert "bob@acme.com" in emails
    assert all(c["email"] == c["email"].lower() for c in contacts)
    # jane ranks above bob for q=jane
    assert emails.index("jane@acme.com") < emails.index("bob@acme.com")


def test_settings_gate_skips_disabled_sources(client, app, monkeypatch):
    _login(client, app)
    _enable(app, ["ms_graph"])  # slack disabled

    def graph(q, email):
        return [{"name": "Jane", "email": "jane@acme.com"}]

    def slack(q, email):
        return [{"name": "Slacker", "email": "slack@acme.com"}]

    monkeypatch.setattr(api_mod, "_CONTACT_SOURCES", _sources(ms_graph=graph, slack=slack))
    r = client.get("/api/contacts?q=acme", headers={"accept": "application/json"})
    emails = [c["email"] for c in r.json()["contacts"]]
    assert "jane@acme.com" in emails
    assert "slack@acme.com" not in emails  # disabled source never queried


def test_broken_source_degrades_gracefully(client, app, monkeypatch):
    _login(client, app)
    _enable(app, ["ms_graph", "hubspot"])

    def graph(q, email):
        return [{"name": "Jane", "email": "jane@acme.com"}]

    def hubspot(q, email):
        raise RuntimeError("hubspot exploded")

    monkeypatch.setattr(api_mod, "_CONTACT_SOURCES", _sources(ms_graph=graph, hubspot=hubspot))
    r = client.get("/api/contacts?q=jane", headers={"accept": "application/json"})
    assert r.status_code == 200  # NOT a 500 — a broken source is skipped
    emails = [c["email"] for c in r.json()["contacts"]]
    assert emails == ["jane@acme.com"]
