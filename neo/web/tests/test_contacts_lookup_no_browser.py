"""A contact card's first lookup never waits on a headless browser.

GET /api/contacts/lookup took 3.6s (Salesforce) and
8.6s (LinkedIn) on card open because both fell back to launching headless
Chromium in neo/domain/contacts_browser.py under one process-wide lock. The
default call now answers without a browser (a ``deferred`` placeholder or the
LinkedIn search link); ``deep=1``, which the card sends after first paint, is
the only path that may run the browser resolvers.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

import neo.web.routes.contacts as contacts  # noqa: E402

VIEWER = "viewer@example.org"


class _FakeOAuthClient:
    def __init__(self, info):
        self.info = info

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.info)}


class _FakeOAuth:
    def __init__(self, info):
        self.info = info

    def create_client(self, name):
        return _FakeOAuthClient(self.info)


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "nobrowser.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", VIEWER)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    app = vulcan_app_mod.create_app()
    c = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": VIEWER, "name": "T"})
    r = c.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    contacts._CACHE.clear()
    yield c
    contacts._CACHE.clear()


@pytest.fixture
def browser_calls(monkeypatch):
    """Patch both browser resolvers; record calls; never launch Chromium."""
    from neo.domain.app_plugins.hubspot import contacts as crm
    from neo.domain.app_plugins.linkedin_browser import contacts_browser as li_browser
    from neo.domain.app_plugins.salesforce import contacts_browser as sf_browser
    calls: list[str] = []

    def sf(email, name, user=None):
        calls.append("salesforce")
        return {"status": "found", "profile": {"name": "Browser SF"},
                "url": "https://sf.example.org/c/1"}

    def li(email, name, user=None):
        calls.append("linkedin")
        return {"status": "found", "profile": {"name": "Browser LI"},
                "url": "https://www.linkedin.com/in/someone"}

    monkeypatch.setattr(sf_browser, "resolve", sf)
    monkeypatch.setattr(li_browser, "resolve", li)
    # No Salesforce OAuth token and no CRM: the browser is the only resolver.
    import neo.domain.salesforce as sfmod

    def no_token(cls, user=None, account=None):
        raise sfmod.SalesforceDisabled("no token")

    monkeypatch.setattr(sfmod.SalesforceConfig, "load", classmethod(no_token))
    monkeypatch.setattr(crm, "api_key", lambda viewer: None)
    return calls


@pytest.mark.parametrize("source", ["salesforce", "linkedin"])
def test_default_lookup_never_launches_a_browser(client, browser_calls, source):
    t0 = time.monotonic()
    r = client.get(f"/api/contacts/lookup?source={source}&email=jane.doe@example.org&name=Jane Doe")
    assert r.status_code == 200, r.text
    body = r.json()
    assert browser_calls == [], f"{source} default lookup drove a browser"
    assert body["source"] == source
    assert body.get("deferred") is True
    assert body["status"] in ("pending", "link")
    if source == "linkedin":
        # The zero-auth answer still lands on first paint.
        assert body["status"] == "link"
        assert "linkedin.com/search/results/people" in body["url"]
    assert time.monotonic() - t0 < 2.0


@pytest.mark.parametrize("source,name", [("salesforce", "Browser SF"),
                                          ("linkedin", "Browser LI")])
def test_deep_lookup_runs_the_browser_and_caches(client, browser_calls, source, name):
    q = f"/api/contacts/lookup?source={source}&email=jane.doe@example.org&name=Jane Doe"
    first = client.get(q).json()
    assert first.get("deferred") is True          # placeholder is not cached
    deep = client.get(q + "&deep=1").json()
    assert browser_calls == [source]
    assert deep["status"] == "found" and deep["profile"]["name"] == name
    assert not deep.get("deferred")
    # The next card open is served the browser-resolved row from the cache,
    # still without launching anything.
    again = client.get(q).json()
    assert again["profile"]["name"] == name
    assert browser_calls == [source]


def test_api_sources_ignore_deep_flag(client, monkeypatch):
    seen = []

    def fake(email, name, viewer=""):  # no ``browser`` kwarg: must not get one
        seen.append(viewer)
        return {"status": "found", "profile": {"note": "ok"}}

    monkeypatch.setitem(contacts.SOURCES, "google",
                        {"label": "G", "connected": lambda v="": True, "lookup": fake})
    r = client.get("/api/contacts/lookup?source=google&email=x@example.org&deep=1")
    assert r.json()["status"] == "found"
    assert seen == [VIEWER]
