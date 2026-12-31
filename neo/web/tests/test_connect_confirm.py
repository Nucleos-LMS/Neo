"""A new connection is stored only after the person has seen whose Neo gets it.

The fault: something signs a browser in to Neo as the ATTACKER (a hostile app
does it in the system sign-in sheet) and opens a Connect address there. The
person sees only the service's own page, and their service used to land in the
attacker's account. The services here are stand-ins."""
import html
import io
import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, urlparse

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.tests.test_native_return import (  # noqa: E402,F401
    ACME, ADMIN, GO, HOST, OTHER, _back, _jar, _state, acme, app)

SERVICES = ["acme_desk", "notion", "salesforce", "readai", "github", "google_personal"]
SAME = {"origin": HOST, "sec-fetch-site": "same-origin"}


@pytest.fixture
def taken(app, acme, monkeypatch):
    """Everything taken from a service or written down, in order."""
    from neo.web.routes import auth, github, notion
    from neo.domain.app_plugins.readai import connect as readai
    from neo.domain.app_plugins.salesforce import connect as salesforce
    log = []

    def note(what, value=None):
        return lambda *a, **k: log.append(what) or value

    monkeypatch.setattr("neo.domain.app_auth.exchange_code",
                        note("acme_desk", {"access_token": "stand-in"}))
    for mod, name in ((notion, "notion"), (salesforce, "salesforce")):
        monkeypatch.setattr(mod, "_exchange_code", note(name, {
            "access_token": "stand-in", "refresh_token": "r", "instance_url": "https://x.example.com"}))
        monkeypatch.setattr(mod, "_persist_token", note(name + " stored", Path("x")))
    monkeypatch.setattr(github, "_fetch_installation", note("github", {"id": 7}))
    monkeypatch.setattr(github, "_persist_installation", note("github stored", Path("x")))

    def urlopen(req, *a, **k):
        assert req.full_url == "https://authn.read.ai/oauth2/token"
        log.append("readai")
        return io.BytesIO(json.dumps({"access_token": "stand-in"}).encode())

    monkeypatch.setattr(readai, "net_reach", SimpleNamespace(urlopen=urlopen))
    # A shipped app's key goes only to its own service: its file names that one.
    from neo.domain.app_plugins.readai import client as readai_search
    client = {**readai_search.register_client(), "token_endpoint": "https://authn.read.ai/oauth2/token"}
    monkeypatch.setattr(readai_search, "register_client", lambda *a, **k: dict(client))
    monkeypatch.setattr(readai, "CLIENT_CONFIG_PATH", app.state.creds / "readai-client-here.json")
    monkeypatch.setattr(readai, "TOKEN_OUT_PATH", app.state.creds / "readai-here.json")
    monkeypatch.setattr(readai, "FLAG_PATH", app.state.creds / "readai-here.flag")

    async def google(request, **k):
        log.append("google_personal")
        return {"access_token": "stand-in", "refresh_token": "r",
                "userinfo": {"email": "victim@example.org"}}

    monkeypatch.setattr(app.state.oauth.create_client("google"), "authorize_access_token", google)
    monkeypatch.setattr(auth, "_persist_google_personal_token",
                        lambda slug, tok, email, owner: log.append(f"google stored for {owner}"))
    return log


def _start(slug):
    return "/auth/google/connect/google_personal" if slug == "google_personal" else f"/auth/{slug}/start"


def _finish_at(slug, state):
    where = "google" if slug == "google_personal" else slug
    code = "installation_id=7" if slug == "github" else "code=C"
    return f"/auth/{where}/callback?{code}&state={quote(state, safe='')}"


def _go(c, slug):
    """From Connect to the moment the service sends the browser back."""
    r = c.get(_start(slug))
    assert 300 <= r.status_code < 400, r.text
    return _finish_at(slug, _state(r.headers["location"]))


def _press(c, page, answer="yes", headers=SAME, **over):
    action = html.unescape(re.search(r'<form method="post" action="([^"]+)"', page.text).group(1))
    ask = re.search(r'name="ask" value="([^"]+)"', page.text).group(1)
    return c.post(action, data={"ask": ask, "answer": answer, **over}, headers=headers)


