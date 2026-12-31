"""Concurrent OAuth starts must not invalidate each other.

Regression: Alex tapped Connect twice while reconnecting
Notion on mobile, finished consent in the FIRST tab, and got
``{"detail":"state mismatch"}``. Every provider route stored its CSRF state
in one last-write-wins session slot, so start #2 destroyed start #1's state.

Covers neo/web/oauth_state.py directly plus the route-level contract on
/auth/notion/{start,callback}.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402

from neo.web import oauth_state  # noqa: E402
from neo.web.tests.press_connect import agree  # noqa: E402


# --- unit: the helper ------------------------------------------------------


def test_concurrent_states_both_stay_valid():
    """THE BUG. Two starts, then the FIRST one comes back — must be accepted."""
    session: dict = {}
    first = oauth_state.issue(session, "notion")
    second = oauth_state.issue(session, "notion")
    assert first != second

    assert oauth_state.consume(session, "notion", first) is True
    # The other in-flight tab is untouched and can still finish.
    assert oauth_state.consume(session, "notion", second) is True


def test_state_is_one_shot():
    """Replay protection: a burned state cannot be re-used. Read.AI's Ory
    tenant revokes every token minted from a re-exchanged code, so a double
    callback hit must be rejected rather than exchanged twice."""
    session: dict = {}
    state = oauth_state.issue(session, "readai")
    assert oauth_state.consume(session, "readai", state) is True
    assert oauth_state.consume(session, "readai", state) is False


def test_unknown_and_empty_states_rejected():
    session: dict = {}
    oauth_state.issue(session, "notion")
    assert oauth_state.consume(session, "notion", "not-the-real-state") is False
    assert oauth_state.consume(session, "notion", None) is False
    assert oauth_state.consume(session, "notion", "") is False


def test_providers_are_isolated():
    """A slack state must never satisfy a notion callback."""
    session: dict = {}
    slack_state = oauth_state.issue(session, "slack")
    oauth_state.issue(session, "notion")
    assert oauth_state.consume(session, "notion", slack_state) is False
    assert oauth_state.consume(session, "slack", slack_state) is True


def test_expired_state_rejected():
    session: dict = {}
    state = oauth_state.issue(session, "notion")
    # Backdate past the TTL rather than sleeping.
    session[oauth_state.SESSION_KEY]["notion"][0][1] = (
        time.time() - oauth_state.TTL_SECONDS - 1
    )
    assert oauth_state.consume(session, "notion", state) is False


def test_ring_is_bounded_and_keeps_newest():
    """A user hammering Connect must not grow the session cookie without
    bound (signed cookies die past ~4KB), and the newest tab is the one
    most likely to be finished, so it is the one kept."""
    session: dict = {}
    states = [
        oauth_state.issue(session, "notion")
        for _ in range(oauth_state.MAX_PER_PROVIDER + 3)
    ]
    ring = session[oauth_state.SESSION_KEY]["notion"]
    assert len(ring) == oauth_state.MAX_PER_PROVIDER
    assert oauth_state.consume(session, "notion", states[-1]) is True
    assert oauth_state.consume(session, "notion", states[0]) is False


def test_mutations_are_visible_to_starlette():
    """Starlette's Session only re-signs the cookie when a TOP-LEVEL key is
    assigned; in-place nested mutation would be silently dropped and the
    state would never survive the redirect."""
    from starlette.datastructures import MutableHeaders  # noqa: F401 (dep check)
    from starlette.middleware.sessions import SessionMiddleware  # noqa: F401

    class _TrackingSession(dict):
        def __init__(self):
            super().__init__()
            self.modified = False

        def __setitem__(self, key, value):
            self.modified = True
            super().__setitem__(key, value)

    session = _TrackingSession()
    state = oauth_state.issue(session, "notion")
    assert session.modified is True, "issue() did not mark the session modified"

    session.modified = False
    oauth_state.consume(session, "notion", state)
    assert session.modified is True, "consume() did not mark the session modified"


def test_has_pending_tracks_inflight_flows():
    """GitHub's installer callback is legitimate with no state at all (the
    user can click Install straight from github.com), so it needs to know
    whether WE minted one."""
    session: dict = {}
    assert oauth_state.has_pending(session, "github") is False
    state = oauth_state.issue(session, "github")
    assert oauth_state.has_pending(session, "github") is True
    oauth_state.consume(session, "github", state)
    assert oauth_state.has_pending(session, "github") is False


# --- route level: /auth/notion/{start,callback} ----------------------------


@pytest.fixture
def vulcan_env(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "web-test.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    client_cfg = tmp_path / "notion_oauth_client.json"
    client_cfg.write_text(json.dumps({
        "client_id": "notion-cid",
        "client_secret": "notion-csec",
        "redirect_uri": "https://web.example/auth/notion/callback",
        "authorization_endpoint": "https://api.notion.com/v1/oauth/authorize",
        "token_endpoint": "https://api.notion.com/v1/oauth/token",
    }))
    monkeypatch.setenv("NOTION_OAUTH_CLIENT_PATH", str(client_cfg))
    monkeypatch.setenv("NOTION_TOKEN_PATH", str(tmp_path / "notion_token.json"))
    monkeypatch.setenv("NOTION_FLAG_PATH", str(tmp_path / "notion_enabled.flag"))
    return tmp_path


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
def vulcan_app(vulcan_env):
    import importlib

    import neo.web.app as vulcan_app_mod
    importlib.reload(vulcan_app_mod)
    return vulcan_app_mod.create_app()


@pytest.fixture
def client(vulcan_app):
    return TestClient(vulcan_app, base_url="https://testserver")


def _login(client, app, email: str = "alex@example.com"):
    app.state.oauth = _FakeOAuth({"email": email, "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text


def _start_notion(client) -> str:
    r = client.get("/auth/notion/start", follow_redirects=False)
    loc = r.headers["location"]
    return dict(p.split("=", 1) for p in loc.split("?", 1)[1].split("&"))["state"]


def test_double_tap_connect_then_finish_first_tab(
    client, vulcan_app, vulcan_env, monkeypatch,
):
    """END-TO-END REGRESSION for the prod failure:

        19:09:44  /auth/notion/start   (flow #1)
        19:10:00  /auth/notion/start   (flow #2)
        19:10:46  /auth/notion/callback?state=<flow #1>  -> 400

    Finishing consent in the first tab must now connect, not 400.
    """
    _login(client, vulcan_app)
    first = _start_notion(client)
    second = _start_notion(client)
    assert first != second

    import neo.web.routes.notion as notion_route
    monkeypatch.setattr(notion_route, "_exchange_code", lambda cfg, code: {
        "access_token": "secret_oauth_at",
        "token_type": "bearer",
        "workspace_name": "Example Corp",
    })

    r = agree(client, f"/auth/notion/callback?code=the-code&state={first}")
    assert r.status_code == 200, r.text
    assert "Notion connected" in r.text
    assert (vulcan_env / "notion_token.json").exists()


def test_callback_replay_is_rejected(client, vulcan_app, monkeypatch):
    """Second hit of the same callback URL must not re-exchange the code."""
    _login(client, vulcan_app)
    state = _start_notion(client)

    calls: list[str] = []

    import neo.web.routes.notion as notion_route

    def fake_exchange(cfg, code):
        calls.append(code)
        return {"access_token": "at", "token_type": "bearer"}

    monkeypatch.setattr(notion_route, "_exchange_code", fake_exchange)

    url = f"/auth/notion/callback?code=c&state={state}"
    assert agree(client, url).status_code == 200
    assert client.get(url, follow_redirects=False).status_code == 400
    assert calls == ["c"], "authorization code was exchanged twice"


def test_spoofed_state_still_rejected(client, vulcan_app):
    """The CSRF contract survives the refactor."""
    _login(client, vulcan_app)
    _start_notion(client)
    r = client.get(
        "/auth/notion/callback?code=abc&state=NOT_THE_REAL_STATE",
        follow_redirects=False,
    )
    assert r.status_code == 400, r.text
