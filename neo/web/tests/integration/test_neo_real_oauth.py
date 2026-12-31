"""Layer 2 — the Neo web app against the real Google OIDC provider.

Three escalating levels of "real", each skipping when its credential is
absent:

  1. test_google_oidc_discovery_reachable — fetches Google's live OIDC
     discovery document (real HTTP, no creds). This is the document
     Authlib loads on every authorize_redirect; if it's unreachable or
     its shape changed, Neo's login is dead. Network-only.

  2. test_authorize_redirect_hits_real_google — with real GOOGLE_CLIENT_ID
     /SECRET, drives GET /auth/google/login through the real app and
     asserts it 302s to accounts.google.com carrying our client_id +
     openid scope. Exercises Authlib's real discovery + redirect build.

  3. test_real_google_token_exchange_end_to_end — with a provisioned test
     account (VULCAN_TEST_GOOGLE_REFRESH_TOKEN + VULCAN_TEST_GOOGLE_EMAIL),
     performs a REAL token exchange at oauth2.googleapis.com, a REAL
     userinfo lookup, then drives the full callback → session → /tasks
     render with a seeded task card, asserting the secure-cookie flags.
     The Google identity is real; only the browser redirect/state step
     (which can't be scripted headlessly) is supplied synthetically.

See bugs/test-framework-production-grade.md J5 (Neo web UI journey).
"""
from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import _util  # noqa: E402

pytest.importorskip("authlib")
pytest.importorskip("starlette")
from fastapi.testclient import TestClient  # noqa: E402

# Make the repo root importable so `import neo.web...` + neo.core.storage work.
if str(_util.REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_util.REPO_ROOT))

GOOGLE_DISCOVERY = "https://accounts.google.com/.well-known/openid-configuration"


# --------------------------------------------------------------------------- #
# Fixtures                                                                     #
# --------------------------------------------------------------------------- #

def _build_app(monkeypatch, tmp_path, *, allowed_email: str):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "web-it.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", allowed_email)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "integration-test-secret")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", _util.real_value("GOOGLE_CLIENT_ID"))
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", _util.real_value("GOOGLE_CLIENT_SECRET"))

    import importlib
    import neo.web.app as vulcan_app_mod
    importlib.reload(vulcan_app_mod)
    return vulcan_app_mod.create_app()


# --------------------------------------------------------------------------- #
# 1. Discovery document — network only                                        #
# --------------------------------------------------------------------------- #

def test_google_oidc_discovery_reachable():
    try:
        with urllib.request.urlopen(GOOGLE_DISCOVERY, timeout=10) as r:
            doc = json.loads(r.read())
    except Exception as e:
        pytest.skip(f"Google OIDC discovery unreachable (no network?): {e}")

    for key in ("authorization_endpoint", "token_endpoint", "jwks_uri", "issuer"):
        assert doc.get(key), f"discovery doc missing {key!r}: {sorted(doc)[:10]}"
    assert "accounts.google.com" in doc["issuer"]


# --------------------------------------------------------------------------- #
# 2. authorize_redirect against the real provider                             #
# --------------------------------------------------------------------------- #

def test_authorize_redirect_hits_real_google(monkeypatch, tmp_path):
    client_id = _util.require("GOOGLE_CLIENT_ID")
    _util.require("GOOGLE_CLIENT_SECRET")

    app = _build_app(monkeypatch, tmp_path, allowed_email="alex@example.com")
    client = TestClient(app, base_url="https://testserver")

    r = client.get("/auth/google/login", follow_redirects=False)
    assert r.status_code in (302, 307), f"expected redirect, got {r.status_code}: {r.text[:200]}"
    location = r.headers["location"]
    assert location.startswith("https://accounts.google.com/"), location
    qs = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
    assert qs.get("client_id") == [client_id], "redirect carried wrong/no client_id"
    assert "openid" in (qs.get("scope", [""])[0]), f"openid scope missing: {qs.get('scope')}"
    assert qs.get("response_type") == ["code"]


