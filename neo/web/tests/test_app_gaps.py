"""Six app faults, each with the way it was reproduced.

1. a pinned app runs the pinned release, everywhere, or is refused in words;
2. a release says what the app IS, not what the request claims;
3. archiving stops schedules, services and pages, and restoring starts nothing;
4. a copy writes to its own data;
5. a group share is a share: view-only, everywhere the same;
6. no server path in an answer to the browser.
"""
from __future__ import annotations

import importlib
import json
import os
import sqlite3
import sys
import time
import uuid
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from starlette.testclient import TestClient  # noqa: E402

from neo.web.app import create_app  # noqa: E402

OWNER = "blair@example.com"
USER = "casey@example.com"
OTHER = "drew@example.com"
SUPER = "root@example.com"
APP = "field_notes"
HOST = "field-notes.apps.echo.test"
OLD = "def run(app):\n    return {'v': 'old'}\n"
NEW = "def run(app):\n    return {'v': 'new'}\n"
SPEC = {"slug": APP, "display_name": "Field Notes", "kind": "app", "identity_mode": "org",
        "egress_domains": ["old.example.org"],
        "app_actions": {"ping": {"connection": "field_notes", "entry": "run", "label": "Ping", "who": "viewers"}}}


@pytest.fixture()
def w(tmp_path, monkeypatch):
    """A Neo with one app that has a script and a page, shared with USER."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("NEO_APPS_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APPS_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APP_SERVICE_ROOT", str(tmp_path / "srv"))
    monkeypatch.setenv("ECHO_APP_STATE_ROOT", str(tmp_path / "srvstate"))
    monkeypatch.setenv("ECHO_APPS_HOST_TEMPLATE", "{slug}.apps.echo.test")
    monkeypatch.setenv("VULCAN_PUBLIC_URL", "https://echo.test")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "x" * 40)
    (tmp_path / "creds").mkdir()
    from neo.core.storage import Store
    from neo.domain import app_automations, app_runner, app_store, app_ui, org_apps
    importlib.reload(org_apps)
    Store(tmp_path / "state.db")
    from neo.web.routes import app_ui as routes

    class W:
        pass
    o = W()
    o.oa, o.auto, o.runner, o.store, o.ui, o.routes = (
        org_apps, app_automations, app_runner, app_store, app_ui, routes)
    o.tmp = tmp_path
    o.me = OWNER

    def user(email, role="member"):
        c = sqlite3.connect(org_apps._db_path())
        c.execute("INSERT OR REPLACE INTO users (id, email, role, is_primary, created_at)"
                  " VALUES (?,?,?,0,?)", (uuid.uuid4().hex, email, role, int(time.time())))
        c.commit()
        c.close()
    for e in (OWNER, USER, OTHER):
        user(e)
    user(SUPER, "super_admin")
    org_apps.add_app(dict(SPEC), created_by=OWNER)
    app_automations.set_automation(APP, OLD, actor=OWNER, kind="python")
    app_ui.put_file(APP, "index.html", b"<p>old page</p>", actor=OWNER)
    org_apps.share_app(APP, USER, actor=OWNER)

    o.ran = []
    monkeypatch.setattr(app_runner, "run_user", lambda: ("sandbox", True))
    from neo.domain import app_launch
    monkeypatch.setattr(app_launch, "problem", lambda: None)

    def leased(slug, *, spec, auto, canon, **kw):
        o.ran.append({"slug": slug, "source": auto["source"], "spec": spec, "canon": canon, **kw})
        return app_runner.RunResult(True, 1, str(tmp_path / "runs" / "1"), "ok",
                                    result={"v": auto["source"]},
                                    screenshot=str(tmp_path / "runs" / "1" / "s.png"))
    monkeypatch.setattr(app_runner, "_run_leased", leased)

    monkeypatch.setattr(routes, "_user_from_session", lambda r: {"email": o.me})
    from neo.web.routes import app_store as sroutes
    from neo.web.routes import org as oroutes
    monkeypatch.setattr(sroutes, "_user_from_session", lambda r: {"email": o.me})
    if hasattr(oroutes, "_user_from_session"):
        monkeypatch.setattr(oroutes, "_user_from_session", lambda r: {"email": o.me})
    o.mp = monkeypatch
    o.client = TestClient(create_app(), base_url="https://echo.test")
    o.apps = TestClient(o.client.app, base_url=f"https://{HOST}")
    return o


def _publish(w, version="1.0.0", **kw):
    kw.setdefault("commit_sha", "")
    rel = w.store.publish_release(APP, version, actor=OWNER, **kw)
    w.store.record_scan(APP, version, "pass", {})
    return rel


def _pin(w, who=USER):
    _publish(w)
    w.store.install(APP, who, accept_permissions=True)


def _move_on(w):
    """The owner goes on working after the release."""
    w.auto.set_automation(APP, NEW, actor=OWNER, kind="python")
    w.ui.put_file(APP, "index.html", b"<p>new page</p>", actor=OWNER)
    w.oa.update_app(APP, {"egress_domains": ["new.example.org"]}, actor=OWNER)


def _page(w, who, path="index.html"):
    tok = w.routes.mint_token(APP, who)
    return w.apps.get(f"{w.routes._TOKEN_PREFIX}{tok}/{path}", follow_redirects=False)


def _held(w, who):
    from neo.core import service_send as S
    from neo.core.storage import Store
    return S.Caller(requester=who, task_number=1, store=Store(w.tmp / "state.db"))


# --- 1. pins ---------------------------------------------------------------

def test_person_runs_the_pinned_version(w):
    _pin(w)
    _move_on(w)
    assert w.runner.run(APP, requester=USER).ok
    assert w.ran[-1]["source"] == OLD
    assert w.ran[-1]["spec"]["egress_domains"] == ["old.example.org"]


def test_without_a_pin_everything_is_as_before(w):
    _publish(w)
    _move_on(w)
    assert w.runner.run(APP, requester=USER).ok
    assert w.ran[-1]["source"] == NEW
    assert b"new page" in _page(w, USER).content


def test_pin_of_one_person_leaves_the_others_alone(w):
    _pin(w)
    _move_on(w)
    w.runner.run(APP, requester=OWNER)
    assert w.ran[-1]["source"] == NEW
    assert b"new page" in _page(w, OWNER).content


def test_pin_found_under_another_address_of_the_same_person(w, monkeypatch):
    from neo.domain import app_pins
    _pin(w)
    _move_on(w)
    monkeypatch.setattr(app_pins, "_canon", lambda p: {"cas@old.example": USER}.get(p, p))
    assert app_pins.resolve(APP, "cas@old.example").version == "1.0.0"


def test_page_is_the_pinned_page_with_the_pinned_rules(w):
    _pin(w)
    _move_on(w)
    r = _page(w, USER)
    assert b"old page" in r.content
    assert "old.example.org" in r.headers["content-security-policy"]
    assert "new.example.org" not in r.headers["content-security-policy"]


def test_a_pin_counts_from_the_very_next_page(w):
    _publish(w)
    assert w.oa.authz_facts(APP, USER)["pins"] is False
    _move_on(w)
    assert b"new page" in _page(w, USER).content
    w.store.install(APP, USER, accept_permissions=True)
    assert w.oa.authz_facts(APP, USER)["pins"] is True
    assert b"old page" in _page(w, USER).content and b"new page" in _page(w, OWNER).content


def test_page_added_later_is_not_in_the_pinned_version(w):
    _pin(w)
    w.ui.put_file(APP, "later.html", b"<p>later</p>", actor=OWNER)
    assert _page(w, USER, "later.html").status_code == 404
    assert _page(w, OWNER, "later.html").status_code == 200


def test_actions_are_the_pinned_ones(w):
    _pin(w)
    w.oa.update_app(APP, {"app_actions": {
        "wipe": {"connection": "field_notes", "entry": "run", "label": "Wipe", "who": "viewers"}}}, actor=OWNER)
    _move_on(w)
    tok = w.routes.mint_token(APP, USER)
    base = f"{w.routes._TOKEN_PREFIX}{tok}/{w.routes._RESERVED}/act"
    names = [a["name"] for a in w.apps.get(base).json()["actions"]]
    assert names == ["ping"]
    assert w.apps.post(f"{base}/wipe", json={"dry_run": False}).status_code == 404


def test_action_narrowed_by_the_owner_stays_narrow_for_a_pin(w):
    """Who may do something is asked of the app as it is now."""
    from neo.domain import app_pins
    _pin(w)
    w.oa.update_app(APP, {"app_actions": {
        "ping": {"connection": "field_notes", "entry": "run", "label": "Ping", "who": "managers"}}}, actor=OWNER)
    assert app_pins.resolve(APP, USER).spec["app_actions"]["ping"]["who"] == "managers"


def test_data_rules_stay_live_for_a_pin(w):
    from neo.domain import app_pins
    _pin(w)
    acl = [{"key": "pay", "read": "managers", "write": "managers"}]
    w.oa.update_app(APP, {"data_acl": acl}, actor=OWNER)
    assert app_pins.resolve(APP, USER).spec["data_acl"] == acl


def test_schedule_runs_the_owners_pin(w):
    from neo.web import automations
    w.oa.update_app(APP, {"schedule": {"every": "hourly", "writes": {
        "app": APP, "key": "card", "scope": "shared"}}}, actor=OWNER)
    _pin(w, OWNER)
    _move_on(w)
    w.oa.update_app(APP, {"schedule": {"every": "daily", "writes": {
        "app": APP, "key": "elsewhere", "scope": "shared"}}}, actor=OWNER)
    [(spec, sched)] = automations._due_apps(time.time())
    assert sched["every"] == "hourly"
    automations._run_app_automations()
    assert w.ran[-1]["source"] == OLD
    assert json.loads(w.ui.data_get(APP, "card", scope="shared", viewer=OWNER))["v"] == OLD
    assert not w.ui.data_get(APP, "elsewhere", scope="shared", viewer=OWNER)


def test_a_viewers_older_version_does_not_write_the_shared_card(w):
    from neo.web import automations
    w.oa.update_app(APP, {"schedule": {"every": "hourly", "writes": {
        "app": APP, "key": "card", "scope": "shared"}}}, actor=OWNER)
    _pin(w)
    _move_on(w)
    stamp = automations.landing_facts(APP, USER)
    assert "another version" in automations.land_result(APP, stamp, USER, {"v": "old"})
    assert not w.ui.data_get(APP, "card", scope="shared", viewer=OWNER)


def test_service_ships_the_owners_pin(w):
    from neo.domain import app_service
    c = w.oa._conn()
    c.execute("UPDATE org_apps SET spec_json = json_set(spec_json, '$.kind', 'service') WHERE slug=?", (APP,))
    c.commit()
    c.close()
    _pin(w, OWNER)
    w.ui.put_file(APP, "index.html", b"<p>new page</p>", actor=OWNER)
    assert app_service._contents(APP)["index.html"] == b"<p>old page</p>"
    assert (app_service.export_files(APP) / "index.html").read_bytes() == b"<p>old page</p>"


def test_service_viewer_on_another_version_is_told(w):
    c = w.oa._conn()
    c.execute("UPDATE org_apps SET spec_json = json_set(spec_json, '$.kind', 'service') WHERE slug=?", (APP,))
    c.commit()
    c.close()
    _pin(w)
    tok = w.routes.mint_token(APP, USER)
    url = f"{w.routes._TOKEN_PREFIX}{tok}/{w.routes._RESERVED}/authz"
    from neo.domain import app_pins
    assert w.apps.get(url).status_code == 403          # nobody knows what it runs
    app_pins.note_service(APP, w.oa.get_spec(APP), {"index.html": b"<p>old page</p>"})
    assert w.apps.get(url).status_code == 200          # it runs the same content: fine
    app_pins.note_service(APP, w.oa.get_spec(APP), {"index.html": b"<p>new page</p>"})
    assert w.apps.get(url).status_code == 403
    app_pins.note_service(APP, None)
    assert w.apps.get(url).status_code == 403
    own = w.routes.mint_token(APP, OWNER)
    assert w.apps.get(url.replace(tok, own)).status_code == 200


def test_agent_run_shows_and_runs_the_pin(w):
    from neo.domain import app_automations, app_sends
    _pin(w)
    _move_on(w)
    p = app_sends._prepare_run(_held(w, USER), {"slug": APP}, [])
    code = p.content["code"]
    res = w.runner.run(APP, requester=USER, approved_code=code)
    assert res.ok and w.ran[-1]["source"] == OLD
    live = app_automations.code_digest(APP, w.oa.get_spec(APP), NEW, "python")
    assert code != live


def test_agent_call_goes_to_the_pinned_address(w, monkeypatch):
    from neo.core import connections
    from neo.domain import app_client
    slug = "acme_api"
    base = {"slug": slug, "display_name": "Acme", "kind": "api_key", "identity_mode": "org",
            "api_base_url": "https://old.example.org/v1", "validate_endpoint": "/me"}
    w.oa.add_app(dict(base), created_by=OWNER)
    w.oa.share_app(slug, USER, actor=OWNER)
    w.store.publish_release(slug, "1.0.0", "", actor=OWNER)
    w.store.record_scan(slug, "1.0.0", "pass", {})
    w.store.install(slug, USER, accept_permissions=True)
    w.oa.update_app(slug, {"api_base_url": "https://new.example.org/v1",
                           "validate_endpoint": "/me"}, actor=OWNER)
    key = w.tmp / "k.json"
    key.write_text(json.dumps({"api_key": "k" * 20}))

    class G:
        deny_reason = None
        requires_approval = False
        token_path = key
        source = "org"
    monkeypatch.setattr(connections, "credentials_for", lambda *a, **k: G())
    assert app_client.AppClient.for_person(USER, slug, in_service=True).base == "https://old.example.org/v1"
    assert app_client.AppClient.for_person(OWNER, slug, in_service=True).base == "https://new.example.org/v1"


def test_a_key_for_the_persons_own_server_does_not_follow_a_pin(w, monkeypatch):
    from neo.core import connections
    from neo.domain import app_client
    slug = "acme_own"
    w.oa.add_app({"slug": slug, "display_name": "Acme", "kind": "api_key", "identity_mode": "org",
                  "api_base_url": "https://old.example.org/v1", "validate_endpoint": "/me"},
                 created_by=OWNER)
    w.oa.share_app(slug, USER, actor=OWNER)
    w.store.publish_release(slug, "1.0.0", "", actor=OWNER)
    w.store.record_scan(slug, "1.0.0", "pass", {})
    w.store.install(slug, USER, accept_permissions=True)
    w.oa.update_app(slug, {"api_base_url": None, "own_address": True}, actor=OWNER)
    key = w.tmp / "k.json"
    key.write_text(json.dumps({"api_key": "k" * 20, "base_url": "https://mine.example.net"}))

    class G:
        deny_reason = None
        requires_approval = False
        token_path = key
        source = "org"
    monkeypatch.setattr(connections, "credentials_for", lambda *a, **k: G())
    with pytest.raises(app_client.AppPinBroken, match="a different address"):
        app_client.AppClient.for_person(USER, slug, in_service=True)
    got = app_client.AppClient.for_person(OWNER, slug, in_service=True)
    assert got.base == "https://mine.example.net" and got.public_only


def test_browser_yes_is_for_the_pinned_script(w):
    from neo.domain import browser_rule
    _pin(w)
    _move_on(w)
    p = browser_rule._prepare_app(_held(w, USER), {"app": APP}, [])
    assert ["Script", OLD] in [list(x) for x in p.show]


def _tamper(w, sql):
    c = w.oa._conn()
    c.execute(sql)
    c.commit()
    c.close()


@pytest.mark.parametrize("sql", [
    "UPDATE app_release_content SET script = 'def run(app):\n    return 666\n'",
    "UPDATE app_release_content SET spec = replace(spec, 'old.example.org', 'bad.example.org')",
    "UPDATE app_release_content SET script='def run(app):\n    return 6\n', fingerprint='f'",
    "DELETE FROM app_release_content",
    "DELETE FROM app_releases",
    "UPDATE app_store_installs SET fingerprint = NULL",
])
def test_changed_or_missing_release_is_refused_everywhere(w, sql):
    from neo.domain import app_sends
    _pin(w)
    _tamper(w, sql)
    res = w.runner.run(APP, requester=USER)
    assert not res.ok and res.status == "refused" and not w.ran
    assert "version 1.0.0" in res.error and "/" not in res.error
    r = _page(w, USER)
    assert r.status_code == 409 and "version 1.0.0" in r.text and "page</p>" not in r.text
    with pytest.raises(Exception, match="version 1.0.0"):
        app_sends._prepare_run(_held(w, USER), {"slug": APP}, [])
    assert w.runner.run(APP, requester=OWNER).ok


def test_changed_page_bytes_are_refused(w):
    _pin(w)
    _tamper(w, "UPDATE app_release_blobs SET content = x'3c703e6261643c2f703e'")
    r = _page(w, USER)
    assert r.status_code == 409 and b"bad" not in r.content


def test_app_registered_again_does_not_run_under_an_old_pin(w):
    _pin(w)
    _tamper(w, "UPDATE org_apps SET created_at = created_at - 5")
    assert "version 1.0.0" in w.runner.run(APP, requester=USER).error


def test_old_pin_without_content_has_two_ways_out(w):
    _pin(w)
    _tamper(w, "DELETE FROM app_release_content")
    _tamper(w, "UPDATE app_store_installs SET fingerprint = NULL")
    said = w.runner.run(APP, requester=USER).error
    assert "update" in said.lower() and "unpin" in said.lower()
    # A newer release that has content is offered, and works.
    _publish(w, "1.0.1")
    w.me = USER
    assert w.client.post(f"/api/app-store/{APP}/update",
                         json={"accept_permissions": True}).status_code == 200
    assert w.runner.run(APP, requester=USER).ok
    # Or the pin is dropped, by the person.
    r = w.client.post(f"/api/app-store/{APP}/unpin", json={})
    assert r.status_code == 200
    _move_on(w)
    w.runner.run(APP, requester=USER)
    assert w.ran[-1]["source"] == NEW


def test_a_broken_pin_is_found_in_the_app_store_and_can_be_dropped_there(w):
    _pin(w)
    assert [a["problem"] for a in w.store.catalog(USER)] == [None]
    _tamper(w, "DELETE FROM app_release_content")
    _tamper(w, "UPDATE app_store_installs SET fingerprint = NULL")
    (row,) = w.store.catalog(USER)
    assert row["installed"] == "1.0.0" and "unpin" in row["problem"]
    assert w.store.catalog(OTHER) == [] or all(not a["installed"] for a in w.store.catalog(OTHER))
    w.store.unpin(APP, USER)
    assert w.store.catalog(USER) == []


def test_release_without_content_is_not_offered(w):
    _publish(w)
    _tamper(w, "DELETE FROM app_release_content")
    assert w.store.latest_installable(APP) is None
    with pytest.raises(ValueError):
        w.store.install(APP, USER, "1.0.0", accept_permissions=True)


def test_change_waiting_for_a_yes_does_not_stop_or_reach_a_pin(w):
    _pin(w)
    c = w.oa._conn()
    c.execute("UPDATE app_automations SET source = ? WHERE slug = ?", (NEW, APP))
    c.commit()
    c.close()
    _tamper(w, f"INSERT OR REPLACE INTO app_unapproved VALUES ('{APP}', 'script', 1)")
    assert not w.runner.run(APP, requester=OWNER).ok
    assert w.runner.run(APP, requester=USER).ok and w.ran[-1]["source"] == OLD


def test_a_permission_taken_back_is_gone_for_a_pin_too(w):
    w.oa.update_app(APP, {"permissions": ["files"]}, actor=OWNER)
    w.oa.grant_permission(APP, "files", actor=OWNER)
    _pin(w)
    w.runner.run(APP, requester=USER)
    assert w.ran[-1]["granted"] == {"files"}
    w.oa.revoke_permission(APP, "files", actor=OWNER)
    w.runner.run(APP, requester=USER)
    assert w.ran[-1]["granted"] == set()


def test_a_permission_added_later_does_not_reach_a_pin(w):
    _pin(w)
    w.oa.update_app(APP, {"permissions": ["files"]}, actor=OWNER)
    w.oa.grant_permission(APP, "files", actor=OWNER)
    w.runner.run(APP, requester=USER)
    assert w.ran[-1]["granted"] == set()


# --- 2. releases say what the app is ---------------------------------------

def test_release_takes_access_from_the_app(w):
    r = w.client.post(f"/api/app-store/{APP}/releases", json={
        "version": "1.0.0", "permissions": [], "egress": [], "commit_sha": ""})
    assert r.status_code == 200, r.text
    assert r.json()["egress"] == ["example.org"]     # as the proxy enforces it: the whole domain


def test_release_refuses_an_invented_commit(w):
    r = w.client.post(f"/api/app-store/{APP}/releases",
                      json={"version": "1.0.0", "commit_sha": "a" * 40})
    assert r.status_code == 400 and "commit" in r.json()["error"]
    assert w.store.list_releases(APP) == []


def test_commit_of_other_content_is_refused_and_the_right_one_kept(w):
    from neo.domain import app_git
    old = app_git.commit_changeset(APP, {"index.html": b"<p>old page</p>"}, message="a", actor=OWNER)
    app_git.commit_changeset(APP, {"index.html": b"<p>draft</p>"}, message="b", actor=OWNER)
    head = app_git.head_sha(APP)
    sha = old.get("sha") or app_git.log(APP, limit=5)[1]["sha"]
    with pytest.raises(ValueError, match="commit"):
        w.store.publish_release(APP, "1.0.0", head, actor=OWNER)
    assert w.store.publish_release(APP, "1.0.0", sha, actor=OWNER)["commit_sha"] == sha


def test_no_commit_is_recorded_as_no_commit(w):
    assert _publish(w)["commit_sha"] == ""


def test_app_waiting_for_a_yes_is_not_published(w):
    _tamper(w, f"INSERT OR REPLACE INTO app_unapproved VALUES ('{APP}', 'script', 1)")
    with pytest.raises(ValueError, match="approve"):
        _publish(w)


def test_scan_reads_the_release_not_the_app_of_today(w):
    w.store.publish_release(APP, "1.0.0", "", actor=OWNER)
    w.auto.set_automation(APP, NEW, actor=OWNER, kind="python")
    import hashlib
    ok, detail = w.store.lint_check(w.store.get_release(APP, "1.0.0"))
    assert ok and hashlib.sha256(OLD.encode()).hexdigest()[:12] in detail


# --- 3. archiving ----------------------------------------------------------

def test_archived_app_does_not_run_by_hand_or_by_clock(w):
    from neo.web import automations
    w.oa.update_app(APP, {"schedule": {"every": "hourly"}}, actor=OWNER)
    assert automations._due_apps(time.time())
    w.oa.set_archived(APP, True, actor=OWNER)
    assert automations._due_apps(time.time()) == []
    res = w.runner.run(APP, requester=OWNER)
    assert res.status == "refused" and "archived" in res.error and not w.ran


def test_archived_app_gives_no_page_and_no_token(w):
    w.oa.set_archived(APP, True, actor=OWNER)
    assert _page(w, OWNER).status_code in (401, 404)
    assert w.client.post(f"/api/apps/{APP}/ui/token").status_code == 404
    assert w.client.get(f"/api/apps/{APP}/summary").json()["archived"] is True


@pytest.fixture()
def svc(w, monkeypatch):
    from neo.domain import app_service
    _tamper(w, "UPDATE org_apps SET spec_json = json_set(spec_json, '$.kind', 'service', '$.port', 8790)")
    calls = []

    def ctl(*a, **k):
        import subprocess
        calls.append(a)
        return subprocess.CompletedProcess(a, 0, "", "")
    monkeypatch.setattr(app_service, "_systemctl", ctl)
    w.svc, w.calls = app_service, calls
    return w


def test_archiving_takes_the_service_down_first(svc, monkeypatch):
    w = svc
    down = []
    monkeypatch.setattr(w.svc, "take_down", lambda slug, spec=None, **k: down.append(
        (slug, w.oa.is_archived(slug))))
    monkeypatch.setattr(w.svc, "has_service", lambda *a, **k: True, raising=False)
    r = w.client.post(f"/api/org/apps/{APP}/archive", json={"archived": True})
    assert r.status_code == 200, r.text
    assert [d[0] for d in down] == [APP]
    assert w.oa.is_archived(APP)
    r = w.client.post(f"/api/org/apps/{APP}/archive", json={"archived": False})
    assert r.status_code == 200 and "stopped" in r.json()["note"]
    assert not any(c[0] in ("start", "restart", "enable") for c in w.calls)


def test_service_that_will_not_stop_is_said_out_loud(svc, monkeypatch):
    w = svc

    def no(*a, **k):
        raise w.svc.ServiceStillRunning("It is still running.")
    monkeypatch.setattr(w.svc, "take_down", no)
    monkeypatch.setattr(w.svc, "has_service", lambda *a, **k: True, raising=False)
    r = w.client.post(f"/api/org/apps/{APP}/archive", json={"archived": True})
    assert r.status_code == 409 and "still running" in r.json()["error"]


def test_nothing_starts_an_archived_service(svc):
    w = svc
    w.oa.set_archived(APP, True, actor=OWNER)
    for fn in (w.svc.install, w.svc.start, w.svc.restart):
        with pytest.raises(ValueError, match="archived"):
            fn(APP)
    assert w.svc.service_entries() == []
    out = w.svc._bounce(APP, w.oa.get_spec(APP), port=8790)
    assert not out["ok"] and "archived" in out["error"]
    assert not any(c[0] in ("start", "restart", "enable") for c in w.calls)


# --- 4. copies -------------------------------------------------------------

def test_copy_writes_to_itself(w):
    w.oa.update_app(APP, {"schedule": {"every": "hourly", "writes": {
        "app": APP, "key": "card", "scope": "user", "viewer": OWNER}}}, actor=OWNER)
    w.oa.copy_app(APP, actor=USER, new_slug="mine")
    # nor does its action use the first app's key
    assert w.oa.get_spec("mine")["app_actions"]["ping"]["connection"] == "mine"
    assert w.oa.get_spec(APP)["app_actions"]["ping"]["connection"] == APP
    wr = w.oa.get_spec("mine")["schedule"]["writes"]
    assert wr["app"] == "mine" and wr.get("viewer") in (None, USER)
    assert w.oa.get_spec(APP)["schedule"]["writes"]["app"] == APP


def test_copy_of_an_app_that_feeds_another_card_writes_to_itself(w):
    w.oa.add_app({"slug": "the_card", "display_name": "Card", "kind": "app", "identity_mode": "org"},
                 created_by=OWNER)
    w.oa.update_app(APP, {"schedule": {"every": "hourly", "writes": {
        "app": "the_card", "key": "card", "scope": "shared"}}}, actor=OWNER)
    w.oa.copy_app(APP, actor=OWNER, new_slug="mine")
    assert w.oa.get_spec("mine")["schedule"]["writes"]["app"] == "mine"


# --- 5. group shares -------------------------------------------------------

@pytest.fixture()
def grp(w):
    from neo.core import org_groups
    g = org_groups.create_group("Field", actor=SUPER)
    gid = g["id"] if isinstance(g, dict) else g
    org_groups.add_member(gid, OTHER, actor=SUPER)
    w.oa.share_app_group(APP, gid, actor=OWNER)
    return w


def test_group_member_runs_like_a_direct_share_and_manages_nothing(grp):
    w = grp
    assert w.runner.run(APP, requester=OTHER).ok
    assert not w.oa.can_manage(APP, OTHER)
    with pytest.raises(PermissionError):
        w.oa.set_archived(APP, True, actor=OTHER)
    with pytest.raises((PermissionError, ValueError)):
        w.auto.set_automation(APP, NEW, actor=OTHER, kind="python")
    w.oa.update_app(APP, {"app_actions": {
        "ping": {"connection": "field_notes", "entry": "run", "label": "Ping", "who": "managers"}}}, actor=OWNER)
    tok = w.routes.mint_token(APP, OTHER)
    r = w.apps.post(f"{w.routes._TOKEN_PREFIX}{tok}/{w.routes._RESERVED}/act/ping", json={"dry_run": False})
    assert r.status_code == 403


def test_group_member_is_seen_everywhere_the_same(grp):
    w = grp
    from neo.domain import access_requests, browser_rule
    assert access_requests.has_access("app", APP, OTHER)
    assert browser_rule._prepare_app(_held(w, OTHER), {"app": APP}, [])
    assert w.oa.copy_app(APP, actor=OTHER, new_slug="theirs")["slug"] == "theirs"


def test_a_stranger_gets_nothing(grp):
    w = grp
    res = w.runner.run(APP, requester="nobody@example.com")
    assert res.status == "refused" and "not shared with" in res.error


# --- 6. no server path -----------------------------------------------------

def test_run_answer_holds_no_server_path(w):
    from neo.web.routes import apps_run
    res = w.runner.RunResult(False, 1, "/var/lib/neo/runs/1", "infra",  # install-path-ok: made-up path the answer must not show
                             error="no result.json (rc=1): open /var/lib/neo/runs/1/result.json failed",  # install-path-ok: made-up path the answer must not show
                             screenshot="/var/lib/neo/runs/1/shot.png")  # install-path-ok: made-up path the answer must not show
    out = json.dumps(apps_run._payload(res))
    assert "/var/lib" not in out and "rc=1" in out
    assert json.loads(out)["screenshot"] is True


def test_run_history_holds_no_server_path(w):
    w.auto.record_run(APP, version=1, requester=OWNER, task_number=None, device=None,
                      status="ok", run_dir="/var/lib/neo/runs/1")  # install-path-ok: made-up path the answer must not show
    from neo.web.routes import apps_run

    class R:
        session = {"user": {"email": OWNER}}
    out = apps_run.api_get_automation(APP, R())
    assert out["runs"] and "/var/lib" not in json.dumps(out, default=str)


def test_disconnect_answer_holds_no_server_path(monkeypatch):
    from neo.core import integrations_registry as reg
    from neo.web.routes import api

    class I:
        display_name = "Acme"
    monkeypatch.setattr(api, "_user_from_session", lambda r: {"email": OWNER})
    monkeypatch.setattr(api, "_integrations_canon", lambda r: OWNER)
    monkeypatch.setattr(reg, "get_integration", lambda *a, **k: I())
    monkeypatch.setattr(reg, "disconnect", lambda *a, **k: {"moved": [Path("/var/lib/neo/x.json")]})  # install-path-ok: made-up path the answer must not show
    r = api.api_integration_disconnect("acme", None)
    assert b"/var/lib" not in r.body and json.loads(r.body)["message"] == "Acme: disconnected."


def test_an_app_action_answers_without_paths(w, monkeypatch):
    from types import SimpleNamespace
    from neo.domain import app_actions
    monkeypatch.setattr(app_actions, "viewer_grant", lambda *a, **k: SimpleNamespace(token_path="/x"))
    monkeypatch.setattr(app_actions, "account_hint", lambda p: "")
    here = "/var/lib/neo/apps/field_notes/runs/1"  # install-path-ok: made-up path the answer must not show

    def failed(slug, **kw):
        return w.runner.RunResult(False, 1, here, "error", error=f"rc=1 see {here}/out.txt",
                                  log=[f"wrote {here}/a", "read /etc/hosts"])
    out = app_actions.perform(APP, w.oa.get_spec(APP), "ping", viewer=USER, can_manage=False,
                              params={}, dry_run=False, runner=failed)
    assert out.status == 502 and "rc=1" in out["detail"]
    assert "/var/" not in json.dumps(out) and "/etc/" not in json.dumps(out)


def test_a_turn_may_not_start_a_script_action_by_calling_it_a_dry_run(w, monkeypatch):
    from neo.core import turn_principal
    url = f"{w.routes._TOKEN_PREFIX}{w.routes.mint_token(APP, OWNER)}/{w.routes._RESERVED}/act/ping"
    ran = []
    from neo.domain import app_actions
    monkeypatch.setattr(app_actions, "perform",
                        lambda *a, **k: ran.append(1) or app_actions.Outcome(200, ok=True))
    assert w.apps.post(url, json={"dry_run": True}).status_code == 200 and ran == [1]
    monkeypatch.setattr(turn_principal, "by_turn", lambda: True)
    r = w.apps.post(url, json={"dry_run": True})
    assert (r.status_code, r.json()["error"], ran) == (403, "human_tap_only", [1])
