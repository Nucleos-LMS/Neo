"""Web app V1 scaffold tests — covers acceptance criteria from the V1
scaffold ticket. Lives next to the slack tests because the web app
imports `neo.core.storage` (component = slack per the ticket header).

We don't drive real OAuth; we stub `app.state.oauth` with a fake that
returns a fixed token. The callback handler is what the criteria care
about (email validation + session set / 403), and that runs unchanged.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

# Authlib is a web-app dependency. If it's absent from this environment,
# skip rather than fail — the test gate documents the install step.
authlib = pytest.importorskip("authlib")  # noqa: F841

from fastapi.testclient import TestClient  # noqa: E402

from neo.core.storage import Store  # noqa: E402


# --- helpers ---------------------------------------------------------------


class _FakeOAuthClient:
    """Stand-in for an Authlib client. Only the bits the callback uses."""

    def __init__(self, userinfo: dict, token_extras: dict | None = None):
        self.userinfo = userinfo
        self.token_extras = token_extras or {}

    async def authorize_access_token(self, request):
        token = {"userinfo": dict(self.userinfo)}
        token.update(self.token_extras)
        return token


class _FakeOAuth:
    """`create_client(name)` returns the same fake regardless of provider."""

    def __init__(self, userinfo: dict, token_extras: dict | None = None):
        self.userinfo = userinfo
        self.token_extras = token_extras

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo, self.token_extras)


@pytest.fixture
def web_env(monkeypatch, tmp_path):
    """Isolate web-app-relevant env so tests can't see prod values.

    Each test gets a private state.db file and a fixed allowlist. Provider
    credentials are stubbed so `provider_configured` returns True and the
    login page renders both buttons.
    """
    db_path = tmp_path / "web-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    return db_path


@pytest.fixture
def web_app(web_env):
    # Import after env is set so `_resolve_store()` picks up our temp DB.
    # We deliberately re-import each call so app.state.store points at the
    # right DB per-test even if other tests created a fresh Store earlier.
    import importlib

    import neo.web.app as web_app_mod
    importlib.reload(web_app_mod)
    return web_app_mod.create_app()


@pytest.fixture
def client(web_app):
    # https base URL so Secure cookies (set by the SessionMiddleware with
    # https_only=True) are sent on follow-up requests by the test client.
    return TestClient(web_app, base_url="https://testserver")


def _install_fake_oauth(
    app, *, email: str, name: str = "Test User",
    token_extras: dict | None = None, userinfo_extras: dict | None = None,
):
    app.state.oauth = _FakeOAuth(
        {"email": email, "name": name, **(userinfo_extras or {})},
        token_extras=token_extras,
    )


# --- tests -----------------------------------------------------------------


def test_login_page_renders(client):
    # "/" now serves the anonymous marketing landing;
    # the sign-in form lives at /login.
    r = client.get("/login")
    assert r.status_code == 200, r.text
    body = r.text
    assert "Continue with Google" in body, "Google button missing"
    assert "Continue with Microsoft 365" in body, "Microsoft 365 button missing"


def test_oauth_google_callback_allowed_email(client, web_app):
    _install_fake_oauth(web_app, email="alex@example.com")
    r = client.get(
        "/auth/google/callback?code=x", follow_redirects=False,
    )
    assert r.status_code == 302, r.text
    # Post-login landing is the React app (the legacy /tasks page is retired).
    assert r.headers["location"] in ("/app/", "/app/tasks", "/tasks")
    # Session cookie set on the client (visible by name we configured).
    assert any(
        c.name == "vulcan_session" for c in client.cookies.jar
    ), "session cookie should be set after allowed callback"


def test_oauth_callback_disallowed_email(client, web_app):
    _install_fake_oauth(web_app, email="stranger@example.com")
    r = client.get(
        "/auth/google/callback?code=x", follow_redirects=False,
    )
    assert r.status_code == 403, r.text
    # Rejected email is shown on the 403 page.
    assert "stranger@example.com" in r.text
    # No session set — the cookie should NOT contain user info. We
    # validate by hitting /tasks and confirming it bounces to /login.
    r2 = client.get("/tasks", follow_redirects=False)
    assert r2.status_code == 302
    assert r2.headers["location"] == "/login"


def test_tasks_route_requires_auth(client):
    r = client.get("/tasks", follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login"


def test_tasks_route_renders_db_rows(client, web_app, web_env):
    # Seed the temp DB with three distinct tasks. We use the live Store
    # API so the schema migration paths actually run (this catches schema
    # drift between the web app's expectations and the Slack surface's writers).
    db_path = web_env
    store = Store(db_path)
    now = int(time.time())
    seeded = []
    for i in range(3):
        n, _ = store.get_or_create_task(
            thread_ts=f"test-thread-{i}",
            session_uuid=f"sess-{i}",
            conversation_id=f"CAtest_{i}",
            local_task_id=f"L{i}",
            user_message=f"draft-{i}: ping Emery about the {i}th thing",
            now=now,
            task_kind="dm_claude",
        )
        store.update_task(n, summary=f"Emery follow-up #{i}", now=now)
        seeded.append(n)

    # Refresh the app's Store handle now that we've written rows; the app
    # opens its own connection on each query, so this is mostly belt-and-
    # braces in case someone wraps it with a long-lived transaction later.
    web_app.state.store = Store(db_path)

    _install_fake_oauth(web_app, email="alex@example.com")
    # Log in via the callback so the session is set the same way it would
    # be in prod (rather than poking request.session directly).
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302

    # LEGACY UI RETIRED: the rows are asserted through the JSON
    # the React app consumes; the HTML page now redirects to /app/tasks.
    r2 = client.get("/tasks", headers={"accept": "application/json"})
    assert r2.status_code == 200, r2.text
    body = r2.text
    for i in range(3):
        assert f"Emery follow-up #{i}" in body, f"summary for row {i} missing"
    assert client.get("/tasks", follow_redirects=False).status_code == 302


def test_prod_mode_without_secret_raises(monkeypatch, tmp_path):
    """VULCAN_ENV=prod with no VULCAN_SESSION_SECRET must refuse to boot.

    A missing secret in prod would silently rotate per restart, invalidating
    every session — and worse, it bypasses operator review of the secret's
    provenance. Refusing to boot is the safe failure mode.
    """
    db_path = tmp_path / "web-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    monkeypatch.setenv("VULCAN_ENV", "prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")

    import importlib
    import neo.web.app as web_app_mod
    importlib.reload(web_app_mod)
    with pytest.raises(RuntimeError, match="VULCAN_SESSION_SECRET"):
        web_app_mod.create_app()


def test_session_cookie_secure_and_samesite_lax(client, web_app):
    """Set-Cookie must carry Secure, HttpOnly, SameSite=Lax, and a
    14-day max-age. Lax (not Strict) is required because Strict drops
    the cookie on cross-site GET navigation including OAuth callbacks
    (Google/Microsoft/Read.AI returning the user to our domain), which
    is exactly what breaks CSRF-state matching on the callback path.
    See neo/web/app.py:72-79 for the same rationale.
    """
    _install_fake_oauth(web_app, email="alex@example.com")
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302

    set_cookie_headers = [
        v for k, v in r.headers.items() if k.lower() == "set-cookie"
    ]
    # httpx flattens duplicate headers into one comma-joined string in .headers
    # so also accept the joined form.
    if not set_cookie_headers:
        joined = r.headers.get("set-cookie", "")
        set_cookie_headers = [joined] if joined else []
    session_cookie = next(
        (h for h in set_cookie_headers if "vulcan_session=" in h),
        None,
    )
    assert session_cookie, f"vulcan_session Set-Cookie missing; got {set_cookie_headers!r}"

    lowered = session_cookie.lower()
    assert "secure" in lowered, f"Secure flag missing: {session_cookie!r}"
    assert "httponly" in lowered, f"HttpOnly flag missing: {session_cookie!r}"
    assert "samesite=lax" in lowered, (
        f"SameSite=Lax missing: {session_cookie!r}"
    )
    assert "max-age=1209600" in lowered, (
        f"max-age=1209600 (14 days) missing: {session_cookie!r}"
    )


_MS_TENANT_GUID = "11111111-2222-3333-4444-555555555555"


def test_microsoft_callback_persists_ms_graph_token(
    client, web_app, monkeypatch, tmp_path,
):
    """Ticket ms-graph-integration (acceptance #1): a successful Microsoft
    OAuth callback must persist access_token + refresh_token to
    ms_graph_token.json so neo.domain.ms_graph.GraphClient can pick them up.

    The persistence is additive — login itself still works the same way
    (302 to /tasks, session cookie set). We isolate the token path under
    tmp_path so the test can't touch the production credentials dir."""
    token_path = tmp_path / "ms_graph_token.json"
    flag_path = tmp_path / "ms_graph_enabled.flag"
    monkeypatch.setenv("MS_GRAPH_TOKEN_PATH", str(token_path))
    monkeypatch.setenv("MS_GRAPH_FLAG_PATH", str(flag_path))
    # A pinned tenant is a GUID, and the id token must carry the matching
    # tid (a missing or foreign tid is refused).
    monkeypatch.setenv("MICROSOFT_TENANT_ID", _MS_TENANT_GUID)
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "client-xyz")

    _install_fake_oauth(
        web_app, email="alex@example.com",
        userinfo_extras={"tid": _MS_TENANT_GUID},
        token_extras={
            "access_token": "at-graph-12345",
            "refresh_token": "rt-graph-67890",
            "expires_in": 3600,
            "scope": "openid offline_access Files.ReadWrite.All",
            "token_type": "Bearer",
        },
    )
    r = client.get(
        "/auth/microsoft/callback?code=x", follow_redirects=False,
    )
    assert r.status_code == 302, r.text
    # Post-login landing is the React app (the legacy /tasks page is retired).
    assert r.headers["location"] in ("/app/", "/app/tasks", "/tasks")

    assert token_path.exists(), (
        "Microsoft callback must persist ms_graph_token.json so the Graph wrapper's "
        "GraphClient can pick it up"
    )
    persisted = json.loads(token_path.read_text())
    assert persisted["access_token"] == "at-graph-12345"
    assert persisted["refresh_token"] == "rt-graph-67890"
    assert persisted["tenant_id"] == _MS_TENANT_GUID
    assert persisted["client_id"] == "client-xyz"
    # expires_at is absolute (issued_at + expires_in) — within a few
    # seconds of "now + 3600" to absorb any test runtime jitter.
    assert abs(persisted["expires_at"] - (int(time.time()) + 3600)) < 30

    # Companion flag file created so the flag-gated GraphClient sees
    # the integration as live.
    assert flag_path.exists()


