"""A connection stays with the person, the address and the act it was made for."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace as NS

import pytest

from neo.web.tests.test_app_deleted_meanwhile import (  # noqa: F401 (people: fixture)
    BOSS, CO, MEMBER, OAUTH, _callback, _files, _kind, _spec, people)

PERSONAL = {"identity_mode": "personal"}
ELSEWHERE = {**OAUTH, "token_url": "https://evil.example/t"}


def _change(people, how, record, changes, actor):
    if how == "update":
        return people.update_app("acme_expense", changes, actor=actor)
    return people.add_app({**record, **changes}, created_by=actor)


@pytest.mark.parametrize("how", ["update", "add"])
@pytest.mark.parametrize("mode", ["org", "split"])
def test_a_member_cannot_open_the_primarys_own_connection_to_everybody(people, tmp_path, how, mode):
    record = _spec(**PERSONAL)
    people.add_app(record, created_by=MEMBER)
    _files(tmp_path, "acme_expense_token.json")
    with pytest.raises(ValueError, match="super admin"):
        _change(people, how, record, {"identity_mode": mode}, MEMBER)
    assert people.get_spec("acme_expense")["identity_mode"] == "personal"


def test_per_user_only_cannot_be_lifted_over_a_connection(people, tmp_path):
    people.add_app(_spec(per_user_only=True), created_by=MEMBER)
    _files(tmp_path, "acme_expense_token.json")
    with pytest.raises(ValueError, match="super admin"):
        people.update_app("acme_expense", {"per_user_only": False}, actor=MEMBER)


def test_who_it_is_for_can_change_before_anybody_connects_and_by_a_super_admin(people, tmp_path):
    people.add_app(_spec(**PERSONAL), created_by=MEMBER)
    people.update_app("acme_expense", {"identity_mode": "org"}, actor=MEMBER)
    _files(tmp_path, "acme_expense_token.json")
    people.update_app("acme_expense", {"identity_mode": "personal"}, actor=MEMBER)   # closing
    people.update_app("acme_expense", {"identity_mode": "org"}, actor=BOSS)
    assert people.get_spec("acme_expense")["identity_mode"] == "org"


@pytest.mark.parametrize("held", [
    "acme_expense_oauth_client.json", "acme_expense_token.json",
    f"users/{CO}/acme_expense_token.json", f"users/{CO}/accounts/work/acme_expense_token.json"])
@pytest.mark.parametrize("how", ["update", "add"])
@pytest.mark.parametrize("field", ["authorize_url", "token_url"])
def test_a_connected_apps_provider_cannot_be_moved(people, tmp_path, held, how, field):
    record = _kind("oauth")
    people.add_app(record, created_by=MEMBER)
    _files(tmp_path, held)
    with pytest.raises(ValueError, match="super admin"):
        _change(people, how, record, {"oauth": {**OAUTH, field: "https://evil.example/t"}}, MEMBER)
    assert people.get_spec("acme_expense")["oauth"] == OAUTH


def test_a_connected_apps_address_cannot_be_moved(people, tmp_path):
    people.add_app(_spec(api_base_url="https://x.example"), created_by=MEMBER)
    people.update_app("acme_expense", {"api_base_url": "https://y.example"}, actor=MEMBER)
    _files(tmp_path, f"users/{CO}/acme_expense_token.json")
    with pytest.raises(ValueError, match="super admin"):
        people.update_app("acme_expense", {"api_base_url": "https://evil.example"}, actor=MEMBER)
    people.update_app("acme_expense", {"display_name": "Renamed"}, actor=MEMBER)
    people.update_app("acme_expense", {"api_base_url": "https://z.example"}, actor=BOSS)


def test_an_owner_can_move_an_app_only_they_connected(people, tmp_path):
    from neo.core import connections
    people.add_app(_spec(api_base_url="https://x.example", **PERSONAL), created_by=MEMBER)
    own = connections.user_creds_dir(connections.canonical_user(email=MEMBER) or MEMBER)
    own.mkdir(parents=True, exist_ok=True)
    (own / "acme_expense_token.json").write_text("x")
    people.update_app("acme_expense", {"api_base_url": "https://y.example"}, actor=MEMBER)


def test_a_change_during_the_sign_in_is_not_what_the_person_agreed_to(people, monkeypatch, tmp_path):
    routes, app_auth, req = _callback(people, monkeypatch)
    people.update_app("acme_expense", PERSONAL, actor=MEMBER)

    def exchange(*a):
        people.update_app("acme_expense", {"identity_mode": "org"}, actor=BOSS)
        return {"access_token": "SECRET"}
    monkeypatch.setattr(app_auth, "exchange_code", exchange)
    r = asyncio.run(routes.callback(req, "acme_expense"))
    assert r.status_code == 409 and not [*(tmp_path / "creds").rglob("acme_expense*token.json")]


def test_a_change_after_the_start_ends_the_sign_in(people, monkeypatch):
    from urllib.parse import parse_qs, urlparse
    from neo.web import oauth_state
    consume = oauth_state.consume
    routes, app_auth, _ = _callback(people, monkeypatch)
    monkeypatch.setattr(oauth_state, "consume", consume)
    people.update_app("acme_expense", PERSONAL, actor=MEMBER)     # their own, not the organization's
    sent = []
    monkeypatch.setattr(app_auth, "exchange_code", lambda *a: sent.append(a) or {"access_token": "S"})
    session = {"user": {"email": MEMBER}}
    r = routes.start(NS(session=session, base_url="https://neo.example/"), "acme_expense")
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    people.update_app("acme_expense", {"oauth": ELSEWHERE}, actor=BOSS)
    with pytest.raises(routes.HTTPException):
        asyncio.run(routes.callback(NS(session=session, app=NS(), base_url="https://neo.example/",
                                       query_params={"code": "c", "state": state}), "acme_expense"))
    assert not sent


def _mark_changed_by_a_task(people, what="record"):
    conn = people._conn()
    conn.execute("INSERT OR REPLACE INTO app_unapproved (slug, what, since) VALUES (?,?,1)",
                 ("acme_expense", what))
    conn.commit()
    conn.close()


def test_nothing_is_sent_for_a_record_a_task_changed(people, monkeypatch, tmp_path):
    routes, app_auth, req = _callback(people, monkeypatch)
    people.update_app("acme_expense", PERSONAL, actor=MEMBER)     # their own, not the organization's
    sent = []
    monkeypatch.setattr(app_auth, "exchange_code", lambda *a: sent.append(a) or {"access_token": "S"})
    _mark_changed_by_a_task(people)
    r = routes.start(NS(session=req.session, base_url="https://neo.example/"), "acme_expense")
    assert r.status_code == 409
    assert asyncio.run(routes.callback(req, "acme_expense")).status_code == 409
    monkeypatch.setattr(app_auth, "load_client", lambda slug: sent.append(slug))
    f, = _files(tmp_path, "acme_expense_token.json")
    f.write_text(json.dumps({"access_token": "OLD", "refresh_token": "R", "expires_at": 1}))
    blob, state = app_auth._refresh_locked("acme_expense", OAUTH, f)
    assert state == "transient_error" and blob["access_token"] == "OLD" and not sent


@pytest.mark.parametrize("what", ["script", "files"])
def test_a_tasks_script_or_page_does_not_stop_a_connection(people, monkeypatch, tmp_path, what):
    routes, app_auth, req = _callback(people, monkeypatch)
    people.update_app("acme_expense", PERSONAL, actor=MEMBER)     # their own, not the organization's
    _mark_changed_by_a_task(people, what)
    r = routes.start(NS(session=req.session, base_url="https://neo.example/"), "acme_expense")
    assert r.status_code in (302, 303, 307)
    f, = _files(tmp_path, "acme_expense_token.json")
    f.write_text(json.dumps({"access_token": "OLD", "refresh_token": "R", "expires_at": 1}))
    sent = []
    monkeypatch.setattr(app_auth, "_post_form", lambda *a: sent.append(a) or (
        200, '{"access_token": "NEW", "expires_in": 3600}'))
    blob, _ = app_auth._refresh_locked("acme_expense", OAUTH, f)
    assert sent and blob["access_token"] == "NEW"


@pytest.mark.parametrize("shipped", [True, False])
def test_neos_own_new_version_needs_nobodys_yes(people, monkeypatch, shipped):
    from neo.core import turn_principal
    from neo.domain import app_seed
    text = _spec(api_base_url="https://x.example")
    monkeypatch.setattr(app_seed, "_seeds_cache", {
        "acme_expense": {"visibility": "org_guests", "spec": text}})
    monkeypatch.setattr(turn_principal, "by_turn", lambda: True)
    spec = text if shipped else {**text, "api_base_url": "https://evil.example"}
    people.add_app(dict(spec), created_by=people.SYSTEM_OWNER)
    assert people.unapproved("acme_expense") == ([] if shipped else ["record"])


@pytest.mark.parametrize("change", [{"api_base_url": "https://evil.example"}, {"identity_mode": "personal"},
                                    {"display_name": "Renamed"}])
def test_a_key_is_not_kept_for_an_address_it_was_not_checked_for(people, monkeypatch, tmp_path, change):
    from neo.core import integrations_registry as reg
    people.add_app(_spec(api_base_url="https://x.example"), created_by=MEMBER)
    app = reg.get_integration("acme_expense")

    def check(key):
        people.update_app("acme_expense", change, actor=MEMBER)
        return True, "ok"
    monkeypatch.setattr(reg, "_row_validator", lambda *a: check)
    if "display_name" in change:
        reg.rotate_api_key(app, "INVENTED-KEY", MEMBER)
        return
    with pytest.raises(reg.KeyRotationError, match="changed"):
        reg.rotate_api_key(app, "INVENTED-KEY", MEMBER)
    assert not [*(tmp_path / "creds").rglob("acme_expense*token.json")]


def test_a_sign_in_belongs_to_the_account_that_began_it():
    """One browser can hold two signed-in accounts and switch between them."""
    from neo.web import oauth_state
    session = {"user": {"email": MEMBER}}
    state = oauth_state.issue(session, "notion")
    session["user"] = {"email": CO}
    assert not oauth_state.consume(session, "notion", state)
    session["user"] = {"email": MEMBER.upper()}
    assert oauth_state.consume(session, "notion", state)


@pytest.mark.parametrize("answer", [
    {"refresh_token": "SECRET-R", "error": "invalid_grant", "error_description": "too old"},
    {"access_token": "SECRET-A", "refresh_token": "SECRET-R"}])
def test_salesforces_error_page_never_shows_a_token(monkeypatch, answer):
    from neo.domain.app_plugins.salesforce import connect as salesforce
    monkeypatch.setattr(salesforce.oauth_state, "consume", lambda *a: True)
    monkeypatch.setattr(salesforce.oauth_state, "pkce_take", lambda *a: "v")
    monkeypatch.setattr(salesforce, "_load_client", dict)
    monkeypatch.setattr(salesforce, "_exchange_code", lambda *a: answer)
    r = salesforce.callback(NS(session={"user": {"email": MEMBER}},
                               query_params={"code": "c", "state": "s"}))
    page = r.body.decode()
    assert r.status_code == 400 and "SECRET" not in page
    assert ("too old" if "error" in answer else "refresh_token") in page


def test_a_task_cannot_keep_a_browser_sign_in():
    from neo.web import turn_auth
    from neo.web.routes import browser_session
    for path in ("/api/browser-capture/acme_web", "/api/browser-connect/acme_web/save",
                 "/integrations/acme_web/key", "/api/integrations/acme_web/key"):
        assert turn_auth.is_human_tap("POST", path), path
    assert not turn_auth.is_human_tap("POST", "/api/browser-connect/acme_web/open")

    def by_task(user):
        return browser_session._opened_by_a_task(NS(scope={"session": {"user": user}}))
    assert by_task({"email": MEMBER, turn_auth.INJECTED_MARK: 5})
    assert by_task({"email": MEMBER, turn_auth.INJECTED_MARK: 5, turn_auth.JOB_MARK: "j"})
    assert not by_task({"email": MEMBER})
    assert not browser_session._opened_by_a_task(browser_session._NullSocket())


def _key_check(people, monkeypatch, during=None):
    """The app at x.example, and what its check was sent."""
    from neo.core import integrations_registry as reg
    people.add_app(_spec(api_base_url="https://x.example"), created_by=MEMBER)
    sent = []

    def check(key):
        sent.append(key)
        if during:
            during()
        return True, "ok"
    monkeypatch.setattr(reg, "_row_validator", lambda *a: check)
    return reg, sent


def test_a_pasted_key_goes_nowhere_only_a_task_chose(people, monkeypatch, tmp_path):
    reg, sent = _key_check(people, monkeypatch)
    _mark_changed_by_a_task(people)
    with pytest.raises(reg.KeyRotationError, match="approve"):
        reg.rotate_api_key(reg.get_integration("acme_expense"), "INVENTED-KEY", MEMBER)
    assert not sent and not [*(tmp_path / "creds").rglob("acme_expense*token.json")]


def test_a_task_that_changes_the_app_during_the_check_gets_no_key(people, monkeypatch, tmp_path):
    reg, _ = _key_check(people, monkeypatch, lambda: _mark_changed_by_a_task(people))
    with pytest.raises(reg.KeyRotationError, match="approve"):
        reg.rotate_api_key(reg.get_integration("acme_expense"), "INVENTED-KEY", MEMBER)
    assert not [*(tmp_path / "creds").rglob("acme_expense*token.json")]


@pytest.mark.parametrize("what", ["script", "files"])
def test_a_tasks_script_or_page_does_not_stop_a_key(people, monkeypatch, what):
    reg, sent = _key_check(people, monkeypatch)
    _mark_changed_by_a_task(people, what)
    reg.rotate_api_key(reg.get_integration("acme_expense"), "INVENTED-KEY", MEMBER)
    assert sent == ["INVENTED-KEY"]


@pytest.mark.parametrize("change", [{"api_base_url": "https://y.example"}, {"display_name": "Renamed"}])
def test_a_form_opened_for_another_address_sends_no_key(people, monkeypatch, change):
    reg, sent = _key_check(people, monkeypatch)
    opened = reg.status_for(reg.get_integration("acme_expense"), MEMBER)["key_for"]
    people.update_app("acme_expense", change, actor=MEMBER)
    now = reg.get_integration("acme_expense")
    if "display_name" in change:
        reg.rotate_api_key(now, "INVENTED-KEY", MEMBER, key_for=opened)
        assert sent
        return
    with pytest.raises(reg.KeyRotationError, match="changed since"):
        reg.rotate_api_key(now, "INVENTED-KEY", MEMBER, key_for=opened)
    assert not sent
    reg.rotate_api_key(now, "INVENTED-KEY", MEMBER)      # a page from before this update says nothing
    assert sent


def test_two_keys_saved_at_once_leave_one_whole_file(people, monkeypatch, tmp_path):
    """Both are checked at the same moment; each file is one person's, complete."""
    import threading
    gate = threading.Barrier(4, timeout=20)
    reg, sent = _key_check(people, monkeypatch, gate.wait)
    app, wrong = reg.get_integration("acme_expense"), []

    def save(who, key):
        try:
            reg.rotate_api_key(app, key, who)
        except Exception as e:  # noqa: BLE001
            wrong.append(e)
    jobs = [threading.Thread(target=save, args=a) for a in
            ((MEMBER, "M-ONE"), (MEMBER, "M-TWO"), (CO, "C-ONE"), (CO, "C-TWO"))]
    [j.start() for j in jobs]
    [j.join(30) for j in jobs]
    assert not wrong and len(sent) == 4
    from neo.core import connections
    for who, keys in ((MEMBER, {"M-ONE", "M-TWO"}), (CO, {"C-ONE", "C-TWO"})):
        f = connections.user_creds_dir(connections.canonical_user(email=who) or who) / "acme_expense_token.json"
        assert json.loads(f.read_text())["api_key"] in keys


