"""Read.AI's sign-in is an MCP one, and MCP clients MUST use PKCE."""
import base64
import hashlib
import io
import json
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from neo.core import connections
from neo.domain.app_plugins.readai import connect as readai


@pytest.fixture
def site(tmp_path, monkeypatch):
    client = tmp_path / "readai_oauth_client.json"
    client.write_text(json.dumps({
        "client_id": "cid", "client_secret": "csec", "registered_via": "dcr",
        "redirect_uri": "https://neo.example/auth/readai/callback",
        "scope": "openid", "audience": "https://api.read.ai/",
        "authorization_endpoint": "https://authn.read.ai/oauth2/auth",
        "token_endpoint": "https://authn.read.ai/oauth2/token"}))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setattr(readai, "CLIENT_CONFIG_PATH", client)
    monkeypatch.setattr(readai, "TOKEN_OUT_PATH", tmp_path / "readai_token.json")
    monkeypatch.setattr(readai, "_grant_service_read", lambda *p: None)
    monkeypatch.setattr(connections, "token_path", lambda *a: tmp_path / "readai_token.json")
    monkeypatch.setattr(connections, "flag_path", lambda *a: tmp_path / "readai.flag")
    posts = []

    def fake_urlopen(req, timeout=20):
        posts.append(parse_qs(req.data.decode()))
        return io.BytesIO(json.dumps({"access_token": "AT", "refresh_token": "RT"}).encode())

    monkeypatch.setattr(readai.net_reach, "urlopen", fake_urlopen)
    app = FastAPI()
    from neo.core.storage import Store
    app.state.store = Store(tmp_path / "state.db")   # who may connect is looked up here
    app.include_router(readai.router)

    @app.get("/be/{who}")
    def be(who: str, request: readai.Request):
        request.session["user"] = {"email": f"{who}@example.com"}

    app.add_middleware(SessionMiddleware, secret_key="test-only")
    browser = TestClient(app, base_url="https://testserver")
    browser.get("/be/alex")
    return browser, posts


def _start(browser):
    r = browser.get("/auth/readai/start", follow_redirects=False)
    return {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}


def test_the_exchange_proves_the_challenge(site):
    browser, posts = site
    sent = _start(browser)
    assert sent["code_challenge_method"] == "S256"
    r = browser.get(f"/auth/readai/callback?code=c&state={sent['state']}")
    assert r.status_code == 200, r.text
    verifier = posts[0]["code_verifier"][0]
    digest = hashlib.sha256(verifier.encode()).digest()
    assert base64.urlsafe_b64encode(digest).decode().rstrip("=") == sent["code_challenge"]


def test_a_replay_or_another_person_cannot_finish_it(site):
    browser, posts = site
    sent = _start(browser)
    before = dict(browser.cookies)
    browser.get("/be/sam")
    url = f"/auth/readai/callback?code=c&state={sent['state']}"
    assert browser.get(url).status_code == 400
    browser.cookies.clear()
    browser.cookies.update(before)
    assert posts == []
    # The other person's try burned nothing, so the one who began it finishes,
    # once. The same cookies and the same address again get nothing.
    assert browser.get(url).status_code == 200
    browser.cookies.clear()
    browser.cookies.update(before)
    assert browser.get(url).status_code == 400
    assert len(posts) == 1