def test_microsoft_callback_skips_persist_without_refresh_token(
    client, web_app, monkeypatch, tmp_path,
):
    """If the OAuth callback didn't return a refresh_token (offline_access
    wasn't granted), we must NOT persist a half-broken token — the access
    token would die at 1h with no recovery, leaving GraphClient in a
    permanent 401 loop. Log a warning + skip; login itself still succeeds."""
    token_path = tmp_path / "ms_graph_token.json"
    monkeypatch.setenv("MS_GRAPH_TOKEN_PATH", str(token_path))
    monkeypatch.setenv("MS_GRAPH_FLAG_PATH", str(tmp_path / "flag"))
    # Which directory owns the address is test_redteam_rest's subject.
    from neo.web import ms_tenant
    monkeypatch.setattr(ms_tenant, "may_speak_for", lambda tid, email: True)

    _install_fake_oauth(
        web_app, email="alex@example.com",
        token_extras={
            "access_token": "at-only",
            # NO refresh_token — offline_access scope wasn't granted.
            "expires_in": 3600,
            "token_type": "Bearer",
        },
    )
    r = client.get(
        "/auth/microsoft/callback?code=x", follow_redirects=False,
    )
    assert r.status_code == 302
    # Post-login landing is the React app (the legacy /tasks page is retired).
    assert r.headers["location"] in ("/app/", "/app/tasks", "/tasks")
    # No token file written.
    assert not token_path.exists()


