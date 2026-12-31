"""Tests for /auth/salesforce/start + /auth/salesforce/callback.

The web route layer is the only place Alex can mint a Salesforce OAuth
token without dropping a JSON blob into the real credentials dir/
by hand. These tests pin:

  - /auth/salesforce/start redirects unauthenticated users to /login
  - signed-in users get bounced to Salesforce's authorize URL with a CSRF state
  - the state is round-tripped on the callback (mismatch → 400)
  - a successful token exchange persists the token + flag with the canonical
    field names (access_token, refresh_token, instance_url) the wrapper reads
  - a callback with no instance_url is rejected (the wrapper can't work
    without it)
  - a token-exchange failure surfaces inline (5xx HTML, not a stack trace)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

pytest.importorskip("authlib")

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
    client_cfg = tmp_path / "salesforce_oauth_client.json"
    client_cfg.write_text(json.dumps({
        "client_id": "sf-cid",
        "client_secret": "sf-csec",
        "redirect_uri": "https://neo.example/auth/salesforce/callback",
    }))
    monkeypatch.setenv("SALESFORCE_OAUTH_CLIENT_PATH", str(client_cfg))
    monkeypatch.setenv(
        "SALESFORCE_TOKEN_PATH", str(tmp_path / "salesforce_token.json")
    )
    monkeypatch.setenv(
        "SALESFORCE_FLAG_PATH", str(tmp_path / "salesforce_enabled.flag")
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


# --- tests -----------------------------------------------------------------


def test_start_redirects_unauthenticated_to_login(client):
    r = client.get("/auth/salesforce/start", follow_redirects=False)
    assert r.status_code in (302, 307)
    assert r.headers["location"] == "/login"


def test_start_redirects_to_salesforce_authorize_with_state(client, web_app):
    _login(client, web_app)
    r = client.get("/auth/salesforce/start", follow_redirects=False)
    assert r.status_code in (302, 307), r.text
    loc = r.headers["location"]
    assert loc.startswith(
        "https://login.salesforce.com/services/oauth2/authorize"
    ), loc
    assert "client_id=sf-cid" in loc
    assert "response_type=code" in loc
    assert "state=" in loc
    # scope must include api + refresh_token (url-encoded space is + or %20)
    assert "scope=" in loc
    assert "refresh_token" in loc


def test_callback_state_mismatch_rejected(client, web_app):
    _login(client, web_app)
    r = client.get("/auth/salesforce/start", follow_redirects=False)
    assert r.headers["location"].startswith("https://login.salesforce.com")
    r = client.get(
        "/auth/salesforce/callback?code=abc&state=NOT_THE_REAL_STATE",
        follow_redirects=False,
    )
    assert r.status_code == 400, r.text


def test_callback_persists_token_and_flag(
    client, web_app, web_env, monkeypatch,
):
    _login(client, web_app)
    r = client.get("/auth/salesforce/start", follow_redirects=False)
    state = dict(
        p.split("=", 1) for p in r.headers["location"].split("?", 1)[1].split("&")
    )["state"]

    import neo.domain.app_plugins.salesforce.connect as sf_route

    def fake_exchange(cfg, code, verifier):
        assert code == "the-code"
        assert cfg["client_id"] == "sf-cid"
        return {
            "access_token": "00Dxx!AQsecret",
            "refresh_token": "5Aeprefresh",
            "instance_url": "https://exampleco.my.salesforce.com",
            "token_type": "Bearer",
            "id": "https://login.salesforce.com/id/00Dxx/005xx",
            "scope": "api refresh_token id",
        }

    monkeypatch.setattr(sf_route, "_exchange_code", fake_exchange)

    r = agree(client, f"/auth/salesforce/callback?code=the-code&state={state}")
    assert r.status_code == 200, r.text
    assert "Salesforce connected" in r.text
    assert "exampleco.my.salesforce.com" in r.text

    token_path = web_env / "salesforce_token.json"
    flag_path = web_env / "salesforce_enabled.flag"
    assert token_path.exists(), "token file not written"
    assert flag_path.exists(), "enable flag not written"

    persisted = json.loads(token_path.read_text())
    assert persisted["access_token"] == "00Dxx!AQsecret"
    assert persisted["refresh_token"] == "5Aeprefresh"
    assert persisted["instance_url"] == "https://exampleco.my.salesforce.com"
    assert persisted["api_version"] == "v60.0"


def test_callback_rejects_missing_instance_url(
    client, web_app, web_env, monkeypatch,
):
    _login(client, web_app)
    r = client.get("/auth/salesforce/start", follow_redirects=False)
    state = dict(
        p.split("=", 1) for p in r.headers["location"].split("?", 1)[1].split("&")
    )["state"]

    import neo.domain.app_plugins.salesforce.connect as sf_route
    monkeypatch.setattr(sf_route, "_exchange_code", lambda cfg, code, verifier: {
        "access_token": "at",  # no instance_url
    })

    r = agree(client, f"/auth/salesforce/callback?code=c&state={state}")
    assert r.status_code == 400, r.text
    assert "instance_url" in r.text
    # nothing should have been persisted on a rejected exchange
    assert not (web_env / "salesforce_enabled.flag").exists()


def test_callback_token_exchange_failure_surfaces_inline(
    client, web_app, monkeypatch,
):
    _login(client, web_app)
    r = client.get("/auth/salesforce/start", follow_redirects=False)
    state = dict(
        p.split("=", 1) for p in r.headers["location"].split("?", 1)[1].split("&")
    )["state"]

    import neo.domain.app_plugins.salesforce.connect as sf_route

    def boom(cfg, code, verifier):
        raise RuntimeError("token endpoint 400")

    monkeypatch.setattr(sf_route, "_exchange_code", boom)
    r = agree(client, f"/auth/salesforce/callback?code=c&state={state}")
    assert r.status_code == 500, r.text
    assert "Token exchange failed" in r.text


# --- PKCE and a save that fails --------------------------------------------


def _start(client) -> dict[str, str]:
    from urllib.parse import parse_qsl, urlsplit
    r = client.get("/auth/salesforce/start", follow_redirects=False)
    return dict(parse_qsl(urlsplit(r.headers["location"]).query))


def _s256(verifier: str) -> str:
    import base64
    import hashlib
    return base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


class _Resp:
    def __init__(self, body):
        self.body = json.dumps(body).encode()

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False


@pytest.fixture
def token_posts(monkeypatch):
    """Salesforce's token endpoint: every form posted to it."""
    from urllib.parse import parse_qsl

    import neo.domain.app_plugins.salesforce.connect as sf_route
    posts: list[dict] = []

    def fake_urlopen(req, timeout=20):
        posts.append(dict(parse_qsl(req.data.decode())))
        return _Resp({"access_token": "AT-SECRET", "refresh_token": "RT-SECRET",
                      "instance_url": "https://exampleco.my.salesforce.com"})

    monkeypatch.setattr(sf_route.net_reach, "urlopen", fake_urlopen)
    return posts


