"""app_reads: an app reads only what its record names, only with a yes that
still fits the app, and never holds a key."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.request
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.usefixtures("settings_there")

_REPO = Path(__file__).resolve().parents[2]
BOSS, MATE, GUEST = "boss@example.com", "mate@example.com", "guest@example.net"

MINE = [{"name": "tickets", "app": "desk", "paths": ["/list/*/task"]}]
ORG = [{"name": "inbox", "app": "desk", "paths": ["/users/help@example.com/messages"], "as": "org"},
       {"name": "warehouse", "app": "desk", "queries": True},
       {"name": "usage", "ledger": "model_spend"},
       {"name": "alert", "notify": ["me", MATE, GUEST]}]
SCRIPT = '''
def run(app):
    if app.params.get("saved"):
        return {"before": app.saved("latest")}
    return {"n": app.fetch("tickets", "/list/42/task", page=1)["n"]}
'''


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("ECHO_APP_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("NEO_HOME", str(_REPO))
    import importlib

    from neo.core import app_plugins
    from neo.domain import app_automations, app_egress_proxy, app_reads, app_runner, org_apps
    for m in (org_apps, app_automations, app_egress_proxy, app_runner, app_reads):
        importlib.reload(m)
    supers = {BOSS}
    monkeypatch.setattr(org_apps, "_is_super", lambda e: e in supers)
    # The launcher below is a stand-in, so the sandbox account need not exist here.
    monkeypatch.setattr("neo.domain.app_runner.run_user", lambda: ("neo-apps", True))
    monkeypatch.setattr(org_apps, "_is_org_member", lambda e: e in (BOSS, MATE))
    monkeypatch.setattr(org_apps, "_role_of", lambda e: "guest" if e == GUEST else "member")
    calls = []
    hooks = {
        "read": lambda who, path, params: calls.append((who, path, params)) or {"n": 7},
        "read_org": lambda path, params, *, person: calls.append(("org", path, params, person)) or {"value": []},
        "analytics_query": lambda db, sql: calls.append((db, sql)) or {"columns": [], "rows": []}}
    monkeypatch.setattr(app_plugins, "hook",
                        lambda slug, name: hooks.get(name) if slug == "desk" else None)

    def make(slug, reads, owner=MATE, **more):
        org_apps.add_app({"slug": slug, "display_name": slug, "kind": "app", "identity_mode": "org",
                          "reads": reads,
                          "permissions": ["connections"], **more}, created_by=owner)
        app_automations.set_automation(slug, SCRIPT, actor=owner, kind="python")

    def reader(slug, who):
        return app_reads.reader_for(slug, org_apps.get_spec(slug),
                                    app_automations.get_automation(slug), who)

    def sandbox(argv):
        d = Path([a for a in argv if a.startswith("BindPaths=")][0].split("=", 1)[1])
        return subprocess.run([sys.executable, str(_REPO / "neo/domain/app_harness.py")],
                              env={**os.environ, "ECHO_APP_RUN_DIR": str(d)},
                              capture_output=True, text=True, timeout=60)
    return SimpleNamespace(oa=org_apps, st=app_automations, reads=app_reads, run=app_runner.run,
                           make=make, reader=reader, calls=calls, supers=supers, sandbox=sandbox)


@pytest.mark.parametrize("bad", [
    "x", [1], [{"name": "a b", "app": "desk", "paths": ["/x"]}], [{"name": "ab", "app": "desk"}],
    [{"name": "ab", "app": "desk", "paths": ["x"]}], [{"name": "ab", "app": "desk", "paths": ["/a//b"]}],
    [{"name": "ab", "app": "desk", "paths": ["/a/../b"]}], [{"name": "ab", "app": "desk", "paths": ["/*"]}],
    [{"name": "ab", "app": "desk", "paths": ["/a?x=1"]}], [{"name": "ab", "app": "desk", "paths": ["/a%2fb"]}],
    [{"name": "ab", "app": "desk", "paths": ["/a"], "as": "boss"}],
    [{"name": "ab", "app": "desk", "queries": "yes"}], [{"name": "ab", "app": "desk", "queries": True, "as": "me"}],
    [{"name": "ab", "ledger": "salaries"}], [{"name": "ab", "notify": ["everyone"]}],
    [{"name": "ab", "app": "desk", "paths": ["/a"], "queries": True}], MINE + MINE,
])
def test_a_bad_declaration_is_refused(world, bad):
    assert world.reads.validate_reads(bad)
    with pytest.raises(ValueError, match="^reads"):
        world.make("mine", bad)


def test_the_script_gets_the_answer_and_the_result_of_its_last_run(world):
    world.make("mine", MINE, schedule={"every": "hourly", "writes": {
        "app": "mine", "key": "latest", "scope": "shared"}})
    r = world.run("mine", requester=MATE, launcher=world.sandbox)
    assert r.status == "script_error" and "not switched that on" in r.error.replace("\n", " ")
    world.oa.grant_permission("mine", "connections", actor=MATE)
    r = world.run("mine", requester=MATE, launcher=world.sandbox)
    assert r.ok and r.result == {"n": 7}, r.error
    assert world.calls == [(MATE, "/list/42/task", {"page": 1})]
    from neo.domain import app_ui
    app_ui.data_put("mine", "latest", json.dumps({"n": 6}), scope="shared", viewer=MATE)
    r = world.run("mine", requester=MATE, launcher=world.sandbox, params={"saved": True})
    assert r.result == {"before": {"n": 6}}, r.error


def test_a_yes_ends_when_the_script_or_the_record_changes(world):
    world.make("mine", MINE)
    yes = lambda: world.oa.grant_permission("mine", "connections", actor=MATE)  # noqa: E731
    has = lambda: world.oa.has_permission("mine", "connections")                # noqa: E731
    yes(); assert has() and world.reader("mine", MATE)
    world.oa.update_app("mine", {"display_name": "Nicer name"}, actor=MATE)
    assert has(), "a name changes nothing about what is read"
    world.st.set_automation("mine", SCRIPT + "\n# more\n", actor=MATE, kind="python")
    assert not has() and world.reader("mine", MATE) is None
    assert world.oa.pending_permissions("mine") == ["connections"]
    assert world.oa.permission_state("mine")[0]["granted"] is False
    for change in ({"egress_domains": ["elsewhere.example"]},
                   {"reads": [{**MINE[0], "paths": ["/team/*"]}]}):
        yes(); assert has()
        world.oa.update_app("mine", change, actor=MATE)
        assert not has(), change
    text = world.oa.permission_state("mine")[0]["description"]
    assert "desk: /team/*" in text and "elsewhere.example" in text


def test_nobody_elses_run_reads_with_the_granters_sign_in(world):
    world.make("mine", MINE)
    world.oa.grant_permission("mine", "connections", actor=MATE)
    assert world.reader("mine", BOSS) is None and world.reader("mine", None) is None
    assert world.reader("mine", MATE).person == MATE


def test_a_yes_taken_back_ends_a_run_under_way(world):
    world.make("mine", MINE)
    world.oa.grant_permission("mine", "connections", actor=MATE)
    rd = world.reader("mine", MATE)
    assert rd.call("fetch", {"name": "tickets", "path": "/list/1/task"}) == {"n": 7}
    world.oa.revoke_permission("mine", "connections", actor=MATE)
    with pytest.raises(world.reads.ReadRefused, match="taken back"):
        rd.call("fetch", {"name": "tickets", "path": "/list/1/task"})


def test_only_a_super_admin_lets_an_app_read_as_the_organisation(world):
    for i, entry in enumerate(ORG[:3]):
        world.make(f"theirs{i}", [entry])
        with pytest.raises(PermissionError, match="super admin"):
            world.oa.grant_permission(f"theirs{i}", "connections", actor=MATE)
    world.make("ours", ORG, owner=BOSS)
    world.oa.grant_permission("ours", "connections", actor=BOSS)
    rd = world.reader("ours", BOSS)
    rd.call("fetch", {"name": "inbox", "path": "/users/help@example.com/messages", "params": {"$top": 5}})
    assert world.calls == [("org", "/users/help@example.com/messages", {"$top": 5}, BOSS)]
    world.supers.clear()                        # no longer a super admin
    for verb, body in (("fetch", {"name": "inbox", "path": "/users/help@example.com/messages"}),
                       ("query", {"name": "warehouse", "database": 1, "sql": "select 1"}),
                       ("usage", {"name": "usage", "since": 0})):
        with pytest.raises(world.reads.ReadRefused):
            rd.call(verb, body)


@pytest.mark.parametrize("path", [
    "/list/42/task/9", "/list/42", "/team/1/task", "/list/../task", "/list/a%2Fb/task",
    "https://evil.example/list/1/task", "//evil.example/task", "/list/1/task?x=1", "/list/1/task#", ""])
def test_only_the_named_paths(world, path):
    world.make("mine", MINE)
    world.oa.grant_permission("mine", "connections", actor=MATE)
    with pytest.raises(world.reads.ReadRefused):
        world.reader("mine", MATE).call("fetch", {"name": "tickets", "path": path})
    assert world.calls == []


def test_only_the_named_filters(world):
    world.make("mine", [{**MINE[0], "params": ["page"]}])
    world.oa.grant_permission("mine", "connections", actor=MATE)
    rd, ask = world.reader("mine", MATE), {"name": "tickets", "path": "/list/42/task"}
    rd.call("fetch", {**ask, "params": {"page": 2}})
    rd.call("fetch", ask)
    for bad in ({"include_closed": True}, {"page": 1, "Page": 2}, {"$expand": "attachments"}):
        with pytest.raises(world.reads.ReadRefused, match="not one of the params"):
            rd.call("fetch", {**ask, "params": bad})
    assert [c[2] for c in world.calls] == [{"page": 2}, {}]


def test_the_yes_says_which_filters(world):
    say = lambda **w: world.reads.describe({"slug": "mine", "reads": [{**MINE[0], **w}]})  # noqa: E731
    assert "with any search or filter the script adds" in say()
    assert "with no search or filter" in say(params=[])
    assert say(params=["page", "$top"]).endswith("with only these filters: page, $top")


@pytest.mark.parametrize("bad", ["page", None, ["a b"], ["a&b=1"], [1], ["x"] * 31])
def test_filters_that_cannot_be_read_are_refused(world, bad):
    assert world.reads.validate_reads([{**MINE[0], "params": bad}])


@pytest.mark.parametrize("sql,ok", [
    ("select count(*) from users", True), ("WITH a AS (SELECT 1) SELECT * FROM a", True),
    ("select 1; drop table users", False), ("delete from users", False),
    ("select * from ts_stat('select '||'1')", False), ("select load_file('x')", False),
    ("select database_to_xml(true,true,'')", False), ("select load_date from t", True),
    ("select * from connectby('(select 1) x', 'id', 'p', '1', 0)", False),
    ("with x as (delete from users returning 1) select 1", False), ("select pg_sleep(9)", False),
    ("select 1 {{x}}", False), ("select a into b from c", False),
    ('select U&"pg\\005fsleep"(9)', False), ("select menu & 1 from t", True), ("", False), (None, False)])
def test_only_a_query_that_reads(world, sql, ok):
    if ok:
        assert world.reads.read_only_sql(sql) == sql
    else:
        with pytest.raises(world.reads.ReadRefused):
            world.reads.read_only_sql(sql)


def test_a_service_that_vouches_for_no_reads_cannot_be_read(world):
    world.make("mine", [{"name": "chat", "app": "chatty", "paths": ["/api/*"]}])
    world.oa.grant_permission("mine", "connections", actor=MATE)
    with pytest.raises(world.reads.ReadRefused, match="cannot be read"):
        world.reader("mine", MATE).call("fetch", {"name": "chat", "path": "/api/post"})


def test_a_notification_goes_only_to_named_people_who_can_open_the_app(world, monkeypatch):
    from neo.web.routes import push
    got = []
    monkeypatch.setattr(push, "notify_user", lambda store, who, t, b, url="/": got.append((who, url)))
    world.make("ours", ORG, owner=BOSS)
    world.oa.grant_permission("ours", "connections", actor=BOSS)
    rd = world.reader("ours", BOSS)
    assert rd.call("notify", {"name": "alert", "title": "New"}) == 1    # not shared with the others
    assert got == [(BOSS, "/app/apps/ours")]
    for _ in range(world.reads.MAX_NOTIFY - 1):
        rd.call("notify", {"name": "alert", "title": "New"})
    with pytest.raises(world.reads.ReadRefused, match="at most"):
        rd.call("notify", {"name": "alert", "title": "New"})


def test_the_door_offers_five_verbs_and_a_deleted_app_leaves_no_yes(world):
    world.make("mine", MINE)
    world.oa.grant_permission("mine", "connections", actor=MATE)
    with world.reads.ReadDoor(world.reader("mine", MATE)) as d:
        for verb in ("_entry", "call", "person", "nope"):
            req = urllib.request.Request(f"{d.url}/{verb}", data=b"{}", method="POST")
            with pytest.raises(urllib.error.HTTPError) as e:
                urllib.request.urlopen(req, timeout=5)
            assert e.value.code == 400
    assert world.reads.ReadDoor(None).__enter__().url == ""
    world.oa.remove_app("mine", actor=MATE)
    world.make("mine", MINE, owner=BOSS)
    assert world.reads.granter("mine") is None


def test_the_plugins_answer_only_what_they_vouch_for():
    from neo.domain.app_plugins import google_admin, google_personal, ms_graph
    for fn, path in ((ms_graph.read_org, "/users"), (ms_graph.read_org, "https://evil.example/x"),
                     (ms_graph.read_org, "/users/a@b.c/calendar"), (google_admin.read_org, "/admin/x")):
        with pytest.raises(ValueError):
            fn(path, {}, person=BOSS)
    for mod in (ms_graph, google_personal):
        with pytest.raises(ValueError):
            mod.read(MATE, "/users/other@example.com/messages", {})


def test_clickup_answers_with_the_persons_own_key_or_to_a_super_admin(monkeypatch, tmp_path):
    from neo.core import connections as cx
    from neo.domain import clickup, org_apps
    from neo.domain.app_plugins import clickup as plugin
    monkeypatch.setattr(org_apps, "_is_super", lambda e: e == BOSS)
    asked = []
    monkeypatch.setattr(clickup, "ClickUpClient", lambda user: SimpleNamespace(
        get=lambda path, **p: asked.append((user, path)) or {}))

    def grants(source, usable=True):
        def one(person, app, **kw):
            if source == "fault":
                raise RuntimeError("resolver")
            return cx.CredentialGrant(app, person, person if source == "own" else "org",
                                      tmp_path / "k" if usable else None, "split", source,
                                      requires_approval=not usable)
        monkeypatch.setattr(cx, "credentials_for", one)
    grants("own")
    plugin.read(MATE, "/list/1/task", {})
    for source, usable in (("org", True), ("org", False), ("fault", True)):
        grants(source, usable)
        with pytest.raises(RuntimeError):       # shared, waiting for approval, unresolvable
            plugin.read(MATE, "/list/1/task", {})
    grants("org")
    plugin.read(BOSS, "/list/2/task", {})
    assert asked == [(MATE, "/list/1/task"), (BOSS, "/list/2/task")]


def test_an_organisation_read_names_whose_data_it_is():
    from neo.domain.app_reads import validate_reads
    one = {"name": "inbox", "app": "desk", "as": "org"}
    assert any("whose data" in e for e in validate_reads([{**one, "paths": ["/users/*/messages"]}]))
    assert validate_reads([{**one, "paths": ["/users/a@b.c/messages/*"]}]) == []
    assert validate_reads([{"name": "tickets", "app": "desk", "paths": ["/list/*/task"]}]) == []


def test_spend_is_grouped_by_payer_and_task_owner(tmp_path):
    from neo.core.storage import ScopedStore, Store
    store = Store(tmp_path / "state.db")
    with store._conn() as c:
        store._ensure_model_spend(c)
        cols = {r[1] for r in c.execute("PRAGMA table_info(model_spend)")}
        base = {"engine": "claude", "provider": "p", "model": "m", "purpose": "turn"}

        def spend(**row):
            row = {k: v for k, v in {**base, **row}.items() if k in cols}
            c.execute(f"INSERT INTO model_spend ({','.join(row)}) VALUES ({','.join('?' * len(row))})",
                      tuple(row.values()))
        spend(at=100, payer="org", usd=1.0, input_tokens=5)
        spend(at=110, payer="org", usd=None, input_tokens=7)
        spend(at=120, payer="seat:sam@example.com", usd=2.0)
        spend(at=999, payer="org", usd=50.0)                 # outside the window
    rows = {r["payer"]: r for r in store.model_spend_groups(since=100, until=900)}
    assert set(rows) == {"org", "seat:sam@example.com"}
    assert (rows["org"]["calls"], rows["org"]["usd"], rows["org"]["unpriced_calls"],
            rows["org"]["input_tokens"], rows["org"]["has_task"]) == (2, 1.0, 1, 12, False)
    # It names every member's spend: never open to one person's scoped store.
    assert "model_spend_groups" in ScopedStore.SCOPE_SYSTEM_ONLY
    assert "model_spend_groups" not in ScopedStore.SCOPE_SAFE


@pytest.mark.parametrize("how", ["read", "read_org"])
def test_an_app_never_reads_neos_own_sign_in_mails(world, monkeypatch, how):
    """A turn can run an app and read what it prints."""
    from neo.core import app_plugins
    from neo.domain import own_codes
    own = {"id": "code", "subject": sorted(own_codes._SUBJECTS - {own_codes._COMMON})[0]}
    fine = {"id": "ok", "subject": "Lunch"}
    box = {"answer": {"value": [own, fine]}}
    monkeypatch.setattr(app_plugins, "hook", lambda slug, name: (lambda *a, **k: box["answer"]))
    world.make("mail", [{"name": "inbox", "app": "desk", "paths": ["/m"],
                         "as": "me" if how == "read" else "org"}],
               owner=MATE if how == "read" else BOSS)
    who = MATE if how == "read" else BOSS
    world.oa.grant_permission("mail", "connections", actor=who)
    r = world.reader("mail", who)
    assert r.fetch("inbox", "/m", {}) == {"value": [fine]}
    box["answer"] = own
    with pytest.raises(world.reads.ReadRefused):
        r.fetch("inbox", "/m", {})


def test_an_installer_for_the_next_release_can_check_a_record_here(world):
    world.make("mine", MINE)
    spec = world.oa.get_spec("mine")
    assert world.oa.validate_spec(spec, spec) == world.oa.validate_spec(spec, None) == []
    assert world.oa.validate_spec({**spec, "reads": "x"}, spec)


def test_a_script_may_declare_a_dataclass_under_postponed_annotations(world):
    world.oa.add_app({"slug": "shapes", "display_name": "shapes", "kind": "app",
                      "identity_mode": "org"}, created_by=MATE)
    world.st.set_automation("shapes", (
        "from __future__ import annotations\nfrom dataclasses import dataclass\n"
        "@dataclass\nclass Row:\n    n: int\n"
        "def run(app):\n    return {'n': Row(3).n}\n"), actor=MATE, kind="python")
    r = world.run("shapes", requester=MATE, launcher=world.sandbox)
    assert r.ok and r.result == {"n": 3}, r.error


def test_a_new_place_to_send_data_ends_the_yes(world):
    world.make("mine", MINE)
    world.oa.grant_permission("mine", "connections", actor=MATE)
    world.oa.update_app("mine", {"api_docs": "https://docs.elsewhere.example/x"}, actor=MATE)
    assert world.reads.granter("mine") is None


def test_a_yes_is_to_what_was_on_the_page(world):
    world.make("mine", MINE)
    shown = world.oa.permission_state("mine", viewer=MATE)[0]
    assert "desk: /" in shown["description"]
    world.oa.update_app("mine", {"reads": MINE + [{"name": "more", "app": "desk", "paths": ["/team/*"]}]},
                        actor=MATE)
    for seen in (shown["seen"], ""):
        with pytest.raises(ValueError, match="changed since"):
            world.oa.grant_permission("mine", "connections", actor=MATE, seen=seen)
    now = world.oa.permission_state("mine", viewer=MATE)[0]["seen"]
    world.oa.grant_permission("mine", "connections", actor=MATE, seen=now)
    assert world.reads.granter("mine") == MATE


def test_someone_who_cannot_open_the_app_is_not_told_what_it_reads(world):
    world.make("mine", MINE)
    row = world.oa.permission_state("mine", viewer="stranger@example.com")[0]
    assert "It asks for" not in row["description"] and "seen" not in row


def test_the_permission_page_sends_back_what_it_showed(world, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from neo.web.routes import org
    monkeypatch.setattr(org, "_signed_in", lambda request: ({"email": MATE}, None))
    monkeypatch.setattr(org, "_org_apps_mod", lambda: world.oa)
    app = FastAPI()
    app.include_router(org.router)
    url = org.router.prefix + "/apps/mine/permissions"
    world.make("mine", MINE)
    web = TestClient(app)
    ask = {"permission": "connections", "granted": True}
    assert web.post(url, json=ask).status_code == 400 and world.reads.granter("mine") is None
    seen = web.get(url).json()["permissions"][0]["seen"]
    assert web.post(url, json={**ask, "seen": seen}).status_code == 200
    assert world.reads.granter("mine") == MATE


def test_a_script_reads_back_only_its_own_apps_data(world):
    from neo.domain import app_ui
    world.make("diary", MINE)
    app_ui.data_put("diary", "latest", json.dumps({"private": 1}), scope="shared", viewer=MATE)
    world.make("mine", MINE, schedule={"every": "hourly", "writes": {
        "app": "diary", "key": "latest", "scope": "shared"}})
    world.oa.grant_permission("mine", "connections", actor=MATE)
    with pytest.raises(world.reads.ReadRefused, match="only its own"):
        world.reader("mine", MATE).call("saved", {"key": "latest"})


def test_someone_elses_yes_does_not_revive_a_run_under_way(world):
    world.make("mine", MINE)
    world.oa.grant_permission("mine", "connections", actor=MATE)
    rd = world.reader("mine", MATE)
    world.oa.revoke_permission("mine", "connections", actor=MATE)
    world.oa.grant_permission("mine", "connections", actor=BOSS)
    with pytest.raises(world.reads.ReadRefused, match="taken back"):
        rd.call("fetch", {"name": "tickets", "path": "/list/1/task"})


def test_the_door_opens_only_with_this_runs_key(world):
    world.make("mine", MINE)
    world.oa.grant_permission("mine", "connections", actor=MATE)
    body = json.dumps({"name": "tickets", "path": "/list/1/task"}).encode()
    with world.reads.ReadDoor(world.reader("mine", MATE)) as d:
        base = d.url.rsplit("/", 1)[0]
        for url in (f"{base}/fetch", f"{base}/wrong/fetch"):
            with pytest.raises(urllib.error.HTTPError):
                urllib.request.urlopen(urllib.request.Request(url, data=body, method="POST"), timeout=5)
        assert world.calls == []
        with urllib.request.urlopen(urllib.request.Request(f"{d.url}/fetch", data=body, method="POST"),
                                    timeout=5) as r:
            assert json.loads(r.read())["value"] == {"n": 7}


def test_a_run_with_another_connections_sign_in_reads_nothing(world):
    world.make("mine", MINE)
    world.make("other", MINE)
    world.oa.grant_permission("mine", "connections", actor=MATE)
    r = world.run("mine", requester=MATE, launcher=world.sandbox, credential_slug="other")
    assert "not switched that on" in (r.error or "").replace("\n", " "), (r.status, r.error)
    assert world.calls == []


def test_a_yes_to_a_newer_version_does_not_carry_an_old_run_on(world):
    world.make("mine", MINE)
    world.oa.grant_permission("mine", "connections", actor=MATE)
    rd = world.reader("mine", MATE)
    rd.call("fetch", {"name": "tickets", "path": "/list/1/task"})
    world.st.set_automation("mine", SCRIPT + "\n# newer\n", actor=MATE, kind="python")
    world.oa.grant_permission("mine", "connections", actor=MATE)
    with pytest.raises(world.reads.ReadRefused, match="taken back"):
        rd.call("fetch", {"name": "tickets", "path": "/list/1/task"})


def test_a_run_that_may_send_to_a_site_nobody_was_shown_reads_nothing(world):
    world.make("mine", MINE)
    world.oa.grant_permission("mine", "connections", actor=MATE)
    r = world.run("mine", requester=MATE, launcher=world.sandbox, device_host="evil.example")
    assert not r.ok and world.calls == []
    assert world.run("mine", requester=MATE, launcher=world.sandbox).ok and world.calls


def test_the_yes_says_where_the_results_are_kept(world):
    here = {"slug": "mine", "reads": MINE}
    say = lambda **w: world.reads.describe({**here, "schedule": {"every": "daily", "writes": {"key": "k", **w}}})  # noqa: E731
    assert "store what they return" not in world.reads.describe(here)
    assert say(app="mine").endswith("in the app mine, for the owner of this app")
    assert "in the app mine, for everyone who can open it" in say(app="mine", scope="shared")
    assert say(app="other").endswith("in the app other, for the owner of this app")
    assert say(app="mine", viewer="mate@x.example").endswith("in the app mine, for mate@x.example")


@pytest.mark.parametrize("browser", ["device_browser", "home_vm"])
def test_the_yes_says_that_a_browser_can_send_data_anywhere(world, browser):
    here = {"slug": "mine", "reads": MINE}
    assert "any site" not in world.reads.describe(here)
    assert "any site" in world.reads.describe({**here, "permissions": ["connections", browser]})

