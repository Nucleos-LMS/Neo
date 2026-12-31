"""A sign-in or a key that is saved after its app was deleted.

A slug can be registered again by anyone. What is saved under it once the app is
gone would wait there for the next app of that name."""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import time

import pytest

pytest.importorskip("authlib")
pytest.importorskip("cryptography")

from .test_api_vault import ALEX, JSON, OTHER, _login, app, client  # noqa: E402,F401

SITE = {"slug": "acme_portal", "display_name": "Acme Portal", "kind": "browser_session",
        "identity_mode": "org", "category": "Finance", "login_url": "https://portal.acme.com/in"}
KEYED = {"slug": "acme_expense", "display_name": "Acme Expense", "kind": "api_key",
         "identity_mode": "org", "category": "Finance"}
COOKIES = [{"name": "sid", "value": "v", "domain": ".acme.com", "path": "/"}]
FORMS = ("stays", "deleted", "next")


@pytest.fixture()
def apps(app, monkeypatch, tmp_path):  # noqa: F811
    monkeypatch.setenv("ECHO_APP_SERVICE_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APP_STATE_ROOT", str(tmp_path / "state"))
    from neo.domain import org_apps, social_browser
    monkeypatch.setitem(social_browser._runtime_cache, "at", 0)
    clock = [int(time.time())]
    monkeypatch.setattr(org_apps.time, "time", lambda: clock.append(clock[-1] + 1) or clock[-1])
    yield org_apps
    social_browser._runtime_cache["at"] = 0


def _change(apps, spec, form):
    if form != "stays":
        apps.remove_app(spec["slug"])
    if form == "next":
        apps.add_app(dict(spec), created_by=OTHER)


def _saved():
    root = os.environ["NEO_CREDS_DIR"]
    return [f for _, _, files in os.walk(root) for f in files if f.startswith("acme_")]


# --- browser sign-ins --------------------------------------------------------------

class _Context:
    """The page a person is signing in on; the app changes while it is read."""

    def __init__(self, then):
        self.then, self.pages = then, []

    async def storage_state(self):
        self.then()
        return {"cookies": COOKIES, "origins": []}


@pytest.mark.parametrize("form", FORMS)
def test_a_streamed_sign_in(apps, form):
    from neo.domain import social_browser as sb
    from neo.web.routes import browser_session as bs
    apps.add_app(dict(SITE), created_by=ALEX)
    assert "acme_portal" in sb.PLATFORMS
    of_app = bs._of_app("acme_portal")
    out = asyncio.run(bs._capture_save(_Context(lambda: _change(apps, SITE, form)),
                                       "acme_portal", sb, ALEX, True, of_app))
    assert out["ok"] is (form == "stays") and bool(_saved()) is (form == "stays")
    assert form == "stays" or (out["error"] == "app_deleted" and "not saved" in out["msg"])


def test_the_streamed_session_asks_before_the_person_signs_in(apps, monkeypatch):
    from neo.domain import social_browser as sb
    from neo.web.routes import browser_session as bs
    seen = []

    def asked(platform):
        seen.append(platform)
        raise RuntimeError("stop here")
    monkeypatch.setattr(bs, "_of_app", asked)
    monkeypatch.setattr(bs, "_platform_info", lambda *a: pytest.fail("too late"))
    with pytest.raises(RuntimeError, match="stop here"):
        asyncio.run(bs._run_session(None, "acme_portal", sb))
    assert seen == ["acme_portal"]


@pytest.mark.parametrize("form", FORMS)
def test_a_sign_in_on_the_phone(apps, app, client, monkeypatch, form):  # noqa: F811
    from neo.domain import social_browser as sb
    apps.add_app(dict(SITE), created_by=ALEX)
    _login(client, app)
    assert "acme_portal" in sb.PLATFORMS
    real = sb.save_session_cookies

    def later(*a, **kw):
        _change(apps, SITE, form)
        return real(*a, **kw)
    monkeypatch.setattr(sb, "save_session_cookies", later)
    monkeypatch.setattr(sb, "validate_session", lambda *a, **k: {"logged_in": True})
    assert client.post("/api/browser-capture/acme_portal/begin", headers=JSON).status_code == 200
    r = client.post("/api/browser-capture/acme_portal", headers=JSON, json={"cookies": COOKIES})
    assert r.status_code == (200 if form == "stays" else 409), r.text
    assert bool(_saved()) is (form == "stays")