def _wear(c, other):
    """Give ``c`` the Neo session of ``other`` and leave its other cookies."""
    value = other.cookies["vulcan_session"]
    for old in [x for x in c.cookies.jar if x.name == "vulcan_session"]:
        c.cookies.jar.clear(old.domain, old.path, old.name)
    c.cookies.set("vulcan_session", value)


@pytest.mark.parametrize("slug", SERVICES)
def test_nothing_is_taken_or_stored_before_the_person_presses_connect(app, taken, slug):
    """The hostile app's sheet: signed in as the attacker from start to finish,
    so the same session at both ends proves nothing."""
    sheet = _jar(app, ADMIN)
    page = sheet.get(_go(sheet, slug))
    assert taken == [], "the person's service was connected without a question"
    assert page.status_code == 200 and f"<b>{ADMIN}</b>" in page.text
    assert "neo.example.test" in page.text and ">Connect<" in page.text


@pytest.mark.parametrize("slug", SERVICES)
def test_pressing_connect_finishes_it_once(app, taken, slug):
    web = _jar(app, ADMIN)
    page = web.get(_go(web, slug))
    r = _press(web, page)
    assert r.status_code == 200 and "onnected" in r.text, r.text
    assert taken and len(taken) == len(set(taken)), taken
    before = list(taken)
    again = _press(web, page)                      # a second press, or a reload of the answer
    assert "already answered" in again.text and taken == before
    if slug == "google_personal":
        assert taken[-1] == f"google stored for {ADMIN}"


@pytest.mark.parametrize("slug", SERVICES)
def test_no_takes_nothing_and_the_address_is_dead_afterwards(app, taken, slug):
    web = _jar(app, ADMIN)
    where = _go(web, slug)
    first, second = web.get(where), web.get(where)      # the page was loaded twice
    r = _press(web, first, "no")
    assert r.status_code == 200 and "Nothing was connected" in r.text
    if slug == "google_personal":       # Authlib is a stand-in here; its marker is what it checks
        import base64
        jar = json.loads(base64.b64decode(web.cookies["vulcan_session"].split(".")[0]))
        assert not [k for k in jar if k.startswith("_state_google_")] and "google_connect" not in jar
    else:
        _press(web, second)
        web.get(where)
    assert taken == []


def test_an_answer_that_is_neither_connects_nothing(app, taken):
    for answer in ("", "maybe", "YES"):
        web = _jar(app, ADMIN)
        _press(web, web.get(_go(web, "notion")), answer)
    assert taken == []


def test_no_answer_lapses(app, taken, monkeypatch):
    web = _jar(app, ADMIN)
    page = web.get(_go(web, "notion"))
    import time
    now = time.time()
    monkeypatch.setattr("neo.web.oauth_state_cache.time.time", lambda: now + 301)
    assert "waited too long" in _press(web, page).text and taken == []


@pytest.mark.parametrize("headers", [
    {}, {"origin": "null"}, {"origin": "https://evil.example.com"},
    {"origin": "https://app.apps.neo.example.test"},
    {"origin": HOST, "sec-fetch-site": "cross-site"},
    {"origin": HOST, "sec-fetch-site": "same-site"},
    {"origin": HOST, "sec-fetch-site": "none"}])
def test_another_site_cannot_press_it(app, taken, headers):
    web = _jar(app, ADMIN)
    page = web.get(_go(web, "notion"))
    assert _press(web, page, headers=headers).status_code == 403 and taken == []
    assert _press(web, page).status_code == 200     # and it did not use up the person's answer


def test_the_page_cannot_be_framed_kept_or_run_a_script(app, taken):
    web = _jar(app, ADMIN)
    r = web.get(_go(web, "notion"))
    csp = r.headers["content-security-policy"]
    assert "frame-ancestors 'none'" in csp and "default-src 'none'" in csp and "form-action 'self'" in csp
    assert r.headers["x-frame-options"] == "DENY" and r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "same-origin" and "<script" not in r.text
    cookie = next(c for c in r.headers.get_list("set-cookie") if c.startswith("__Host-neo-ask-")).lower()
    assert all(w in cookie for w in ("secure", "httponly", "samesite=strict", "path=/", "max-age=300"))
    assert "domain" not in cookie