# --------------------------------------------------------------------------- #
# 3. Real token exchange + end-to-end authenticated session                   #
# --------------------------------------------------------------------------- #

class _RealTokenOAuthClient:
    """Authlib-client stand-in whose authorize_access_token returns the
    REAL userinfo we just fetched from Google. Only the redirect/state
    plumbing is bypassed (it can't run headlessly); the identity, token,
    and email are all genuinely Google-issued."""

    def __init__(self, userinfo: dict):
        self._userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self._userinfo)}


class _RealOAuth:
    def __init__(self, userinfo: dict):
        self._userinfo = userinfo

    def create_client(self, name: str):
        return _RealTokenOAuthClient(self._userinfo)


def _exchange_refresh_token(client_id: str, client_secret: str, refresh_token: str) -> dict:
    """Real token exchange at Google's token endpoint."""
    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode()
    req = urllib.request.Request(
        "https://oauth2.googleapis.com/token", data=data, method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def _fetch_userinfo(access_token: str) -> dict:
    """Real userinfo lookup with the freshly minted access token."""
    req = urllib.request.Request(
        "https://openidconnect.googleapis.com/v1/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def test_real_google_token_exchange_end_to_end(monkeypatch, tmp_path):
    client_id = _util.require("GOOGLE_CLIENT_ID")
    client_secret = _util.require("GOOGLE_CLIENT_SECRET")
    refresh_token = _util.require("VULCAN_TEST_GOOGLE_REFRESH_TOKEN")
    expected_email = _util.require("VULCAN_TEST_GOOGLE_EMAIL").strip().lower()

    # --- real Google round-trip ------------------------------------------
    token = _exchange_refresh_token(client_id, client_secret, refresh_token)
    assert token.get("access_token"), f"no access_token from Google: {token}"
    userinfo = _fetch_userinfo(token["access_token"])
    real_email = (userinfo.get("email") or "").strip().lower()
    assert real_email == expected_email, (
        f"Google returned email {real_email!r}, expected the test account "
        f"{expected_email!r}"
    )

    # --- drive the real app with the real identity -----------------------
    from neo.core.storage import Store  # noqa: E402

    app = _build_app(monkeypatch, tmp_path, allowed_email=real_email)

    # Seed a task so the authenticated /tasks page renders a real card.
    store = Store(Path(tmp_path / "web-it.db"))
    now = int(time.time())
    n, _ = store.get_or_create_task(
        thread_ts="echo-it-thread",
        session_uuid="echo-it-sess",
        conversation_id="CAecho_it",
        local_task_id="L0",
        user_message="echo integration test task",
        now=now,
        task_kind="dm_claude",
    )
    store.update_task(n, summary="Neo OAuth integration card", now=now)
    app.state.store = Store(Path(tmp_path / "web-it.db"))
    app.state.oauth = _RealOAuth(userinfo)

    client = TestClient(app, base_url="https://testserver")

    cb = client.get("/auth/google/callback?code=real", follow_redirects=False)
    assert cb.status_code == 302, f"callback did not set session: {cb.text[:300]}"
    assert cb.headers["location"] == "/tasks"

    # Secure-cookie flags (the app-level half of J5's security headers).
    set_cookie = next(
        (v for k, v in cb.headers.items() if k.lower() == "set-cookie"
         and "vulcan_session=" in v),
        cb.headers.get("set-cookie", ""),
    )
    low = set_cookie.lower()
    assert "secure" in low and "httponly" in low and "samesite=strict" in low, (
        f"session cookie missing security flags: {set_cookie!r}"
    )

    tasks = client.get("/tasks")
    assert tasks.status_code == 200, tasks.text[:300]
    assert f"#{n}" in tasks.text, "seeded task number not rendered on /tasks"
    assert "Neo OAuth integration card" in tasks.text, "seeded summary not rendered"
