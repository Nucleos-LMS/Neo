"""Connecting a service from the iPhone and iPad app comes back to the app.

Two cookie jars, as on the device: the app's WebView, and the system sign-in
sheet, which has never signed in to Neo. The services are stand-ins."""
import html
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
from starlette.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.core import connections, integrations_registry as reg  # noqa: E402
from neo.domain import app_auth, org_apps  # noqa: E402
from neo.web.tests.press_connect import agree  # noqa: E402

ADMIN = "alex@example.com"
OTHER = "sam.member@example.com"
HOST = "https://neo.example.test"
GO = {"X-Neo-App-Return": "1"}
STARTS = sorted({i.start_route for i in reg.REGISTRY if i.start_route
                 and i.start_route.startswith("/auth/") and not i.start_route.endswith("/login")})


class _Login:
    def create_client(self, name):
        return self

    def __init__(self, email):
        self.email = email

    async def authorize_access_token(self, request):
        return {"userinfo": {"email": self.email, "name": "x"}}


@pytest.fixture
def app(monkeypatch, tmp_path):
    creds = tmp_path / "creds"
    creds.mkdir()
    monkeypatch.setenv("NEO_CREDS_DIR", str(creds))
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("NEO_OAUTH_STATE_DB", str(tmp_path / "oauth.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", f"{ADMIN},{OTHER}")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setattr(connections, "_primary", lambda: ADMIN)
    client = {"client_id": "id", "client_secret": "s", "app_slug": "stand-in", "slug": "stand-in",
              "app_id": 1, "private_key": "x", "login_url": "https://login.example.com",
              "authorize_url": "https://login.example.com/authorize",
              "authorization_endpoint": "https://login.example.com/authorize",
              "token_endpoint": "https://login.example.com/token",
              "token_url": "https://login.example.com/token",
              "redirect_uri": f"{HOST}/auth/x/callback", "scope": "read",
              "audience": "https://login.example.com"}
    for i in reg.REGISTRY:
        if i.oauth_client_file:
            (creds / i.oauth_client_file).write_text(json.dumps(client))
    from neo.web.app import create_app
    a = create_app()
    # These three read their setup file from a path taken when first imported,
    # which another test file in the same run may have done already.
    from neo.domain.app_plugins.salesforce import connect as salesforce
    from neo.web.routes import github, notion
    for m in (github, notion, salesforce):
        monkeypatch.setattr(m, "CLIENT_CONFIG_PATH", creds / m.CLIENT_CONFIG_PATH.name)
    a.state.creds = creds
    from neo.domain.app_plugins.readai import client as readai_search
    monkeypatch.setattr(readai_search, "register_client", lambda *x, **k: dict(client))
    g = a.state.oauth.create_client("google")
    g.server_metadata = {"_loaded_at": time.time(), "issuer": "https://accounts.example.com",
                         "authorization_endpoint": "https://accounts.example.com/authorize",
                         "token_endpoint": "https://accounts.example.com/token"}
    return a


def _jar(app, email=None):
    c = TestClient(app, base_url=HOST, follow_redirects=False,
                   headers={"user-agent": "Mozilla/5.0 (iPhone) Safari"})
    if email:
        real, app.state.oauth = app.state.oauth, _Login(email)
        try:
            assert c.get("/auth/google/callback?code=x").status_code == 302
        finally:
            app.state.oauth = real
        app.state.store.upsert_user(email, name="x")
        app.state.store.set_user_role(email, "super_admin" if email == ADMIN else "member")
    return c


def _state(url):
    return parse_qs(urlparse(url).query)["state"][0]


def _back(r, who=ADMIN):
    """The path the sheet's answer asks the app to open, after a tap on a page
    that says whose Neo this is."""
    assert r.status_code == 200 and f"<b>{who}</b>" in r.text, r.text
    assert r.headers["cache-control"] == "no-store" and "<script" not in r.text
    links = re.findall(r'href="(neo[^"]+)"', r.text)
    assert len(links) == 1, r.text
    u = urlparse(html.unescape(links[0]))
    assert re.fullmatch(r"neo-[0-9a-f]{40}", u.scheme), links   # never one an app can have claimed
    assert (u.netloc, u.path) == ("auth", "/complete"), links
    q = parse_qs(u.query)
    assert q["iss"] == [HOST] and "code" not in q
    return q["return"][0]


def _plain(back):
    """That path without the yes the button adds (connect_confirm.py)."""
    return re.sub(r"&neo_yes=[A-Za-z0-9_-]{32}$", "", back)


@pytest.mark.parametrize("start", STARTS)
def test_every_shipped_sign_in_comes_back_to_the_app(app, start):
    web, sheet = _jar(app, ADMIN), _jar(app)
    r = web.get(start, headers=GO)
    assert r.status_code == 200, r.text
    service = urlparse(r.json()["url"])
    assert service.scheme == "https" and service.netloc != urlparse(HOST).netloc, service
    where = f"/auth/{start.split('/')[2]}/callback?code=C&state={_state(service.geturl())}"
    assert _plain(_back(sheet.get(where))) == where


ACME = {"slug": "acme_desk", "kind": "oauth", "display_name": "Acme Desk", "identity_mode": "personal",
        "oauth": {"authorize_url": "https://acme.example.com/authorize",
                  "token_url": "https://acme.example.com/token", "scopes": ["read"]}}


@pytest.fixture
def acme(app, monkeypatch):
    org_apps.add_app(dict(ACME), created_by=ADMIN)
    (app.state.creds / reg.get_integration("acme_desk", viewer=ADMIN).oauth_client_file).write_text(
        json.dumps({"client_id": "i", "client_secret": "s",
                    "redirect_uri": f"{HOST}/auth/acme_desk/callback"}))
    calls = []
    monkeypatch.setattr(app_auth, "exchange_code",
                        lambda *a, **k: calls.append(a) or {"access_token": "stand-in"})
    return calls


def _begin(web):
    r = web.get("/auth/acme_desk/start", headers=GO)
    assert r.status_code == 200, r.text
    return f"/auth/acme_desk/callback?code=C&state={_state(r.json()['url'])}"


def test_an_added_app_connects_all_the_way(app, acme):
    web, sheet = _jar(app, ADMIN), _jar(app)
    where = _begin(web)
    back = _back(sheet.get(where))
    assert acme == []                      # nothing is exchanged for the sheet
    done = web.get(back)
    assert done.status_code == 200 and 'data-ok="1"' in done.text, done.text
    assert len(acme) == 1
    assert web.get(back).status_code == 400  # one use


def test_the_answer_goes_to_the_scheme_this_start_was_given(app, acme):
    web = _jar(app, ADMIN)
    seen = set()
    for _ in range(2):
        begun = web.get("/auth/acme_desk/start", headers=GO).json()
        r = _jar(app).get(f"/auth/acme_desk/callback?code=C&state={_state(begun['url'])}")
        assert f'href="{begun["callback_scheme"]}://auth/complete?' in r.text
        seen.add(begun["callback_scheme"])
    assert len(seen) == 2


def test_other_systems_are_never_given_the_address(app, acme):
    sheet = _jar(app)
    sheet.headers["user-agent"] = "Mozilla/5.0 (Windows NT 10.0) Chrome"
    r = sheet.get(_begin(_jar(app, ADMIN)))
    assert r.status_code == 400 and "://auth" not in r.text


def test_a_refusal_at_the_service_comes_back_too(app, acme):
    web, sheet = _jar(app, ADMIN), _jar(app)
    where = _begin(web).replace("code=C", "error=access_denied")
    r = web.get(_back(sheet.get(where)))
    assert 'data-ok="0"' in r.text and "access_denied" in r.text


def test_an_answer_to_someone_elses_sign_in_connects_nothing(app, acme):
    """The link of one person's sign-in, finished by another: their app gets the
    address and refuses it, because their session never made that state."""
    first, second, sheet = _jar(app, ADMIN), _jar(app, OTHER), _jar(app)
    r = second.get(_back(sheet.get(_begin(first))))
    assert r.status_code >= 400 and acme == []


def test_only_a_sign_in_started_in_the_app_goes_to_it(app, acme):
    web, sheet = _jar(app, ADMIN), _jar(app)
    r = web.get("/auth/acme_desk/start")     # an ordinary browser
    assert r.status_code == 307
    s = _state(r.headers["location"])
    assert sheet.get(f"/auth/acme_desk/callback?code=C&state={s}").status_code == 401
    assert sheet.get("/auth/acme_desk/callback?code=C&state=made-up").status_code == 401
    # and in that browser it finishes where it began
    assert 'data-ok="1"' in agree(web, f"/auth/acme_desk/callback?code=C&state={s}").text


def test_the_note_works_once(app, acme):
    web, sheet = _jar(app, ADMIN), _jar(app)
    where = _begin(web)
    _back(sheet.get(where))
    assert sheet.get(where).status_code == 401


def test_a_page_with_something_to_say_is_passed_on(app, acme):
    r = _jar(app).get("/auth/acme_desk/start", headers=GO)     # signed out
    assert r.json() == {"url": "/login"}
    r = _jar(app, ADMIN).get("/auth/no_such_app/start", headers=GO)
    assert r.status_code == 404 and "json" not in r.headers["content-type"]


def test_a_sign_in_to_neo_itself_is_never_handed_over(app):
    """Otherwise a stranger's login link, finished by you in any browser, would
    leave this server as an address another app on the device can catch."""
    for web in (_jar(app), _jar(app, OTHER)):       # signed out, and signed in
        r = web.get("/auth/google/login", headers=GO)
        assert r.status_code == 200, r.text
        s = _state(r.json()["url"])
        sheet = _jar(app)
        app.state.oauth, real = _Login(ADMIN), app.state.oauth
        app.state.oauth.cache = real.cache
        try:
            r = sheet.get(f"/auth/google/callback?code=C&state={s}")
        finally:
            app.state.oauth = real
        assert "://auth/complete" not in r.text + r.headers.get("location", "")


def test_the_page_escapes_what_it_shows(app, acme):
    web, sheet = _jar(app, ADMIN), _jar(app)
    r = sheet.get(_begin(web) + "&x=%22%3E%3Cscript%3E")
    assert "<script" not in r.text and _plain(_back(r)).endswith("%22%3E%3Cscript%3E")


# --- an app that is signed for an https address ----------------------

SIGNED_FOR = "https://signed.example.com/neo-app/return"
SIGNED = {**GO, "X-Neo-App-Return-To": SIGNED_FOR}


@pytest.fixture(autouse=True)
def _this_server_knows_the_signed_app(monkeypatch):
    monkeypatch.setenv("NEO_APP_RETURN_ADDRESS", SIGNED_FOR)


def test_a_signed_app_is_answered_at_its_own_address(app, acme):
    web, sheet = _jar(app, ADMIN), _jar(app)
    got = web.get("/auth/acme_desk/start", headers=SIGNED).json()
    assert got["callback_url"] == SIGNED_FOR and "callback_scheme" not in got
    path = f"/auth/acme_desk/callback?code=C&state={_state(got['url'])}"
    r = sheet.get(path)
    assert "signed.example.com" in r.text and 'href="neo' not in r.text and not acme
    link = html.unescape(re.findall(r'href="(https:[^"]+)"', r.text)[0])
    base, _, said = link.partition("#")
    said = parse_qs(said)
    assert base == SIGNED_FOR and set(said) == {"return", "iss"} and said["iss"] == [HOST]
    assert _plain(said["return"][0]) == path
    assert web.get(said["return"][0]).status_code == 200 and len(acme) == 1


def test_a_strict_server_starts_nothing_for_other_apps(app, acme, monkeypatch):
    web, sheet = _jar(app, ADMIN), _jar(app)
    before = _begin(web)
    monkeypatch.setenv("NEO_APP_RETURN", "https")
    for head in (GO, {**GO, "X-Neo-App-Return-To": "https://evil.test/neo-app/return"}):
        r = web.get("/auth/acme_desk/start", headers=head)
        assert r.status_code == 409 and r.json() == {"error": "app_too_old"}
    assert web.get("/auth/acme_desk/start", headers=SIGNED).status_code == 200
    # one begun before the switch is not handed over after it
    r = sheet.get(before)
    assert r.status_code == 400 and "neo-" not in r.text
    # and an ordinary browser is not concerned
    assert web.get("/auth/acme_desk/start").status_code in (302, 303, 307)