def test_google_callback_does_not_persist_ms_graph_token(
    client, web_app, monkeypatch, tmp_path,
):
    """Persistence is Microsoft-specific. A Google callback (with the same
    shape of access_token + refresh_token) must NOT write ms_graph_token.json
    — the Drive identity is provisioned separately."""
    token_path = tmp_path / "ms_graph_token.json"
    monkeypatch.setenv("MS_GRAPH_TOKEN_PATH", str(token_path))
    monkeypatch.setenv("MS_GRAPH_FLAG_PATH", str(tmp_path / "flag"))

    _install_fake_oauth(
        web_app, email="alex@example.com",
        token_extras={
            "access_token": "google-at",
            "refresh_token": "google-rt",
            "expires_in": 3600,
        },
    )
    r = client.get(
        "/auth/google/callback?code=x", follow_redirects=False,
    )
    assert r.status_code == 302
    assert not token_path.exists(), (
        "Google callback must not write the Microsoft Graph token file"
    )


def test_microsoft_scope_includes_graph_permissions():
    """The web app's Microsoft client_kwargs scope must include the Graph
    delegated scope set (Files.ReadWrite.All + offline_access at minimum).
    A login-only scope ('openid email profile') would mint a token Graph
    rejects with InvalidAud — pin so a future "shrink the scopes" change
    doesn't silently break the SharePoint mirror feature."""
    import importlib

    import neo.web.auth as web_auth_mod
    importlib.reload(web_auth_mod)
    assert "Files.ReadWrite.All" in web_auth_mod.MICROSOFT_GRAPH_SCOPES
    assert "offline_access" in web_auth_mod.MICROSOFT_GRAPH_SCOPES
    assert "Sites.ReadWrite.All" in web_auth_mod.MICROSOFT_GRAPH_SCOPES
    assert "Mail.Send" in web_auth_mod.MICROSOFT_GRAPH_SCOPES


def test_logout_clears_session(client, web_app):
    _install_fake_oauth(web_app, email="alex@example.com")
    # First log in so there IS a session to clear.
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302
    assert any(c.name == "vulcan_session" for c in client.cookies.jar)

    r2 = client.post("/logout", follow_redirects=False)
    assert r2.status_code == 302
    assert r2.headers["location"] == "/login"

    # /tasks should now bounce to /login again — the session is gone.
    r3 = client.get("/tasks", follow_redirects=False)
    assert r3.status_code == 302
    assert r3.headers["location"] == "/login"