def test_a_platform_that_is_only_remembered(apps):
    """Deleted before the sign-in began; the list of platforms is some seconds old."""
    from neo.domain import social_browser as sb
    from neo.web.routes import browser_session as bs
    apps.add_app(dict(SITE), created_by=ALEX)
    assert "acme_portal" in sb.PLATFORMS
    apps.remove_app("acme_portal")
    sb._runtime_cache["at"] = time.time() + 60
    out = sb.save_session_cookies("acme_portal", COOKIES, user=ALEX, force=True,
                                  **bs._of_app("acme_portal"))
    assert out["error"] == "app_deleted" and not _saved()


def test_what_neo_ships_needs_no_record(apps):
    from neo.domain import social_browser as sb
    from neo.web.routes import browser_session as bs
    assert [bs._of_app(p) for p in (*sb._STATIC_PLATFORMS, bs.WEB_PLATFORM)] == \
        [{}] * (len(sb._STATIC_PLATFORMS) + 1)


def test_a_busy_database_saves_no_sign_in(apps, monkeypatch):
    from neo.domain import social_browser as sb
    from neo.web.routes import browser_session as bs
    apps.add_app(dict(SITE), created_by=ALEX)
    of_app = bs._of_app("acme_portal")

    def busy(*a):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(apps, "_hold_registration", busy)
    out = sb.save_session_cookies("acme_portal", COOKIES, user=ALEX, force=True, **of_app)
    assert out["error"] == "busy" and "Try again" in out["msg"] and not _saved()


# --- keys typed into a card ----------------------------------------------------------

def _card(app, monkeypatch, file, **extra):  # noqa: F811
    from neo.web.routes import tasks
    monkeypatch.setattr(tasks, "_run_composer_message", lambda **kw: {"user_message_id": None})
    store = app.state.store
    base = getattr(store, "_base", store)
    n, _ = base.get_or_create_task(
        thread_ts="thr-card", session_uuid="s", conversation_id="c", local_task_id="1",
        user_message="key", now=1_800_000_000, task_kind="dm_claude")
    card = {"card_id": "sc1", "title": "Key", "fields": [{"key": "api_key", "secret": True}],
            "target": {"kind": "creds_file", "file": file}, **extra}
    assert tasks._deliver_neo_reply(base, base.get_task(n), f"Here.\n[SECRET_CARD: {json.dumps(card)}]")
    return n, json.loads(base.get_vulcan_secret_card(n, "sc1")["draft_meta_json"])


def _fill(client, n):  # noqa: F811
    return client.post(f"/api/tasks/{n}/secret/sc1", headers=JSON,
                       json={"values": {"api_key": "k"}})


@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("file", ["acme_expense_token.json", "acme_expense_oauth_client.json"])
def test_a_key_typed_in_later(apps, app, client, monkeypatch, form, file):  # noqa: F811
    apps.add_app(dict(KEYED), created_by=ALEX)
    _login(client, app)
    n, meta = _card(app, monkeypatch, file)
    assert ALEX not in json.dumps(meta)
    _change(apps, KEYED, form)
    r = _fill(client, n)
    assert r.status_code == (200 if form == "stays" else 409), r.text
    assert bool(_saved()) is (form == "stays")
    assert form == "stays" or "deleted" in r.json()["error"]


def test_a_shared_key_is_saved_while_one_of_its_apps_is_left(
        apps, app, client, monkeypatch):  # noqa: F811
    apps.add_app(dict(KEYED), created_by=ALEX)
    apps.add_app({**KEYED, "slug": "other_app", "display_name": "Other",
                  "token_file": "acme_expense_token.json"}, created_by=ALEX)
    _login(client, app)
    n, meta = _card(app, monkeypatch, "acme_expense_token.json")
    assert {a[0] for a in meta["for_apps"]} == {"acme_expense", "other_app"}
    apps.remove_app("acme_expense")
    assert _fill(client, n).status_code == 200 and _saved()


def test_the_model_does_not_say_whose_file_it_is(apps, app, client, monkeypatch):  # noqa: F811
    apps.add_app(dict(KEYED), created_by=ALEX)
    _login(client, app)
    n, meta = _card(app, monkeypatch, "acme_expense_token.json", for_apps=[])
    assert [a[0] for a in meta["for_apps"]] == ["acme_expense"]


def test_a_card_for_no_app_works_as_before(apps, app, client, monkeypatch):  # noqa: F811
    _login(client, app)
    n, meta = _card(app, monkeypatch, "acme_new.json", for_apps=[["x", "y"]])
    assert meta["for_apps"] == []
    assert _fill(client, n).status_code == 200 and _saved() == ["acme_new.json"]