def _finish(client, state):
    return agree(client, f"/auth/salesforce/callback?code=c&state={state}", asked=False)


def test_the_exchange_proves_the_challenge_sent_at_the_start(
    client, web_app, token_posts,
):
    _login(client, web_app)
    sent = _start(client)
    assert sent["code_challenge_method"] == "S256"
    assert _finish(client, sent["state"]).status_code == 200
    verifier = token_posts[0]["code_verifier"]
    assert 43 <= len(verifier) <= 128
    assert _s256(verifier) == sent["code_challenge"]


def test_each_sign_in_has_its_own_verifier(client, web_app, token_posts):
    _login(client, web_app)
    one, two = _start(client), _start(client)
    assert one["code_challenge"] != two["code_challenge"]
    # the tab opened first is finished last: each keeps its own
    for sent in (two, one):
        assert _finish(client, sent["state"]).status_code == 200
        assert _s256(token_posts[-1]["code_verifier"]) == sent["code_challenge"]


def test_the_verifier_never_reaches_the_browser_or_the_log(
    client, web_app, token_posts, caplog,
):
    import base64
    import logging
    caplog.set_level(logging.DEBUG)
    _login(client, web_app)
    r = client.get("/auth/salesforce/start", follow_redirects=False)
    cookie = r.headers["set-cookie"].split("=", 1)[1].split(".")[0]
    in_cookie = base64.b64decode(cookie + "=" * (-len(cookie) % 4)).decode()
    from urllib.parse import parse_qsl, urlsplit
    sent = dict(parse_qsl(urlsplit(r.headers["location"]).query))
    done = _finish(client, sent["state"])
    verifier = token_posts[0]["code_verifier"]
    for place in (in_cookie, str(r.headers), str(done.headers), done.text, caplog.text):
        assert verifier not in place
    assert sent["state"] in in_cookie       # the cookie was really read


