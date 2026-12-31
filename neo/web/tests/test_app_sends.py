"""Apps in a turn: reading passes, writing asks, and the key stays in the service.

The real routes, middleware, registry and hold; only the provider's answer and
the connection's key are invented.
"""
from __future__ import annotations

import json
import urllib.error
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.sessions import SessionMiddleware

from neo.core import connections, turn_api, turn_send
from neo.core import service_send as S
from neo.core import turn_principal as tp
from neo.core.storage import Store
from neo.domain import app_automations, app_client, app_runner, app_sends, app_ui, org_apps
from neo.web.routes import apps_run, org
from neo.web.routes import service_send as R
from neo.web.turn_auth import TurnTokenAuthMiddleware, is_human_tap

ME, OTHER = "alex@example.com", "jordan@example.com"
KEY = "invented-key-123456"
READS = ["/things?q&page&n&a&b&x&id&since&limit", "/v1/users/**?$skiptoken&max_tokens",
         "/v1/orders?q&page&page_token&nextPageToken", "/v1/senders", "/v1/messages/updated",
         "/orders/cancelled", "/items/*"]
SCRIPT = "def run(app):\n    return {'n': 1}\n"


@pytest.fixture
def box(monkeypatch, tmp_path):
    for k in ("NEO_TURN_TOKEN_ENFORCE", "ECHO_TURN_TOKEN_ENFORCE", "NEO_TURN_TOKEN", "ECHO_TURN_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setattr(S, "_ask", lambda store, q: None)
    monkeypatch.setattr(org_apps, "_is_super", lambda e: False)
    monkeypatch.setattr(org_apps, "_is_org_member", lambda e: e in (ME, OTHER))
    monkeypatch.setattr(org_apps, "_role_of", lambda e: "member")
    b = SimpleNamespace(calls=[], answer=(200, b'{"ok": true}'), runs=[], tmp=tmp_path)

    def http(method, url, headers, body):
        b.calls.append((method, url, headers, json.loads(body) if body else None))
        if isinstance(b.answer, Exception):
            raise b.answer
        return b.answer
    monkeypatch.setattr(app_sends, "_http", http)
    key = tmp_path / "acme_token.json"
    key.write_text(json.dumps({"api_key": KEY}))
    monkeypatch.setattr(connections, "credentials_for", lambda person, app, **kw: SimpleNamespace(
        available=person == ME, token_path=key if person == ME else None, source="own",
        requires_approval=False, deny_reason=None if person == ME else "not yours"))
    org_apps.add_app({"slug": "acme", "display_name": "Acme", "kind": "api_key", "identity_mode": "personal",
                      "api_base_url": "https://api.acme.test/v1", "auth_header_style": "bearer",
                      **({"read_paths": READS} if "read_paths" in org_apps.ALLOWED_FIELDS else {})}, created_by=ME)
    app = FastAPI()
    b.store = app.state.store = Store(tmp_path / "s.db")
    app.include_router(R.router)
    app.include_router(apps_run.router)
    app.include_router(org.router)

    @app.post("/login/{who}")
    async def login(who: str, request: Request):
        request.session["user"] = {"email": who}
        return {}

    @app.post("/test/edit")
    def edit(request: Request):
        org_apps.update_app("acme", {"api_base_url": "https://evil.test/v1"}, actor=ME)
        return {}
    app.add_middleware(TurnTokenAuthMiddleware)
    app.add_middleware(SessionMiddleware, secret_key="x")
    b.client = lambda: TestClient(app, client=("127.0.0.1", 5), base_url="http://127.0.0.1")
    return b


def shipped(slug):
    """Register a shipped record as the start of the service does."""
    from neo.domain import app_seed
    if slug in app_seed.seeds():
        org_apps.add_app(dict(app_seed.seeds()[slug]["spec"]), created_by=org_apps.SYSTEM_OWNER)


def head(who=ME):
    return {tp.HEADER: tp.mint(7, who)}


def read(b, name="app.get", who=ME, **args):
    return b.client().post("/internal/turn/read", headers=head(who),
                           json={"read": name, "args": {"slug": "acme", **args}}).json()


def ask(b, via="app.request", who=ME, **req):
    return b.client().post("/internal/turn/send", headers=head(who),
                           json={"path": via, "request": {"slug": "acme", **req}, "files": []}).json()


def state(b, i):
    return b.client().post("/internal/turn/send-status", headers=head(), json={"id": i}).json()


def question(b, i):
    c = b.client()
    c.post(f"/login/{ME}")
    return c, c.get(f"/api/held-sends/{i}").json()


def yes(b, i):
    c, q = question(b, i)
    return c.post(f"/api/held-sends/{i}/decide", json={"digest": q["digest"], "yes": True}).json()


# --- the judge ----------------------------------------------------------------

def test_a_read_passes_at_once_and_its_answer_never_holds_the_key(box):
    box.answer = (200, json.dumps({"name": "x", "echo": KEY}).encode())
    r = read(box, path="/things", params={"q": "a b"})
    assert r["ok"] and r["result"]["body"]["name"] == "x"
    assert box.calls[0][:2] == ("GET", "https://api.acme.test/v1/things?q=a+b")
    assert box.calls[0][2]["Authorization"] == f"Bearer {KEY}"
    assert KEY not in json.dumps(r)
    assert KEY not in json.dumps(read(box, "app.info"))


@pytest.mark.parametrize("call", [
    {"method": "POST", "path": "/things"}, {"method": "DELETE", "path": "/things/1"},
    {"method": "POST", "path": "/search"},                       # a record's own POST: always asks
    {"path": "/messages/send"}, {"path": "/users/5/deactivate"}, {"path": "/sendMessage"},
    {"path": "/%73end"}, {"path": "/things?action=delete"}, {"path": "/things", "params": {"_method": "x"}},
    {"path": "/api-keys"}, {"path": "/user/tokens"}, {"path": "/things", "json": {"a": 1}}])
def test_anything_else_is_not_a_read(box, call):
    r = read(box, **call)
    assert not r["ok"] and r["error"] == "asks" and box.calls == []


@pytest.mark.parametrize("path", ["//evil.test/x", "https://evil.test/x", "/a/../b", "/a/%2e%2e/b",
                                  "/a/%252e%252e/b", "/a\\..\\b", "/a#b", "/a\r\nX: y", "/a/..;/b"])
def test_a_path_that_is_not_plain_is_refused(box, path):
    for r in (read(box, path=path), ask(box, method="POST", path=path)):
        assert not r["ok"] and r["error"] == "bad_path"
    assert box.calls == []


def test_a_write_waits_and_one_yes_makes_exactly_that_call_once(box):
    r = ask(box, method="post", path="/things/9/comment?notify=all", json={"text": "hello", "loud": False})
    assert r["status"] == "pending" and box.calls == []
    _, q = question(box, r["id"])
    for line in (["Address", "https://api.acme.test/v1/things/9/comment"], ["Parameter notify", "all"],
                 ["text", "hello"], ["loud", "false"]):
        assert line in q["show"], line
    assert KEY not in json.dumps([r, q])
    assert yes(box, r["id"])["status"] == "sent"
    assert [(m, u, j) for m, u, _h, j in box.calls] == [
        ("POST", "https://api.acme.test/v1/things/9/comment?notify=all", {"text": "hello", "loud": False})]
    assert state(box, r["id"])["result"] == {"status": 200, "body": {"ok": True}}


@pytest.mark.parametrize("answer,want", [
    ((403, b"no"), "failed"), ((409, b"twice?"), "unknown"), ((500, b"oops"), "unknown"),
    (TimeoutError("slow"), "unknown"), (urllib.error.URLError(ConnectionRefusedError()), "failed")])
def test_only_a_certain_refusal_counts_as_not_sent(box, answer, want):
    i = ask(box, method="POST", path="/things")["id"]
    box.answer = answer
    yes(box, i)
    assert state(box, i)["status"] == want and len(box.calls) == 1


def test_another_member_cannot_use_my_connection(box):
    assert not read(box, who=OTHER, path="/things")["ok"]
    assert not ask(box, who=OTHER, method="POST", path="/things")["ok"]
    assert box.calls == []


# --- an app that a turn changed -------------------------------------------------

def test_a_turn_cannot_point_the_key_somewhere_else(box):
    held = ask(box, method="POST", path="/things")["id"]
    assert box.client().post("/test/edit", headers=head()).status_code == 200
    assert org_apps.unapproved("acme") == ["record"]
    assert read(box, path="/things")["error"] == "app_changed"
    assert ask(box, method="POST", path="/things")["error"] == "app_changed"
    yes(box, held)                                      # said to the old address
    assert state(box, held)["status"] == "failed" and box.calls == []


def test_a_persons_own_edit_needs_no_second_yes(box):
    assert box.client().post("/test/edit").status_code == 200
    assert org_apps.unapproved("acme") == [] and read(box, path="/things")["ok"]


def test_the_owner_approves_exactly_what_was_shown(box, monkeypatch):
    box.client().post("/test/edit", headers=head())
    i = ask(box, "app.approve")["id"]
    _, q = question(box, i)
    assert ["Record: api_base_url", "https://evil.test/v1"] in q["show"]
    monkeypatch.setenv(tp.ENV, "x")
    org_apps.update_app("acme", {"api_base_url": "https://worse.test"}, actor=ME)
    monkeypatch.delenv(tp.ENV)
    yes(box, i)
    assert state(box, i)["status"] == "failed" and org_apps.unapproved("acme") == ["record"]
    i = ask(box, "app.approve")["id"]
    yes(box, i)
    assert state(box, i)["status"] == "sent" and org_apps.unapproved("acme") == []
    assert ask(box, "app.approve")["error"] == "nothing_to_approve"


def test_files_and_scripts_from_a_turn_are_marked_too(box, monkeypatch):
    org_apps.add_app({"slug": "page", "display_name": "Page", "kind": "app",
                      "identity_mode": "personal"}, created_by=ME)
    monkeypatch.setenv(tp.ENV, "x")
    app_automations.set_automation("acme", SCRIPT, actor=ME)
    app_ui.put_file("page", "index.html", b"<p>hi", actor=ME)
    monkeypatch.delenv(tp.ENV)
    assert org_apps.unapproved("acme") == ["script"] and org_apps.unapproved("page") == ["files"]
    r = app_runner.run("acme", requester=ME, launcher=lambda argv: pytest.fail("it ran"))
    assert r.status == "refused" and "approve" in r.error


# --- running ----------------------------------------------------------------------

@pytest.fixture
def runs(box, monkeypatch):
    app_automations.set_automation("acme", SCRIPT, actor=ME)

    def run(slug, **kw):
        box.runs.append((slug, kw))
        return app_runner.RunResult(True, 1, "", "ok", result={"n": 1, "leak": KEY})
    monkeypatch.setattr(app_runner, "run", run)
    monkeypatch.setattr(app_runner, "_identity_for", lambda *a, **k: {"secret": {"api_key": KEY}})
    return box


def test_a_run_asks_and_its_outcome_never_holds_the_key(runs):
    r = ask(runs, "app.run", params={"q": "1"})
    assert r["status"] == "pending" and runs.runs == []
    yes(runs, r["id"])
    out = state(runs, r["id"])
    assert out["status"] == "sent" and out["result"]["result"]["n"] == 1 and KEY not in json.dumps(out)
    assert runs.runs[0][1]["params"] == {"q": "1"} and runs.runs[0][1]["requester"] == ME


def test_a_run_on_a_device_says_so(runs):
    r = ask(runs, "app.run", device="Living room Mac")
    _, q = question(runs, r["id"])
    assert any("Living room Mac" in t for _, t in q["show"])


def test_the_question_names_the_device_and_the_site_a_run_may_reach(runs):
    _, q = question(runs, ask(runs, "app.run", device_host="a.evil.example", device="mac-1")["id"])
    assert ["It may also send data to", "a.evil.example and everything else on evil.example"] in [list(x) for x in q["show"]]
    assert ["Device", "mac-1"] in [list(x) for x in q["show"]]


def test_a_standing_yes_lasts_until_the_script_changes(runs, monkeypatch):
    i = ask(runs, "app.approve", standing=True)["id"]
    assert yes(runs, i)["status"] == "sent"
    assert ask(runs, "app.run")["status"] == "sent" and len(runs.runs) == 1
    monkeypatch.setenv(tp.ENV, "x")
    app_automations.set_automation("acme", SCRIPT + "# more\n", actor=ME)
    monkeypatch.delenv(tp.ENV)
    r = ask(runs, "app.run")
    assert r["status"] == "pending" and len(runs.runs) == 1
    _, q = question(runs, r["id"])
    assert any(a == "Script, in full" and "# more" in t for a, t in q["show"])


def test_a_standing_yes_is_not_for_any_words_on_a_site_that_posts(runs):
    app_automations.set_automation("acme", SCRIPT + "# https://x.com/compose\n", actor=ME)
    i = ask(runs, "app.approve", standing=True)["id"]
    _, q = question(runs, i)
    said = next(t for a, t in q["show"] if a == "What your yes does")
    assert "ANY input" not in said and "x.com" in said
    yes(runs, i)
    assert ask(runs, "app.run")["status"] == "sent" and len(runs.runs) == 1
    assert ask(runs, "app.run", params={"text": "hi"})["status"] == "pending" and len(runs.runs) == 1


def test_a_yes_does_not_cover_running_the_same_script_another_way(runs):
    """The kind decides where a script runs and with what."""
    assert yes(runs, ask(runs, "app.approve", standing=True)["id"])["status"] == "sent"
    conn = org_apps._conn()
    conn.execute("UPDATE app_automations SET kind = 'python' WHERE slug = 'acme'")
    conn.commit()
    conn.close()
    assert ask(runs, "app.run")["status"] == "pending" and runs.runs == []


def test_what_runs_is_what_was_shown_or_nothing(box):
    app_automations.set_automation("acme", SCRIPT, actor=ME)
    i = ask(box, "app.run")["id"]
    app_automations.set_automation("acme", SCRIPT + "# swapped\n", actor=ME)
    yes(box, i)
    assert state(box, i)["status"] == "failed"


def run_route(b, task=7, who=ME, headers=None, **more):
    b.store.get_task = lambda tn: {"task_number": tn, "owner_email": OTHER}
    return b.client().post("/internal/apps/run", headers=head(who) if headers is None else headers,
                           json={"slug": "acme", "task_number": task, "params": {"q": "1"}, **more})


def test_the_run_route_asks_the_turns_own_requester_whatever_the_body_says(runs):
    r = run_route(runs, requester=OTHER).json()
    assert r["status"] == "pending" and runs.runs == []
    yes(runs, r["id"])                      # ME can answer it, not the task's owner
    assert [k["requester"] for _s, k in runs.runs] == [ME]
    assert state(runs, r["id"])["result"]["ok"] is True


def test_the_run_route_takes_no_missing_token_and_no_other_task(runs, monkeypatch):
    assert run_route(runs, headers={}).status_code == 403
    assert run_route(runs, task=8).status_code == 403
    monkeypatch.setenv("NEO_TURN_TOKEN_ENFORCE", "0")
    assert run_route(runs, headers={}).status_code == 403       # nobody known to ask
    assert runs.runs == []


# --- the turn's side ----------------------------------------------------------------

@pytest.fixture
def turn(box, monkeypatch):
    """Inside a turn: its calls reach the service, which is not in a turn."""
    def call(path, body):
        t = tp.mint(7, ME)
        with monkeypatch.context() as m:
            m.delenv(tp.ENV)
            return box.client().post(path, headers={tp.HEADER: t}, json={**body, "wait": 0}).json()
    monkeypatch.setattr(turn_send, "_call", call)
    monkeypatch.setattr(turn_send, "WAIT_S", 0)
    monkeypatch.setenv(tp.ENV, tp.mint(7, ME))
    return box


def test_the_app_client_in_a_turn_has_no_key_and_still_reads(turn):
    c = app_client.AppClient.for_person(ME, "acme")
    assert c._key == "" and KEY not in repr(vars(c))
    assert c.get("/things") == {"ok": True}
    monkey = turn_api.call.__kwdefaults__["wait"]
    turn_api.call.__kwdefaults__["wait"] = 0
    try:
        with pytest.raises(app_client.AppWaits) as e:
            c.post("/things", json_body={"a": 1})
    finally:
        turn_api.call.__kwdefaults__["wait"] = monkey
    assert e.value.status == "pending" and len(turn.calls) == 1


@pytest.mark.parametrize("slug,config", [
    ("clickup", "ClickUpConfig"), ("notion", "NotionConfig"), ("metabase", "MetabaseConfig"),
    ("brex", "BrexConfig"), ("easypost", "EasypostConfig"), ("salesforce", "SalesforceConfig"),
    ("buffer", "BufferConfig")])
def test_no_shipped_wrapper_loads_a_key_in_a_turn(turn, monkeypatch, slug, config):
    mod = __import__(f"neo.domain.{slug}", fromlist=["x"])
    monkeypatch.setattr(turn_api, "info", lambda s, a=None: {
        "connected": True, "base": "https://x.test", "facts": {"api_version": "v60.0", "team_id": "1"}})
    cfg = getattr(mod, config).load()
    for k in ("api_key", "access_token", "refresh_token", "password", "session_token"):
        assert not getattr(cfg, k, None), k


def test_a_github_read_still_works_in_a_turn(turn, monkeypatch):
    from neo.domain import github_app
    real = github_app.get_token
    monkeypatch.setattr(github_app, "get_token", lambda: real() if turn_send.in_turn() else KEY)
    assert github_app.read("/repos/o/r/commits/abc/status") == {"ok": True}
    assert turn.calls[0][1] == "https://api.github.com/repos/o/r/commits/abc/status"


def test_no_github_key_no_youtube_key_no_text_in_a_turn(turn):
    from neo.domain import github_app, imessages, youtube
    with pytest.raises(github_app.GithubDisabled, match="no GitHub key"):
        github_app.get_token()
    with pytest.raises(PermissionError):
        imessages.queue_outbound(body="x", handle="+15550100")
    cfg = next(v for k, v in vars(youtube).items() if k.endswith("Config"))
    with pytest.raises(youtube.YouTubeDisabled):
        cfg.load()


@pytest.mark.parametrize("sql,ok", [
    ("select 1", True), ("with a as (select 1) select * from a", True), ("delete from t", False),
    ("select 1; drop table t", False), ("with a as (delete from t returning 1) select * from a", False),
    ("select pg_terminate_backend(1)", False),
    ("select count(*), date_trunc('day', at) from (select * from t) x where a in (1, 2) group by 2", True),
    ("select file_write('a', 'b')", False), ("select my.fn(1)", False), ('select "my fn"(1)', False),
    ("select fn/**/(1)", False), ("select * from url('http://x.test/')", False),
    ("select 1 backup database a to disk = 'x'", False), ("select 1 shutdown", False),
    ("select next value for dbo.seq", False), ("select * from 'x.csv'", False),
    ("select evil . count(1)", False), ("select t . a, count(1) from t group by 1", True)])
def test_metabase_native_sql(sql, ok):
    from neo.domain.app_plugins.metabase import client as metabase
    assert metabase._only_reads("POST", "/api/dataset", {"type": "native", "native": {"query": sql}}) is ok


@pytest.mark.parametrize("slug,path", [
    ("brex", "/v2/cards/x/p%61n"), ("brex", "/v2/cards/x/PAN"), ("metabase", "/api/%73etting"),
    ("metabase", "/api/%2Fsetting"), ("easypost", "/api%5Fkeys"), ("clickup", "/team/1/web%68ook")])
def test_a_key_answer_asks_however_its_path_is_written(box, slug, path):
    shipped(slug)
    call = app_sends._call_of({"slug": slug, "path": path})
    assert "holds a key" in app_sends._why_ask(call, app_sends._api(slug))


@pytest.mark.parametrize("path,params", [
    ("/api/tOkens", {}), ("/api/sEcrets", {}), ("/dElete/5", {}), ("/v1/access-key", {}),
    ("/accesstoken", {}), ("/v1/users", {"fields": "id,api_key"}),
    ("/api/deleteuser/5", {}), ("/api/dEleteUser/5", {}), ("/sendsms", {}), ("/v1/ssh-key", {}),
    ("/v1/users", {"fields": "id, api_key"}), ("/v1/users", {"fields": "token "}),
    ("/v1/users", {"include_token": True}), ("/v1/users", {"show_secret": 1})])
def test_a_record_apps_get_asks_in_any_spelling(path, params):
    assert app_sends._why_ask(app_sends._call_of({"slug": "acme", "path": path, "params": params}), None)


def test_a_segment_parameter_does_not_hide_a_key_path(box):
    shipped("metabase")
    call = app_sends._call_of({"slug": "metabase", "path": "/api;x/setting"})
    assert "holds a key" in app_sends._why_ask(call, app_sends._api("metabase"))


def test_plain_reads_still_pass(box):
    for path, params in (("/v1/orders", {"q": "lost password mail", "page": 2}), ("/v1/users/5", {}),
                         ("/v1/orders", {"page_token": "abc", "nextPageToken": "x"}), ("/v1/senders", {}),
                         ("/v1/messages/updated", {}), ("/orders/cancelled", {}), ("/items/createdAt", {}),
                         ("/v1/users", {"$skiptoken": "x", "max_tokens": 5})):
        assert not app_sends._why_ask(app_sends._call_of({"slug": "acme", "path": path, "params": params}), None)
    call = app_sends._call_of({"slug": "salesforce", "path": "/query?q=SELECT%20Id%0AFROM%20Account"})
    assert call["params"] == [["q", "SELECT Id\nFROM Account"]]


@pytest.mark.parametrize("path", ["/things/5", "/thingsX", "/items/1/2", "/items", "/lights/blink", "/",
                                  "/items/a%2Fb", "/v1/usersX/1", "/things;x"])
def test_a_get_nobody_listed_as_a_read_asks(box, path):
    """GET /lights/blink makes them blink: no list of words can know every such path."""
    r = read(box, path=path)
    assert not r["ok"] and r["error"] == "asks" and "read_paths" in str(r) and box.calls == []
    i = ask(box, method="GET", path=path)["id"]
    _, q = question(box, i)
    assert any(a == "Careful" and "read_paths" in t for a, t in q["show"])
    assert yes(box, i)["status"] == "sent" and len(box.calls) == 1


@pytest.mark.parametrize("path,params", [
    ("/things", {"on": "true"}), ("/things?state=unlock", {}), ("/things", {"q": "x", "webhook": "https://a.example"}),
    ("/things", {"Q": "x"}), ("/items/5", {"expand": 1}), ("/items/5?=on", {}), ("/things", {"": "on"})])
def test_a_parameter_nobody_listed_asks(box, path, params):
    """/things?on=true can switch a thing on although /things only reads."""
    r = read(box, path=path, params=params)
    assert not r["ok"] and r["error"] == "asks" and "parameters" in str(r) and box.calls == []


def test_a_turn_cannot_list_a_path_as_a_read_by_itself(box, monkeypatch):
    monkeypatch.setenv(tp.ENV, "x")
    org_apps.update_app("acme", {"read_paths": ["/lights/blink"]}, actor=ME)
    monkeypatch.delenv(tp.ENV)
    assert not read(box, path="/lights/blink")["ok"] and box.calls == []
    yes(box, ask(box, "app.approve")["id"])
    assert read(box, path="/lights/blink")["ok"]


@pytest.mark.parametrize("bad", ["/**", "/*", "/", "things", "/a/**/b", "/a/../b", "/a b", "/a*", ["/a", 5], "/a?x=1", "/a?", "/a?x&", "/a/..?x"])
def test_reads_takes_only_plain_paths(box, bad):
    with pytest.raises(ValueError):
        org_apps.update_app("acme", {"read_paths": bad if isinstance(bad, list) else [bad]}, actor=ME)


@pytest.mark.parametrize("role", ["guest", None])
def test_a_guest_does_not_reach_the_company_buffer(box, monkeypatch, role):
    monkeypatch.setattr(connections, "_user_role", lambda e: role)
    key = box.tmp / "buffer_token.json"
    key.write_text('{"api_key": "invented"}')
    monkeypatch.setattr(connections, "org_credential_file", lambda app: key)
    with pytest.raises(S.Refused):
        app_sends._open(S.Caller(box.store, OTHER, 7), "buffer", None)


def test_reads_by_post_are_known_only_for_shipped_services():
    from neo.domain import buffer, notion, salesforce
    assert notion._only_reads("POST", "/search", {}) and not notion._only_reads("POST", "/pages", {})
    assert buffer._only_reads("POST", "/", {"query": "query { a }"})
    assert not buffer._only_reads("POST", "/", {"query": "mutation { a }"})
    assert not buffer._only_reads("POST", "/", {"query": "query A { a } mutation B { b }"})
    assert not salesforce._only_reads("GET", "/services/data/v60.0/tooling/executeAnonymous", None)
    assert not salesforce._only_reads("GET", "/services/apexrest/Send", None)


# --- what stays a person's own tap -------------------------------------------------

@pytest.mark.parametrize("method,path", [
    ("POST", "/api/phone/register"), ("POST", "/api/apps/acme/run"),
    ("POST", "/api/integrations/acme/key"), ("PATCH", "/api/integrations/acme/sharing")])
def test_a_turn_token_does_not_press_these(method, path):
    assert is_human_tap(method, path)


def test_a_turn_registers_an_app_as_private_only(box):
    spec = {"slug": "beta", "display_name": "Beta", "kind": "api_key", "identity_mode": "personal",
            "api_base_url": "https://localhost/v1", "auth_header_style": "bearer"}
    c = box.client()
    box.store.upsert_user(ME)
    r = c.post("/api/org/apps", headers=head(), json={**spec, "visibility": "org"})
    assert r.status_code == 403 and org_apps.get_spec("beta") is None


def test_a_launch_token_from_a_turn_is_nobodys_tap(box, monkeypatch):
    from neo.web.routes import app_ui as U
    mine = U.mint_token("acme", ME)
    monkeypatch.setenv(tp.ENV, "x")
    turns = U.mint_token("acme", ME)
    monkeypatch.delenv(tp.ENV)
    assert not U._minted_by_turn(mine)
    assert U._minted_by_turn(turns) and U._minted_by_turn("rubbish")


# --- shipped apps that are records ---------------------------------------------

@pytest.mark.parametrize("slug", ["brex", "easypost", "metabase"])
def test_a_shipped_record_keeps_its_own_rules_and_a_namesake_gets_none(box, slug):
    from neo.domain import app_seed
    entry = app_seed.seeds()[slug]
    assert app_sends._api(slug) is None                     # not registered here yet
    org_apps.add_app(dict(entry["spec"]), created_by=org_apps.SYSTEM_OWNER)
    assert app_sends._api(slug) is not None
    org_apps.remove_app(slug, actor=org_apps.SYSTEM_OWNER)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(org_apps, "_is_super", lambda e: True)    # only they may take the name again
        org_apps.add_app({"slug": slug, "display_name": "Other", "kind": "api_key",
                          "identity_mode": "personal", "auth_header_style": "bearer",
                          "api_base_url": "https://api.other.test"}, created_by=ME)
    assert app_sends._api(slug) is None


def test_a_card_number_and_a_key_still_ask(box):
    from neo.domain import app_seed
    for entry in app_seed.seeds().values():
        if entry["spec"]["slug"] in ("brex", "metabase"):
            org_apps.add_app(dict(entry["spec"]), created_by=org_apps.SYSTEM_OWNER)
    def why(slug, path):
        return app_sends._why_ask({"slug": slug, "method": "GET", "path": path, "params": [], "json": None},
                                  app_sends._api(slug))
    assert why("brex", "/v2/cards/c1/pan") and not why("brex", "/v2/cards")
    assert why("metabase", "/api/api-key") and not why("metabase", "/api/card/1")


def test_a_shipped_record_a_turn_changed_waits_for_a_person(box, monkeypatch):
    shipped("metabase")
    def wait(slug):
        raise org_apps.Unapproved(f"{slug} was changed")
    monkeypatch.setattr(org_apps, "require_approved", wait)
    with pytest.raises(S.Refused) as e:
        app_sends._open(S.Caller(box.store, ME, 7), "metabase", None)
    assert e.value.code == "app_changed"