def test_a_busy_database_saves_no_key(apps, app, client, monkeypatch):  # noqa: F811
    apps.add_app(dict(KEYED), created_by=ALEX)
    _login(client, app)
    n, _ = _card(app, monkeypatch, "acme_expense_token.json")

    def busy(*a):
        raise sqlite3.OperationalError("database is locked")
    monkeypatch.setattr(apps, "still_using_credential", busy)
    r = _fill(client, n)
    assert r.status_code == 503 and not _saved()


@pytest.mark.parametrize("stale", [False, True])
def test_a_card_for_no_app_is_not_a_later_apps(apps, app, client, monkeypatch, stale):  # noqa: F811
    _login(client, app)
    n, meta = _card(app, monkeypatch, "acme_expense_token.json")
    assert meta["for_apps"] == []
    apps.add_app(dict(KEYED), created_by=OTHER)
    if stale:       # the list of apps is not renewed yet
        monkeypatch.setattr(apps, "list_specs", lambda *a, **k: [])
    r = _fill(client, n)
    assert r.status_code == 409 and "new card" in r.json()["error"] and not _saved()


# --- a sign-in that is saved by a request of its own ----------------------------------

@pytest.mark.parametrize("form", FORMS)
@pytest.mark.parametrize("begin", ["open", "page"])
def test_a_sign_in_saved_over_http(apps, app, client, monkeypatch, form, begin):  # noqa: F811
    from neo.domain import social_browser as sb
    from neo.web.routes import browser_session as bs
    apps.add_app(dict(SITE), created_by=ALEX)
    _login(client, app)
    assert "acme_portal" in sb.PLATFORMS
    start = (lambda: client.post("/api/browser-connect/acme_portal/open", headers=JSON, json={})
             if begin == "open" else client.get("/browser-session/acme_portal"))
    assert start().status_code == 200
    _change(apps, SITE, form)
    apps.add_app({**SITE, "slug": "acme_two", "display_name": "Two"}, created_by=ALEX)
    sb._runtime_cache["at"] = 0
    assert "acme_two" in sb.PLATFORMS                   # another sign-in, begun in between
    assert client.post("/api/browser-connect/acme_two/open", headers=JSON, json={}).status_code == 200
    if form == "deleted":
        sb._runtime_cache["platforms"]["acme_portal"] = sb.PLATFORMS["acme_two"]
    sb._runtime_cache["at"] = time.time() + 60          # "deleted": the list is some seconds old
    monkeypatch.setattr(bs, "_device_for", lambda *a, **k: None)      # as far as a test can go
    save = lambda: client.post("/api/browser-connect/acme_portal/save",       # noqa: E731
                               headers=JSON, json={}).json()["error"]
    assert save() == ("no_device_available" if form == "stays" else "app_changed")
    if form == "next":
        assert start().status_code == 200 and save() == "no_device_available"


@pytest.mark.parametrize("route, body", [("browser-capture/acme_portal", {"cookies": COOKIES}),
                                         ("browser-connect/acme_portal/save", {})])
@pytest.mark.parametrize("form", ["next", "never begun", "pushed out"])
def test_a_sign_in_is_saved_only_for_the_app_it_began_for(apps, app, client, monkeypatch,  # noqa: F811
                                                          route, body, form):
    from neo.domain import social_browser as sb
    from neo.web.routes import browser_session as bs
    apps.add_app(dict(SITE), created_by=ALEX)
    _login(client, app)
    monkeypatch.setattr(bs, "_device_for", lambda *a, **k: None)
    monkeypatch.setattr(sb, "validate_session", lambda *a, **k: {"logged_in": True})
    begin = lambda p: client.post(f"/api/browser-capture/{p}/begin", headers=JSON).status_code  # noqa: E731
    if form != "never begun":
        assert begin("acme_portal") == 200
    if form == "next":
        _change(apps, SITE, "next")
        sb._runtime_cache["at"] = 0
    if form == "pushed out":
        for i in range(8):
            apps.add_app({**SITE, "slug": f"acme_n{i}", "display_name": f"N{i}"}, created_by=ALEX)
        sb._runtime_cache["at"] = 0
        assert {begin(f"acme_n{i}") for i in range(8)} == {200}
    r = client.post(f"/api/{route}", headers=JSON, json=body)
    assert (r.status_code, r.json()["error"]) == (409, "app_changed") and not _saved()
    assert begin("acme_portal") == 200                  # starting again helps
    assert client.post(f"/api/{route}", headers=JSON, json=body).json().get("error") != "app_changed"


def test_a_sign_in_begins_only_for_someone_signed_in_and_a_known_platform(apps, app, client):  # noqa: F811
    assert client.post("/api/browser-capture/acme_portal/begin", headers=JSON).status_code == 401
    _login(client, app)
    assert client.post("/api/browser-capture/acme_nothing/begin", headers=JSON).status_code == 404
