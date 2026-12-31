"""Tests for /auth/github/start + /auth/github/callback and the
neo/domain/github_app.py token broker.

The GitHub connection uses the GitHub App INSTALLATION flow (not an
OAuth code exchange): /start bounces to github.com/apps/<slug>/
installations/new with a CSRF state, GitHub's own UI handles the
account + repo picking, and the callback receives an installation_id
which we verify against OUR app via a JWT-authenticated API call
before persisting. These tests pin:

  - /auth/github/start redirects unauthenticated users to /login
  - signed-in users get bounced to GitHub's install URL with a state
  - the state round-trips on the callback (mismatch → 400)
  - a verified callback persists installation metadata + enable flag
  - the broker is flag-gated (GithubDisabled) and serves cached tokens
    without re-minting until they near expiry
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

pytest.importorskip("authlib")
pytest.importorskip("jwt")

from fastapi.testclient import TestClient  # noqa: E402
from neo.web.tests.press_connect import agree  # noqa: E402


# --- helpers ---------------------------------------------------------------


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
def web_env(monkeypatch, tmp_path):
    db_path = tmp_path / "web-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    # Steer github route + broker persistence to a temp dir so tests never
    # touch the real credentials dir or the real private key.
    client_cfg = tmp_path / "github_app_client.json"
    client_cfg.write_text(json.dumps({
        "app_id": "999999",
        "client_id": "Iv23test",
        "app_slug": "example-app",
        "private_key_path": str(tmp_path / "fake-key.pem"),
    }))
    (tmp_path / "fake-key.pem").write_text("not-a-real-key")
    monkeypatch.setenv("GITHUB_APP_CLIENT_PATH", str(client_cfg))
    monkeypatch.setenv(
        "GITHUB_APP_INSTALLATION_PATH", str(tmp_path / "github_app_installation.json")
    )
    monkeypatch.setenv("GITHUB_FLAG_PATH", str(tmp_path / "github_enabled.flag"))
    monkeypatch.setenv(
        "GITHUB_TOKEN_CACHE_PATH", str(tmp_path / "github_installation_token.json")
    )
    return tmp_path


@pytest.fixture
def web_app(web_env):
    import importlib

    import neo.web.app as web_app_mod
    importlib.reload(web_app_mod)
    return web_app_mod.create_app()


@pytest.fixture
def client(web_app):
    return TestClient(web_app, base_url="https://testserver")


def _login(client, app, email: str = "alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    store = getattr(app.state.store, "_base", app.state.store)
    store.upsert_user(email)
    store.set_user_role(email, "super_admin")     # the connection is the whole organization's


_FAKE_INSTALLATION = {
    "id": 12345678,
    "account": {"login": "example-org", "type": "Organization"},
    "repository_selection": "selected",
    "permissions": {"contents": "read", "metadata": "read"},
    "app_slug": "example-app",
}


# --- route tests -------------------------------------------------------------


def test_start_redirects_unauthenticated_to_login(client):
    r = client.get("/auth/github/start", follow_redirects=False)
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/login"


def test_start_redirects_to_github_install_with_state(client, web_app):
    """Signed-in user → github.com/apps/<slug>/installations/new?state=..."""
    _login(client, web_app)
    r = client.get("/auth/github/start", follow_redirects=False)
    assert r.status_code in (302, 307), r.text
    loc = r.headers["location"]
    assert loc.startswith(
        "https://github.com/apps/example-app/installations/new"
    ), loc
    assert "state=" in loc


def test_callback_state_mismatch_rejected(client, web_app):
    """When WE minted a state, a forged callback must 400."""
    _login(client, web_app)
    r = client.get("/auth/github/start", follow_redirects=False)
    assert r.headers["location"].startswith("https://github.com/apps/")
    r = client.get(
        "/auth/github/callback?installation_id=1&setup_action=install"
        "&state=NOT_THE_REAL_STATE",
        follow_redirects=False,
    )
    assert r.status_code == 400, r.text


def test_callback_missing_installation_id_rejected(client, web_app):
    _login(client, web_app)
    r = client.get("/auth/github/callback", follow_redirects=False)
    assert r.status_code == 400, r.text


def test_callback_persists_installation_and_flag(
    client, web_app, web_env, monkeypatch
):
    """A verified callback writes installation metadata + the enable flag
    that gates the GitHub broker."""
    _login(client, web_app)

    r = client.get("/auth/github/start", follow_redirects=False)
    loc = r.headers["location"]
    state = dict(p.split("=", 1) for p in loc.split("?", 1)[1].split("&"))["state"]

    import neo.web.routes.github as github_route

    def fake_fetch(cfg, installation_id):
        assert installation_id == "12345678"
        assert cfg["client_id"] == "Iv23test"
        return dict(_FAKE_INSTALLATION)

    monkeypatch.setattr(github_route, "_fetch_installation", fake_fetch)

    r = agree(
        client,
        f"/auth/github/callback?installation_id=12345678"
        f"&setup_action=install&state={state}",
    )
    assert r.status_code == 200, r.text
    assert "GitHub connected" in r.text
    assert "example-org" in r.text

    inst_path = web_env / "github_app_installation.json"
    flag_path = web_env / "github_enabled.flag"
    assert inst_path.exists(), "installation file not written"
    assert flag_path.exists(), "enable flag not written"

    persisted = json.loads(inst_path.read_text())
    assert persisted["installation_id"] == 12345678
    assert persisted["account"] == "example-org"
    assert persisted["repository_selection"] == "selected"


def test_callback_verification_failure_surfaces_500(
    client, web_app, web_env, monkeypatch
):
    """If GitHub rejects the installation lookup (forged id, network),
    nothing is persisted and the error surfaces inline."""
    _login(client, web_app)
    r = client.get("/auth/github/start", follow_redirects=False)
    state = dict(
        p.split("=", 1)
        for p in r.headers["location"].split("?", 1)[1].split("&")
    )["state"]

    import neo.web.routes.github as github_route

    def fake_fetch(cfg, installation_id):
        raise RuntimeError("404 from api.github.com")

    monkeypatch.setattr(github_route, "_fetch_installation", fake_fetch)

    r = agree(
        client,
        f"/auth/github/callback?installation_id=666&state={state}",
    )
    assert r.status_code == 500, r.text
    assert not (web_env / "github_app_installation.json").exists()
    assert not (web_env / "github_enabled.flag").exists()


# --- broker tests ------------------------------------------------------------


@pytest.fixture
def broker_env(monkeypatch, tmp_path):
    """Isolated broker config: client + installation + flag all in tmp."""
    client_cfg = tmp_path / "github_app_client.json"
    client_cfg.write_text(json.dumps({
        "app_id": "999999",
        "client_id": "Iv23test",
        "app_slug": "example-app",
        "private_key_path": str(tmp_path / "fake-key.pem"),
    }))
    (tmp_path / "fake-key.pem").write_text("not-a-real-key")
    (tmp_path / "github_app_installation.json").write_text(json.dumps({
        "installation_id": 12345678,
        "account": "example-org",
    }))
    monkeypatch.setenv("GITHUB_APP_CLIENT_PATH", str(client_cfg))
    monkeypatch.setenv(
        "GITHUB_APP_INSTALLATION_PATH",
        str(tmp_path / "github_app_installation.json"),
    )
    monkeypatch.setenv("GITHUB_FLAG_PATH", str(tmp_path / "github_enabled.flag"))
    monkeypatch.setenv(
        "GITHUB_TOKEN_CACHE_PATH", str(tmp_path / "token_cache.json")
    )
    return tmp_path


def test_broker_raises_when_flag_missing(broker_env):
    from neo.domain.github_app import GithubDisabled, get_token

    with pytest.raises(GithubDisabled):
        get_token()


def test_broker_serves_fresh_cached_token_without_minting(broker_env, monkeypatch):
    """A cached token with >5 min left is returned as-is — no JWT, no
    network."""
    from neo.domain import github_app

    (broker_env / "github_enabled.flag").touch()
    (broker_env / "token_cache.json").write_text(json.dumps({
        "token": "ghs_cached",
        "expires_at_epoch": time.time() + 1800,
        "installation_id": 12345678,
    }))

    def explode(*a, **kw):  # pragma: no cover - failure path
        raise AssertionError("should not mint a JWT for a fresh cache")

    monkeypatch.setattr(github_app, "mint_app_jwt", explode)
    assert github_app.get_token() == "ghs_cached"


def test_broker_remints_when_cache_near_expiry(broker_env, monkeypatch):
    """A cached token with <5 min left triggers a fresh mint + cache write."""
    from neo.domain import github_app

    (broker_env / "github_enabled.flag").touch()
    (broker_env / "token_cache.json").write_text(json.dumps({
        "token": "ghs_stale",
        "expires_at_epoch": time.time() + 60,
        "installation_id": 12345678,
    }))

    monkeypatch.setattr(github_app, "mint_app_jwt", lambda cfg=None: "fake.jwt")

    def fake_api(path, *, auth, method="GET", body=None):
        assert path == "/app/installations/12345678/access_tokens"
        assert auth == "fake.jwt"
        assert method == "POST"
        return {"token": "ghs_fresh", "expires_at": "2099-01-01T00:00:00Z"}

    monkeypatch.setattr(github_app, "_api", fake_api)

    assert github_app.get_token() == "ghs_fresh"
    cached = json.loads((broker_env / "token_cache.json").read_text())
    assert cached["token"] == "ghs_fresh"
    assert cached["expires_at_epoch"] > time.time() + 3600


def test_broker_git_remote_url_embeds_token(broker_env, monkeypatch):
    from neo.domain import github_app

    (broker_env / "github_enabled.flag").touch()
    (broker_env / "token_cache.json").write_text(json.dumps({
        "token": "ghs_cached",
        "expires_at_epoch": time.time() + 1800,
        "installation_id": 12345678,
    }))
    url = github_app.git_remote_url("example-org/example-repo")
    assert url == "https://x-access-token:ghs_cached@github.com/example-org/example-repo.git"


@pytest.mark.parametrize("path", [
    "/auth/github/start", "/auth/github/callback?installation_id=1&state=x",
    "/connections/github/callback?installation_id=1&state=x"])
def test_only_a_super_admin_changes_the_shared_connection(client, web_app, monkeypatch, web_env, path):
    """There is one installation for everybody: a member must not replace it."""
    import neo.web.routes.github as gh
    monkeypatch.setattr(gh, "_fetch_installation", lambda *a: dict(_FAKE_INSTALLATION))
    monkeypatch.setattr(gh.oauth_state, "consume", lambda *a: True)
    _login(client, web_app)
    base = getattr(web_app.state.store, "_base", web_app.state.store)
    for role in ("member", "admin"):
        base.set_user_role("alex@example.com", role)
        r = client.get(path, follow_redirects=False)
        assert r.status_code == 403, (role, r.text)
    assert not (web_env / "github_app_installation.json").exists()