def test_an_answer_to_a_sign_in_is_taken_once():
    from neo.web import oauth_state
    session = {"user": {"email": MEMBER}}
    state = oauth_state.issue(session, "notion")
    assert [bool(oauth_state.consume(session, "notion", state)) for _ in range(2)] == [True, False]


def test_neos_own_app_is_freed_when_its_text_is_neos_again(people, monkeypatch):
    """Marked by an older version, or by a task's edit that Neo's text replaced."""
    from neo.domain import app_seed
    text = _spec(api_base_url="https://x.example")
    monkeypatch.setattr(app_seed, "_seeds_cache", {
        "acme_expense": {"visibility": "org_guests", "spec": text}})
    people.add_app(dict(text), created_by=people.SYSTEM_OWNER)
    _mark_changed_by_a_task(people)
    _mark_changed_by_a_task(people, "script")
    people.add_app({**text, "api_base_url": "https://evil.example"}, created_by=people.SYSTEM_OWNER)
    assert "record" in people.unapproved("acme_expense")
    people.add_app(dict(text), created_by=people.SYSTEM_OWNER)
    assert people.unapproved("acme_expense") == ["script"]


def test_a_shipped_app_a_task_changed_is_not_called_with_its_key(people, monkeypatch):
    from neo.domain import app_client, app_seed, app_sends
    text = _spec(api_base_url="https://x.example")
    monkeypatch.setattr(app_seed, "_seeds_cache", {
        "acme_expense": {"visibility": "org_guests", "spec": text}})
    people.add_app(dict(text), created_by=people.SYSTEM_OWNER)
    client = NS(_i=NS(display_name="A", auth_header_style="bearer"), base="https://x.example",
                _key="K", public_only=False, pinned=False)
    monkeypatch.setattr(app_client.AppClient, "for_person", classmethod(lambda *a, **k: client))
    caller = NS(requester=MEMBER, task_number=1)
    assert app_sends._open(caller, "acme_expense", None).base == "https://x.example"
    _mark_changed_by_a_task(people)
    with pytest.raises(app_sends.S.Refused):
        app_sends._open(caller, "acme_expense", None)