def test_only_the_browser_that_was_asked_can_answer(app, taken):
    web = _jar(app, ADMIN)
    page = web.get(_go(web, "notion"))
    other = _jar(app, ADMIN)
    _wear(other, web)       # the same session, even
    assert _press(other, page).status_code == 403 and taken == []


def test_only_the_account_that_was_named_can_answer(app, taken):
    web = _jar(app, ADMIN)
    page = web.get(_go(web, "notion"))
    _wear(web, _jar(app, OTHER))
    r = _press(web, page)
    assert r.status_code == 403 and "somebody else" in r.text and taken == []


def test_an_answer_is_good_for_its_own_service_only(app, taken):
    web = _jar(app, ADMIN)
    page = web.get(_go(web, "notion"))
    ask = re.search(r'name="ask" value="([^"]+)"', page.text).group(1)
    r = web.post("/auth/salesforce/callback", data={"ask": ask, "answer": "yes"}, headers=SAME)
    assert r.status_code == 403 and taken == []


def test_a_turn_cannot_answer(app, taken):
    """A turn's token opens /api/ only; should that ever widen, the page itself refuses."""
    import asyncio
    from neo.web import turn_auth
    from neo.web.connect_confirm import ConnectConfirmMiddleware
    ran, sent = [], []

    async def inner(*a):
        ran.append(a)

    async def receive():
        return {"type": "http.request", "body": b"ask=x&answer=yes", "more_body": False}

    async def send(m):
        sent.append(m)

    scope = {"type": "http", "method": "POST", "path": "/auth/notion/callback", "query_string": b"",
             "headers": [(b"host", b"neo.example.test"), (b"origin", HOST.encode())], "app": app,
             "session": {"user": {"email": ADMIN, turn_auth.INJECTED_MARK: "x"}}}
    asyncio.run(ConnectConfirmMiddleware(inner)(scope, receive, send))
    assert sent[0]["status"] == 403 and ran == []


def test_a_large_body_is_not_read(app, taken):
    web = _jar(app, ADMIN)
    page = web.get(_go(web, "notion"))
    assert _press(web, page, pad="x" * 9000).status_code == 400 and taken == []


@pytest.mark.parametrize("tail", ["%0A", ""])
def test_the_address_cannot_be_dressed_up_to_skip_the_question(app, taken, tail):
    web = _jar(app, ADMIN)
    path, query = _go(web, "notion").split("?")
    web.get(f"{path}{tail}?{query}&code=D")
    assert taken == []


def test_a_google_connect_that_was_not_asked_about_stores_nothing(app, taken, monkeypatch):
    from neo.web import connect_confirm

    async def blind(request):
        return None

    monkeypatch.setattr(connect_confirm, "google_connect", blind)
    web = _jar(app, ADMIN)
    r = web.get(_go(web, "google_personal"))
    assert r.status_code == 400 and not [t for t in taken if "stored" in t]


def test_signing_in_to_neo_is_not_asked_about(app, taken, monkeypatch):
    c = _jar(app, ADMIN)          # through /auth/google/callback, with no press
    assert c.get("/auth/google/login").status_code in (302, 307)


def test_names_from_outside_are_shown_as_text(app, taken):
    from neo.web import connect_confirm as cc
    said = cc.SimpleNamespace(name="<i>x", at="", account="<b>y", shared=False)
    out = cc.sentence(said, "<u>z", "<s>")
    assert not re.search(r"<(?!/?b>)", out) and "&lt;b&gt;y" in out


def test_a_shared_connection_says_so(app, taken):
    web = _jar(app, ADMIN)
    assert "Everyone in that Neo organization" in web.get(_go(web, "github")).text
    assert "Everyone in that Neo organization" not in web.get(_go(web, "acme_desk")).text


def test_an_added_app_is_shown_with_its_address(app, taken):
    """Its name was typed by a colleague; the address says what it is."""
    web = _jar(app, ADMIN)
    assert "acme.example.com" in web.get(_go(web, "acme_desk")).text


# --- the iPhone and iPad app ---------------------------------------------------

