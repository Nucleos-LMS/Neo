"""Cross-tenant reads are refused.

1. ``GET /api/apps/{slug}/automation`` carries an app's automation SCRIPT
   SOURCE, version history and run records (which name other users'
   requester emails + task numbers), so it needs ``can_view``, just as its
   PUT twin enforces ownership.

2. ``GET /files`` (the legacy JSON route, un-prefixed — NOT /api/files)
   must pass the caller's scope to ``unified_files()``: with no scope it
   defaults to the SHARED/primary user's Graph + Drive tokens, which an
   unscoped caller must never reach. Same rule as /api/files.

Hermetic: throwaway state DB, fake-OAuth login (same shape as
test_api_vault), no network — the shared fan-out is monkeypatched to a
tripwire so a regression fails loudly instead of leaking quietly.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

JSON = {"accept": "application/json"}
ALEX = "alex@example.com"   # primary (ECHO_PRIMARY_USER default)
OTHER = "other@example.com"

APP = "acme_expense"
SPEC = {"slug": APP, "display_name": "Acme Expense", "kind": "app",
        "identity_mode": "org", "category": "Finance"}


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "authz-test.db"))
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ALEX},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    import neo.web.app as vulcan_app_mod
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(app):
    return TestClient(app, base_url="https://testserver")


def _login(client, app, email: str):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _register_app(owner: str) -> None:
    from neo.domain import org_apps
    org_apps.add_app(dict(SPEC), created_by=owner)


# --- 1. the automation read is gated by app visibility ----------------------


def test_automation_read_404s_for_a_viewer_the_app_is_not_visible_to(client, app):
    _login(client, app, ALEX)        # seeds Alex (primary/owner row)
    _register_app(ALEX)              # private by default

    _login(client, app, OTHER)
    r = client.get(f"/api/apps/{APP}/automation", headers=JSON)
    assert r.status_code == 404, r.text
    # And nothing of the app's internals leaks in the refusal body.
    assert "automation" not in r.json()


def test_automation_read_still_works_for_the_owner(client, app):
    _login(client, app, ALEX)
    _register_app(ALEX)
    r = client.get(f"/api/apps/{APP}/automation", headers=JSON)
    assert r.status_code == 200, r.text
    body = r.json()
    assert "automation" in body and "runs" in body


def test_automation_read_opens_when_the_app_is_shared(client, app):
    _login(client, app, ALEX)
    _register_app(ALEX)
    _login(client, app, OTHER)       # upsert OTHER's user row before sharing
    from neo.domain import org_apps
    org_apps.share_app(APP, OTHER, actor=ALEX)
    r = client.get(f"/api/apps/{APP}/automation", headers=JSON)
    assert r.status_code == 200, r.text


def test_automation_read_404s_on_an_unknown_slug(client, app):
    _login(client, app, OTHER)
    r = client.get("/api/apps/no_such_app/automation", headers=JSON)
    assert r.status_code == 404


# --- 2. /files JSON never fans out on the shared tokens for non-primary -----


def test_files_json_nonprimary_never_touches_the_shared_tokens(client, app, monkeypatch):
    def _boom(*a, **kw):  # tripwire: the shared fan-out must not run
        raise AssertionError("unified_files reached with the shared tokens")

    import neo.web.neo_aggregator as agg
    import neo.web.routes.files as files_mod
    monkeypatch.setattr(files_mod, "unified_files", _boom)
    # /api/files only calls unified_files for a non-primary caller when it
    # has resolved THEIR OWN graph factory; with no connection it must not.
    monkeypatch.setattr(agg, "unified_files", _boom)

    _login(client, app, OTHER)
    r = client.get("/files", headers=JSON)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["files"] == []
    assert "Connect your Microsoft 365" in (body.get("errors") or {}).get("files", "")


def test_files_json_primary_reads_their_own_connection(client, app, monkeypatch):
    # Now ("per-user everywhere") the primary no longer
    # gets the shared-token fan-out either: /files routes them through
    # /api/files like everyone else, on THEIR OWN Graph client. Notion — one
    # workspace integration, not a person's account — stays primary-only.
    rows = [{"name": "plan.xlsx", "source": "sharepoint"}]
    own_gc = object()
    seen = {}

    def _fake_unified(sources=None, graph_client_factory=None, **kw):
        seen["sources"] = set(sources or ())
        seen["gc"] = graph_client_factory() if graph_client_factory else None
        return {"rows": rows, "errors": {}}

    import neo.web.neo_aggregator as agg
    import neo.web.routes.files as files_mod
    import neo.domain.ms_graph as ms_graph

    def _shared(*a, **kw):  # tripwire: the shared fan-out must not run
        raise AssertionError("files.py shared-token fan-out reached")

    monkeypatch.setattr(files_mod, "unified_files", _shared)
    monkeypatch.setattr(agg, "unified_files", _fake_unified)
    monkeypatch.setattr(agg, "own_drive_token", lambda scope: None)
    monkeypatch.setattr(ms_graph, "client_for",
                        lambda scope: own_gc if scope == ALEX else None)

    # The primary user is configuration, not a code default: pin it.
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    _login(client, app, ALEX)
    r = client.get("/files", headers=JSON)
    assert r.status_code == 200, r.text
    assert r.json()["files"] == rows
    assert seen["gc"] is own_gc
    assert seen["sources"] == {"sharepoint", "onedrive", "notion"}