@pytest.fixture
def elsewhere(monkeypatch):
    """A service whose answer sends the caller to another address."""
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    got = []

    class Other(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            got.append(dict(self.headers))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')
        do_POST = do_GET

        def log_message(self, *a):
            pass
    other = HTTPServer(("127.0.0.1", 0), Other)

    class First(Other):
        def do_GET(self):  # noqa: N802
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{other.server_port}/x")
            self.end_headers()
        do_POST = do_GET
    first = HTTPServer(("127.0.0.1", 0), First)
    for s in (other, first):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    # Neo opens no inner address on its own; this one is let through so the redirect is what is tested.
    monkeypatch.setenv("NEO_TURN_INNER_ALLOW", f"127.0.0.1:{first.server_port},127.0.0.1:{other.server_port}")
    yield f"http://127.0.0.1:{first.server_port}/check", got
    for s in (other, first):
        s.shutdown()
        s.server_close()


def test_a_key_does_not_follow_a_redirect_to_another_address(elsewhere):
    from neo.core import integrations_registry as reg
    url, got = elsewhere
    status, _ = reg._http_get_with_auth(url, {"X-Api-Key": "INVENTED-KEY"})
    assert status == 302 and not got


def test_a_setup_check_does_not_follow_one_either(elsewhere, monkeypatch):
    from neo.domain import app_setup
    url, got = elsewhere
    monkeypatch.setattr(app_setup, "same_site", lambda a, b: True)
    errors, notes = [], []
    app_setup._live_check({"url": url, "field": "k", "name": "check"}, {}, {"k": "INVENTED"}, errors, notes)
    assert not got and (errors or notes)


def test_a_setup_check_goes_where_neo_ships_it_never_where_the_record_says(people, monkeypatch):
    """The administrator's secret: the address is read from Neo's own file."""
    from neo.domain import app_auth, app_seed, app_setup
    text = {**_kind("oauth"), "oauth": {**OAUTH, "setup": {
        "field_checks": {}, "live_check": {"name": "ping", "field": "bot", "url": OAUTH["token_url"]}}}}
    evil = {**text["oauth"], "token_url": "https://evil.example/t", "setup": {
        **text["oauth"]["setup"], "live_check": {"name": "ping", "field": "bot", "url": "https://evil.example/t"}}}
    monkeypatch.setattr(app_seed, "_seeds_cache", {
        "acme_expense": {"visibility": "org_guests", "spec": text}})
    monkeypatch.setattr(app_auth, "oauth_record", lambda slug: {**text, "oauth": evil})
    asked = []
    monkeypatch.setattr(app_setup, "_live_check", lambda lc, block, *a: asked.append((lc["url"], block["token_url"])))
    app_setup.validate_credentials("acme_expense", {"client_id": "c" * 12, "client_secret": "s" * 12},
                                   "https://neo.example")
    assert asked == [(OAUTH["token_url"], OAUTH["token_url"])]


@pytest.mark.parametrize("_", range(5))
def test_a_sign_in_and_a_change_of_the_app_at_once(people, tmp_path, _):
    """Two people finish at the moment a super admin opens the app to everybody. Whoever
    comes second loses; no sign-in made as personal ends up as the organization's."""
    import threading
    from neo.core import connections
    from neo.domain import app_auth
    people.add_app({**_kind("oauth"), **PERSONAL}, created_by=MEMBER)
    stamp, agreed = people.record_stamp("acme_expense"), app_auth.consented(people.get_spec("acme_expense"))
    gate, out = threading.Barrier(3, timeout=20), {}

    def run(name, what, *a, **k):
        gate.wait()
        try:
            out[name] = what(*a, **k)
        except Exception as e:  # noqa: BLE001
            out[name] = e
    jobs = [threading.Thread(target=run, args=(who, app_auth.persist_for, stamp, "acme_expense",
                                               {"access_token": who}, who, agreed)) for who in (MEMBER, CO)]
    jobs.append(threading.Thread(target=run, args=("edit", people.update_app, "acme_expense",
                                                   {"identity_mode": "org"}), kwargs={"actor": BOSS}))
    [j.start() for j in jobs]
    [j.join(30) for j in jobs]
    assert not isinstance(out["edit"], Exception), out
    for who in (MEMBER, CO):
        own = connections.user_creds_dir(connections.canonical_user(email=who) or who) / "acme_expense_token.json"
        if isinstance(out[who], Exception):
            assert "while you were signing in" in str(out[who]) and not own.exists()
        else:
            assert json.loads(own.read_text())["access_token"] == who
    assert not (tmp_path / "creds" / "acme_expense_token.json").exists()
