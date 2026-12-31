"""API tests for the persisted triage inbox endpoints.

  GET  /api/triage                 -> {counts, items}
  POST /api/triage/{id}/dismiss    -> {ok}
  POST /api/triage/{id}/keep       -> {ok}

Reuses the TestClient + _FakeOAuth login fixtures from test_api_chat.py so the
session-cookie auth path is exercised end-to-end.
"""
from __future__ import annotations

import time

from .test_api_chat import (  # noqa: F401  (fixtures)
    app,
    client,
    store,
    vulcan_env,
    _login,
)

DAY = 86400


def _seed_item(store, **kw):
    base = store._base if hasattr(store, "_base") else store
    now = int(time.time())
    return base.add_triage_item(
        owner_email=kw.get("owner_email", "alex@example.com"),
        priority=kw.get("priority", "high"),
        title=kw.get("title", "Blair Example — PR review"),
        summary=kw.get("summary", "Blocking her merge."),
        source_kind=kw.get("source_kind", "email"),
        source_ref=kw.get("source_ref", "https://outlook.office365.com/x"),
        now=kw.get("now", now),
    )


def test_triage_401_when_anonymous(client, store):
    _seed_item(store)
    r = client.get("/api/triage", headers={"accept": "application/json"})
    assert r.status_code == 401
    assert r.json()["error"] == "unauthenticated"