def _app_begin(web, slug):
    r = web.get(_start(slug), headers=GO)
    assert r.status_code == 200, r.text
    return _finish_at(slug, _state(r.json()["url"]))


@pytest.mark.parametrize("slug", SERVICES)
def test_the_app_asks_once_in_its_sheet(app, taken, slug):
    web, sheet = _jar(app, ADMIN), _jar(app)
    page = sheet.get(_app_begin(web, slug))
    back = _back(page)
    assert "neo.example.test" in page.text and taken == []
    r = web.get(back)
    assert r.status_code == 200 and "<form" not in r.text and taken, r.text


def test_the_sheets_yes_counts_once_for_that_address_and_account(app, taken):
    web, sheet = _jar(app, ADMIN), _jar(app)
    where = _app_begin(web, "notion")
    back = _back(sheet.get(where))
    assert "<form" in web.get(back + "&x=1").text and taken == []
    assert "<form" not in web.get(back).text and len(taken) == 2


def test_seeing_the_sheets_page_is_not_a_yes(app, taken):
    """Only its button is. The address itself, opened again without a press, is asked about."""
    web, sheet = _jar(app, ADMIN), _jar(app)
    where = _app_begin(web, "notion")
    _back(sheet.get(where))
    assert "<form" in web.get(where).text and taken == []


def test_the_buttons_yes_is_for_no_other_answer_or_person(app, taken):
    web, sheet = _jar(app, ADMIN), _jar(app)
    yes = _back(sheet.get(_app_begin(web, "notion"))).rpartition("&")[2]
    assert yes.startswith("neo_yes=")
    assert "<form" in web.get(_go(web, "salesforce") + "&" + yes).text and taken == []


def test_opening_the_address_in_the_app_without_the_sheet_is_asked(app, taken):
    web = _jar(app, ADMIN)
    assert "<form" in web.get(_app_begin(web, "notion")).text and taken == []


def test_a_browser_that_cannot_finish_leaves_no_yes_behind(app, taken):
    web, desk = _jar(app, ADMIN), _jar(app)
    desk.headers["user-agent"] = "Mozilla/5.0 (Windows NT 10.0) Chrome"
    where = _app_begin(web, "notion")
    assert desk.get(where).status_code == 400
    assert "<form" in web.get(where).text and taken == []


# --- nothing is left out ---------------------------------------------------------

# A callback that is not in front of a connection to a Neo account, and why.
NOT_ASKED = {
    "/install/{slug}/callback": "a customer's administrator installs an app on their own Google domain; "
                                "no Neo account receives it",
}


def test_every_callback_route_is_covered(app):
    from neo.web.connect_confirm import _slug
    found = {r.path for r in app.routes if "callback" in getattr(r, "path", "")}
    assert {"/auth/{provider}/callback", "/connections/github/callback"} <= found
    missed = {p for p in found if not _slug(p.replace("{provider}", "x"))} - set(NOT_ASKED)
    assert not missed, f"decide whether these need the question: {missed}"


def test_a_turn_may_not_click_on_the_question_in_a_browser_signed_in_to_neo(app, taken, monkeypatch):
    """A turn drives browsers with the PERSON's own session, so nothing in the
    request gives it away; the rule for its hand has to know the page."""
    from neo.domain import browser_rule
    monkeypatch.setenv("VULCAN_PUBLIC_URL", HOST)
    web = _jar(app, ADMIN)
    where = HOST + _go(web, "acme_desk")
    assert browser_rule.sites([where]) == [browser_rule.SELF]
    assert browser_rule.may_act(None, ADMIN, 1, browser_rule.sites([where]))["error"] == "neo_itself"


@pytest.mark.parametrize("who", [ADMIN, OTHER])
def test_the_streamed_sign_in_window_says_whose_neo_keeps_it(app, who):
    """That way in has no callback to stop at: the sign-in already runs in this
    account's browser, so the account is named before anything is typed."""
    r = _jar(app, who).get("/browser-session/linkedin", follow_redirects=False)
    assert r.status_code == 200, r.text
    said, sign_in = r.text.index(f"Neo account <strong>{who}</strong> on "), r.text.index('id="bs-stage"')
    assert said < sign_in