def test_a_replayed_cookie_cannot_use_the_verifier_twice(
    client, web_app, token_posts,
):
    """The state is burned in the cookie, which the browser can send again."""
    _login(client, web_app)
    sent = _start(client)
    before = dict(client.cookies)
    assert _finish(client, sent["state"]).status_code == 200
    client.cookies.clear()
    for k, v in before.items():
        client.cookies.set(k, v)
    assert _finish(client, sent["state"]).status_code == 400
    assert len(token_posts) == 1


def test_another_persons_sign_in_cannot_finish_it(
    client, web_app, web_env, token_posts, monkeypatch,
):
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com,sam@example.com")
    _login(client, web_app)
    sent = _start(client)
    _login(client, web_app, "sam@example.com")
    assert _finish(client, sent["state"]).status_code == 400
    assert token_posts == []
    assert not (web_env / "salesforce_token.json").exists()


def test_a_sign_in_without_its_verifier_is_not_exchanged(
    client, web_app, token_posts, monkeypatch,
):
    from neo.web import oauth_state
    _login(client, web_app)
    sent = _start(client)
    monkeypatch.setattr(oauth_state, "pkce_take", lambda *a, **k: None)
    r = _finish(client, sent["state"])
    assert r.status_code == 400 and "Connect again" in r.text
    assert token_posts == []


@pytest.mark.parametrize("broken", ["token", "flag"])
def test_a_save_that_fails_is_not_reported_as_connected(
    client, web_app, web_env, token_posts, monkeypatch, broken,
):
    from neo.web.routes import tasks
    told = []
    monkeypatch.setattr(tasks, "notify_connection_restored",
                        lambda *a, **k: told.append(k))
    blocked = web_env / "a-file"
    blocked.write_text("")
    monkeypatch.setenv(f"SALESFORCE_{broken.upper()}_PATH", str(blocked / "x"))
    _login(client, web_app)
    r = _finish(client, _start(client)["state"])
    assert r.status_code == 500
    assert "Salesforce connected" not in r.text and "not saved" in r.text
    assert "SECRET" not in r.text and str(web_env) not in r.text
    assert [t for t in told if t.get("slug") == "salesforce"] == []


def test_a_refused_answer_never_shows_its_tokens(client, web_app, monkeypatch):
    import neo.domain.app_plugins.salesforce.connect as sf_route
    for body in ({"access_token": "AT-SECRET", "refresh_token": "RT-SECRET"},
                 {"refresh_token": "RT-SECRET", "error": "invalid_grant"}):
        monkeypatch.setattr(sf_route.net_reach, "urlopen",
                            lambda req, timeout=20, b=body: _Resp(b))
        _login(client, web_app)
        r = _finish(client, _start(client)["state"])
        assert r.status_code == 400 and "SECRET" not in r.text


def test_connecting_waits_for_a_renewal_under_way(
    client, web_app, web_env, token_posts,
):
    """Else the renewal, which began with the old sign-in, writes over it."""
    import threading

    from neo.domain import app_auth
    _login(client, web_app)
    sent = _start(client)
    got = []
    tok = web_env / "salesforce_token.json"
    t = threading.Thread(target=lambda: got.append(_finish(client, sent["state"])))
    with app_auth._SingleFlight(tok, 1):
        t.start()
        t.join(1.0)
        assert t.is_alive() and not tok.exists()
    t.join(20)
    assert got[0].status_code == 200 and tok.exists()