def test_get_triage_shape_and_counts(client, app, store):
    _login(client, app)
    _seed_item(store, priority="high", source_ref="a")
    _seed_item(store, priority="medium", source_ref="b")
    _seed_item(store, priority="low", source_ref="c")
    r = client.get("/api/triage", headers={"accept": "application/json"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["counts"] == {"high": 1, "medium": 1, "low": 1}
    assert len(body["items"]) == 3
    it = body["items"][0]
    assert set(it) >= {
        "id", "priority", "title", "summary", "source_kind",
        "source_ref", "created_at", "expires_at", "keep",
    }


def test_dismiss_removes_item(client, app, store):
    _login(client, app)
    rid = _seed_item(store, source_ref="a")
    r = client.post(f"/api/triage/{rid}/dismiss", headers={"accept": "application/json"})
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    body = client.get("/api/triage", headers={"accept": "application/json"}).json()
    assert all(i["id"] != rid for i in body["items"])


def test_keep_cancels_expiry(client, app, store):
    _login(client, app)
    # An item near expiry.
    soon = int(time.time()) - 29 * DAY  # created 29 days ago -> ~1 day left
    rid = _seed_item(store, source_ref="a", now=soon)
    r = client.post(f"/api/triage/{rid}/keep", headers={"accept": "application/json"})
    assert r.status_code == 200
    assert r.json() == {"ok": True}
    body = client.get("/api/triage", headers={"accept": "application/json"}).json()
    it = next(i for i in body["items"] if i["id"] == rid)
    assert it["keep"] == 1
    assert it["expires_at"] is None


def test_get_triage_sweeps_expired(client, app, store):
    _login(client, app)
    # Un-kept item created 40 days ago -> past 30-day expiry -> swept on read.
    old = int(time.time()) - 40 * DAY
    _seed_item(store, source_ref="stale", now=old)
    _seed_item(store, source_ref="fresh")
    body = client.get("/api/triage", headers={"accept": "application/json"}).json()
    refs = {i["source_ref"] for i in body["items"]}
    assert "stale" not in refs
    assert "fresh" in refs


# ---------------------------------------------------------------------------
# Cross-user isolation (flag ON)
#
# The triage READ path was already owner-scoped, but the per-item WRITE paths
# (dismiss / keep / open) took a bare id with no ownership check, so any
# signed-in user could act on anyone else's items. These tests pin that shut.
# They need their own app fixture: cross-tenant isolation only EXISTS with
# VULCAN_MULTI_USER on (flag OFF, _scope() is None and every signed-in user is
# permitted by design), and the flag must be PINNED rather than inherited —
# the promotion gate's worktree exports nothing (cf. test_api_reminders).
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

from .test_api_chat import _FakeOAuth  # noqa: E402

ALEX = "alex@example.com"
OTHER = "grayson.example@example.com"


@pytest.fixture
def mu_app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "triage-mu.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def mu_client(mu_app):
    from starlette.testclient import TestClient
    return TestClient(mu_app, base_url="https://testserver")


@pytest.fixture
def mu_store(mu_app):
    return mu_app.state.store


def _mu_login(client, app, email):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _hdr():
    return {"accept": "application/json"}


@pytest.mark.parametrize("action", ["dismiss", "keep", "open"])
def test_other_user_cannot_write_my_triage_item(mu_client, mu_app, mu_store, action):
    """User B gets 404 on dismiss/keep/open for user A's item — and A's item
    is genuinely untouched afterwards."""
    rid = _seed_item(mu_store, owner_email=ALEX, source_ref="a")
    _mu_login(mu_client, mu_app, OTHER)

    r = mu_client.post(f"/api/triage/{rid}/{action}", headers=_hdr())
    assert r.status_code == 404, r.text

    base = mu_store._base if hasattr(mu_store, "_base") else mu_store
    item = base.get_triage_item(rid)
    assert item["dismissed"] == 0
    assert item["keep"] == 0


def test_owner_can_still_write_their_own_item(mu_client, mu_app, mu_store):
    """The gate must not lock the actual owner out."""
    rid = _seed_item(mu_store, owner_email=OTHER, source_ref="a")
    _mu_login(mu_client, mu_app, OTHER)

    assert mu_client.post(f"/api/triage/{rid}/keep", headers=_hdr()).status_code == 200
    base = mu_store._base if hasattr(mu_store, "_base") else mu_store
    assert base.get_triage_item(rid)["keep"] == 1

    assert mu_client.post(
        f"/api/triage/{rid}/dismiss", headers=_hdr()).status_code == 200
    assert base.get_triage_item(rid)["dismissed"] == 1


def test_null_owner_item_invisible_to_non_primary(mu_client, mu_app, mu_store):
    """A legacy NULL-owner row belongs to the primary user alone: a member
    must neither see it nor be able to write to it."""
    rid = _seed_item(mu_store, owner_email=None, source_ref="legacy")
    base = mu_store._base if hasattr(mu_store, "_base") else mu_store
    assert base.get_triage_item(rid)["owner_email"] is None

    _mu_login(mu_client, mu_app, OTHER)
    body = mu_client.get("/api/triage", headers=_hdr()).json()
    assert all(i["id"] != rid for i in body["items"])
    assert mu_client.post(
        f"/api/triage/{rid}/dismiss", headers=_hdr()).status_code == 404
    assert base.get_triage_item(rid)["dismissed"] == 0


def test_null_owner_item_still_visible_to_primary(mu_client, mu_app, mu_store):
    """...and the primary user keeps their legacy backlog (no regression)."""
    rid = _seed_item(mu_store, owner_email=None, source_ref="legacy")
    _mu_login(mu_client, mu_app, ALEX)
    body = mu_client.get("/api/triage", headers=_hdr()).json()
    assert any(i["id"] == rid for i in body["items"])
    assert mu_client.post(
        f"/api/triage/{rid}/dismiss", headers=_hdr()).status_code == 200


def test_triage_read_excludes_other_users_items(mu_client, mu_app, mu_store):
    """Regression pin on the read path the audit found already correct."""
    mine = _seed_item(mu_store, owner_email=OTHER, source_ref="mine")
    theirs = _seed_item(mu_store, owner_email=ALEX, source_ref="theirs")
    _mu_login(mu_client, mu_app, OTHER)
    ids = {i["id"] for i in mu_client.get("/api/triage", headers=_hdr()).json()["items"]}
    assert mine in ids
    assert theirs not in ids
