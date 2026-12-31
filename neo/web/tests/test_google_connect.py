"""Secondary-identity Google connect flow (an account-pinned personal link).

Covers the pieces that must not regress:
  - the /auth/google/connect/{slug} route is mounted and auth-gated
  - the persist helper writes to the row's OWN credential file (not the
    login-user namespace) with a refreshable creds shape, and flips the flag
  - the wrong-account guard refuses to clobber the slot
"""
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from starlette.testclient import TestClient  # noqa: E402

from neo.web.app import create_app  # noqa: E402
from neo.web.routes import auth as auth_routes  # noqa: E402

from . import _secondary_identity as ex  # noqa: E402


def test_connect_route_is_mounted():
    app = create_app()
    from .route_paths import mounted_paths

    paths = mounted_paths(app)
    assert "/auth/google/connect/{slug}" in paths


def test_connect_start_requires_auth():
    c = TestClient(create_app())
    # No session cookie → bounce to /login, do NOT start an OAuth redirect.
    r = c.get(f"/auth/google/connect/{ex.SLUG}",
              follow_redirects=False)
    assert r.status_code == 302
    assert r.headers["location"] == "/login"


def test_persist_writes_to_row_file_and_flag(tmp_path, monkeypatch):
    creds = tmp_path / "credentials"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "web-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "web-client-secret")
    ex.install(monkeypatch, auth_routes)

    token = {
        "access_token": "at-123",
        "refresh_token": "rt-456",
        "scope": "openid https://www.googleapis.com/auth/calendar.events",
        "token_type": "Bearer",
        "expires_in": 3600,
    }
    target = auth_routes._persist_google_connect_token(
        ex.SLUG, token, ex.ACCOUNT,
    )

    assert target == creds / ex.TOKEN_FILE
    blob = json.loads(target.read_text())
    assert blob["access_token"] == "at-123"
    assert blob["refresh_token"] == "rt-456"
    # refreshable shape: carries the web client that minted it + token_uri
    assert blob["client_id"] == "web-client-id"
    assert blob["client_secret"] == "web-client-secret"
    assert blob["token_uri"] == "https://oauth2.googleapis.com/token"
    assert blob["account"] == ex.ACCOUNT
    # calendar scope survived
    assert "calendar.events" in blob["scope"]
    # enable-flag flipped on so the flag-gated wrapper sees it live
    assert (creds / ex.FLAG_FILE).exists()


def test_wrong_account_guard_does_not_clobber(tmp_path, monkeypatch):
    """A stray work-account consent must not overwrite the personal slot."""
    import asyncio
    from types import SimpleNamespace

    creds = tmp_path / "credentials"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    ex.install(monkeypatch, auth_routes)
    # Pre-seed the real personal token so we can prove it's untouched.
    slot = creds / ex.TOKEN_FILE
    slot.write_text(json.dumps({"access_token": "ORIGINAL", "refresh_token": "r"}))

    session = {"user": {"email": "alex@example.com"}}
    request = SimpleNamespace(scope={"neo.connect_confirmed": True}, session=session)
    token = {
        "userinfo": {"email": "alex@example.com"},   # WRONG account
        "refresh_token": "rt",
        "access_token": "at",
    }

    resp = asyncio.run(
        auth_routes._handle_google_connect(
            request, {"slug": ex.SLUG}, token,
        )
    )
    # in-flow error page (no more bounce to the legacy
    # /integrations dashboard) — and the CRITICAL part: slot untouched.
    assert resp.status_code == 400
    assert b"Connection didn't finish" in resp.body
    assert json.loads(slot.read_text())["access_token"] == "ORIGINAL"
