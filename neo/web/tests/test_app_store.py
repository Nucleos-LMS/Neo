"""App Store slices: releases, install pin, permission diff, public refusal."""
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

OWNER = "blair@example.com"
USER = "casey@example.com"
SLUG = "acme_media"


@pytest.fixture()
def store(monkeypatch, tmp_path):
    """A Neo in which SLUG is a real app: a release is made from the app itself."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "s.db"))
    monkeypatch.setenv("NEO_APPS_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APPS_ROOT", str(tmp_path / "apps"))
    from neo.core.storage import Store
    from neo.domain import app_store, org_apps
    Store(tmp_path / "s.db")
    _app(SLUG)
    monkeypatch.setattr(org_apps, "can_manage", lambda slug, actor: actor == OWNER)
    return app_store


def _app(slug):
    from neo.domain import org_apps
    org_apps.add_app({"slug": slug, "display_name": slug.replace("_", " ").title(),
                      "kind": "app", "identity_mode": "org"}, created_by=OWNER)


def _is(perms=(), egress=(), slug=SLUG):
    """The owner makes the app ask for exactly this."""
    from neo.domain import org_apps
    org_apps.update_app(slug, {"permissions": list(perms), "egress_domains": list(egress)},
                        actor=OWNER)


def _rel(s, v, perms=(), egress=(), scan="pass", sha=""):
    _is(perms, egress)
    s.publish_release(SLUG, v, sha, actor=OWNER)
    s.record_scan(SLUG, v, scan)


def _commit(slug=SLUG, text=b"<p>one</p>"):
    """The app gets this page, committed in its own history: the full sha."""
    from neo.domain import app_git, app_ui
    app_ui.put_file(slug, "index.html", text, actor=OWNER)
    return app_git.commit_changeset(slug, {"index.html": text}, message="m", actor=OWNER)["sha"]


def _script_is(src):
    from neo.domain import app_automations
    app_automations.set_automation(SLUG, src, actor=OWNER, kind="python")


def test_semver_must_be_strict_and_increasing(store):
    for bad in ("1", "1.0", "v1.0.0", "1.0.0-rc1", "01.0.0"):
        with pytest.raises(ValueError):
            store.parse_semver(bad)
    _rel(store, "1.2.0")
    with pytest.raises(ValueError):
        store.publish_release(SLUG, "1.1.9", actor=OWNER)
    with pytest.raises(ValueError):
        store.publish_release(SLUG, "1.2.0", actor=OWNER)
    assert [r["version"] for r in store.list_releases(SLUG)] == ["1.2.0"]


def test_only_owner_publishes_and_yanks(store):
    with pytest.raises(PermissionError):
        store.publish_release(SLUG, "1.0.0", actor=USER)
    _rel(store, "1.0.0")
    with pytest.raises(PermissionError):
        store.yank(SLUG, "1.0.0", actor=USER, reason="x")
    with pytest.raises(ValueError):
        store.yank(SLUG, "1.0.0", actor=OWNER, reason=" ")


def test_install_needs_passing_scan_and_not_yanked(store):
    _rel(store, "1.0.0", scan="pending")
    with pytest.raises(ValueError):
        store.install(SLUG, USER, accept_permissions=True)
    store.record_scan(SLUG, "1.0.0", "pass")
    store.yank(SLUG, "1.0.0", actor=OWNER, reason="bad")
    with pytest.raises(ValueError):
        store.install(SLUG, USER, "1.0.0", accept_permissions=True)


def test_install_pins_version_and_ignores_later_releases(store):
    _rel(store, "1.0.0")
    inst = store.install(SLUG, USER, accept_permissions=True)
    _rel(store, "1.1.0")
    assert store.get_install(SLUG, USER)["pinned_version"] == "1.0.0"
    assert inst["pinned_version"] == "1.0.0"
    assert store.available_update(SLUG, USER)["release"]["version"] == "1.1.0"
    assert store.get_install(SLUG, USER)["pinned_version"] == "1.0.0"  # opt-in


def test_install_requires_acceptance_when_permissions_exist(store):
    _rel(store, "1.0.0", perms=["files"])
    with pytest.raises(PermissionError):
        store.install(SLUG, USER, accept_permissions=False)
    assert store.get_install(SLUG, USER) is None


def test_permission_diff_sentences_and_growth(store):
    old = {"permissions": ["files"], "egress": ["a.example.com"]}
    new = {"permissions": ["files", "device_browser", "mystery"], "egress": ["b.example.com"]}
    d = store.permission_diff(old, new)
    assert d["needs_grant"]
    assert any("browser on your OWN computer" in s for s in d["added"])
    assert "Other access: mystery" in d["added"]
    assert "It will now be able to contact b.example.com." in d["added"]
    assert "It no longer contacts a.example.com." in d["removed"]


def test_shrinking_never_needs_grant(store):
    d = store.permission_diff({"permissions": ["files"], "egress": ["a.com"]},
                              {"permissions": [], "egress": []})
    assert not d["needs_grant"] and len(d["removed"]) == 2


def test_update_with_growth_requires_regrant(store):
    _rel(store, "1.0.0", perms=["files"])
    store.install(SLUG, USER, accept_permissions=True)
    _rel(store, "1.1.0", perms=["files", "voice_events"])
    with pytest.raises(PermissionError, match="regrant_required"):
        store.update_install(SLUG, USER)
    assert store.get_install(SLUG, USER)["pinned_version"] == "1.0.0"
    got = store.update_install(SLUG, USER, accept_permissions=True)
    assert got["pinned_version"] == "1.1.0"
    assert "voice_events" in got["granted_permissions"]


def test_update_without_growth_needs_no_regrant(store):
    _rel(store, "1.0.0", perms=["files"])
    store.install(SLUG, USER, accept_permissions=True)
    _rel(store, "1.0.1", perms=["files"])
    assert store.update_install(SLUG, USER)["pinned_version"] == "1.0.1"


def test_failed_or_yanked_update_is_not_offered(store):
    _rel(store, "1.0.0")
    store.install(SLUG, USER, accept_permissions=True)
    _rel(store, "1.1.0", scan="fail")
    assert store.available_update(SLUG, USER) is None


def test_public_visibility_stays_refused(monkeypatch, tmp_path):
    """Pinned until lane I's RELEASE_GATE says PASS; flip this test with it."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "p.db"))
    from neo.domain import org_apps
    with pytest.raises(ValueError, match="public apps are not enabled"):
        org_apps.add_app({"slug": SLUG, "display_name": "A", "kind": "api_key",
                          "identity_mode": "org"},
                         created_by=OWNER, visibility="public")
    with pytest.raises(ValueError, match="public apps are not enabled"):
        org_apps.set_visibility(SLUG, "public", actor=OWNER)


# --- slice 3: fork provenance -----------------------------------------------

SRC = "acme_media"
DST = "acme_media_copy"
SHA_A, SHA_B = "a" * 40, "b" * 40


def test_fork_records_source_release_and_label(store):
    sha = _commit()
    _rel(store, "1.2.0", sha=sha)
    o = store.record_fork(DST, SRC, sha, actor=OWNER)
    assert (o["source_slug"], o["source_version"], o["source_sha"]) == (SRC, "1.2.0", sha)
    assert store.provenance_label(DST) == f"Forked from {SRC} 1.2.0"
    assert store.provenance_label(SRC) is None


def test_fork_at_unreleased_sha_labels_short_sha(store):
    _rel(store, "1.0.0")
    store.record_fork(DST, SRC, SHA_B, actor=OWNER)
    assert store.provenance_label(DST) == f"Forked from {SRC} {SHA_B[:12]}"


def test_fork_origin_written_once(store):
    store.record_fork(DST, SRC, SHA_A, actor=OWNER)
    with pytest.raises(ValueError, match="already records"):
        store.record_fork(DST, "other", SHA_B, actor=OWNER)
    assert store.fork_origin(DST)["source_slug"] == SRC


def test_fork_first_release_is_0_1_0_and_inherits_no_grants(store, monkeypatch):
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "can_manage", lambda slug, actor: actor == OWNER)
    _app(DST)
    _rel(store, "2.0.0", perms=["files"])
    store.install(SRC, USER, accept_permissions=True)
    store.record_fork(DST, SRC, SHA_A, actor=OWNER)
    with pytest.raises(ValueError, match="0.1.0"):
        store.publish_release(DST, "2.0.1", actor=OWNER)
    _is(["files"], slug=DST)
    assert store.publish_release(DST, "0.1.0", actor=OWNER)["permissions"] == ["files"]
    assert store.get_install(DST, USER) is None
    store.publish_release(DST, "0.2.0", actor=OWNER)  # later versions free


def test_release_names_a_full_real_sha_or_none(store):
    for bad in ("abc123", "A" * 40, "g" * 40, "a" * 40 + "\n"):
        with pytest.raises(ValueError, match="40-character"):
            store.publish_release(SLUG, "1.0.0", bad, actor=OWNER)
    with pytest.raises(ValueError, match="own history"):
        store.publish_release(SLUG, "1.0.0", SHA_A, actor=OWNER)
    assert store.list_releases(SLUG) == []
    assert store.publish_release(SLUG, "1.0.0", actor=OWNER)["commit_sha"] == ""


def test_fork_app_wires_app_git_and_provenance(store, monkeypatch):
    from neo.domain import app_git
    sha = _commit()
    monkeypatch.setattr(app_git, "fork", lambda s, d, actor: {"from": s, "to": d, "forked": True})
    monkeypatch.setattr(app_git, "log", lambda s, limit: [{"sha": sha}])
    _rel(store, "1.0.0", sha=sha)
    out = store.fork_app(SRC, DST, actor=OWNER)
    assert out["origin"]["source_version"] == "1.0.0"
    monkeypatch.setattr(app_git, "fork", lambda s, d, actor: {"forked": False})
    assert "origin" not in store.fork_app(SRC, "other_copy", actor=OWNER)
    assert store.fork_origin("other_copy") is None


# --- slice 4: scan runner ---------------------------------------------------

OK = {"lint": lambda r: (True, "clean")}


def test_scan_pass_makes_installable(store):
    store.publish_release(SLUG, "1.0.0", actor=OWNER)
    assert store.scan_release(SLUG, "1.0.0", OK)["state"] == "pass"
    assert store.install(SLUG, USER, accept_permissions=True)


def test_scan_failing_or_raising_check_fails(store):
    store.publish_release(SLUG, "1.0.0", actor=OWNER)

    def boom(r):
        raise RuntimeError("scanner crashed")
    res = store.scan_release(SLUG, "1.0.0", {"lint": OK["lint"], "redteam": boom})
    assert res["state"] == "fail"
    assert "scanner crashed" in res["checks"]["redteam"]["detail"]
    with pytest.raises(ValueError):
        store.scan_release(SLUG, "1.0.0", {})


def test_growth_needs_super_admin_review(store, monkeypatch):
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "_is_super", lambda e: e == "root@example.com")
    store.publish_release(SLUG, "1.0.0", actor=OWNER)
    store.scan_release(SLUG, "1.0.0", OK)
    _is(egress=["new.example.com"])
    store.publish_release(SLUG, "1.1.0", actor=OWNER)
    res = store.scan_release(SLUG, "1.1.0", OK)
    assert res["state"] == "pending" and res["review_required"]
    assert store.latest_installable(SLUG)["version"] == "1.0.0"
    with pytest.raises(PermissionError):
        store.approve_review(SLUG, "1.1.0", reviewer=OWNER)
    store.approve_review(SLUG, "1.1.0", reviewer="root@example.com")
    assert store.latest_installable(SLUG)["version"] == "1.1.0"
    with pytest.raises(ValueError):
        store.approve_review(SLUG, "1.0.0", reviewer="root@example.com")


# --- HTTP routes -------------------------------------------------------------

@pytest.fixture()
def client(store, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.domain import org_apps
    from neo.web.routes import app_store as routes
    who = {"email": USER}
    monkeypatch.setattr(routes, "_user_from_session", lambda req: {"email": who["email"]} if who["email"] else None)
    monkeypatch.setattr(org_apps, "can_view", lambda slug, v: True)
    app = FastAPI()
    routes.register_router(app)
    c = TestClient(app)
    c.who = who
    return c


def test_routes_require_a_session(client):
    client.who["email"] = None
    assert client.get(f"/api/app-store/{SLUG}/releases").status_code == 401
    assert client.post(f"/api/app-store/{SLUG}/install", json={}).status_code == 401


def test_route_install_needs_accept_and_pins(client, store):
    _rel(store, "1.0.0", perms=("files",))
    r = client.post(f"/api/app-store/{SLUG}/install", json={})
    assert r.status_code == 403 and r.json()["error"] == "permissions_not_accepted"
    r = client.post(f"/api/app-store/{SLUG}/install", json={"accept_permissions": "yes"})
    assert r.status_code == 403  # truthy string is not an accept
    r = client.post(f"/api/app-store/{SLUG}/install", json={"accept_permissions": True})
    assert r.status_code == 200 and r.json()["pinned_version"] == "1.0.0"


def test_route_update_is_opt_in_and_regrants(client, store):
    _rel(store, "1.0.0")
    client.post(f"/api/app-store/{SLUG}/install", json={})
    _rel(store, "1.1.0", perms=("files",))
    assert client.get(f"/api/app-store/{SLUG}/update").json()["update"]["release"]["version"] == "1.1.0"
    assert client.get(f"/api/app-store/{SLUG}/releases").status_code == 200
    r = client.post(f"/api/app-store/{SLUG}/update", json={})
    assert r.status_code == 403 and r.json()["error"] == "regrant_required"
    assert client.post(f"/api/app-store/{SLUG}/update", json={"accept_permissions": True}).status_code == 200


def test_route_publish_and_yank_are_owner_only(client, store):
    body = {"version": "1.0.0", "commit_sha": ""}
    assert client.post(f"/api/app-store/{SLUG}/releases", json=body).status_code == 403
    client.who["email"] = OWNER
    assert client.post(f"/api/app-store/{SLUG}/releases", json=body).status_code == 200
    assert client.post(f"/api/app-store/{SLUG}/releases/1.0.0/yank", json={}).status_code == 400
    assert client.post(f"/api/app-store/{SLUG}/releases/1.0.0/yank", json={"reason": "bad"}).status_code == 200


def test_route_review_is_super_admin_only(client, store):
    client.who["email"] = USER
    r = client.post(f"/api/app-store/{SLUG}/releases/1.0.0/review")
    assert r.status_code == 403


def test_route_hides_app_from_non_viewer(client, store, monkeypatch):
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "can_view", lambda slug, v: False)
    assert client.get(f"/api/app-store/{SLUG}/releases").status_code == 404
    assert client.post(f"/api/app-store/{SLUG}/install", json={}).status_code == 404


# --- round 2: real lint wired as a scan check -------------------------------

GOOD = "def run(app):\n    app.log('hi')\n"
BAD = "import subprocess\ndef run(app):\n    subprocess.run(['id'])\n"
HELPER = "def fmt(x):\n    return str(x)\n"


def _script(src, v=3):
    return lambda slug: {"version": v, "sha256": "f" * 64, "source": src}


def _lint(store, *, script=None, tree=None):
    from functools import partial
    return partial(store.lint_check,
                   stored_script=script or (lambda slug: None),
                   tree_sources=lambda slug, sha: dict(tree or {}))


def test_default_checks_include_real_lint(store):
    assert store.default_checks()["script_lint"] is store.lint_check


def test_lint_check_passes_clean_script_and_names_what_it_linted(store):
    _rel(store, "1.0.0", scan="pending")
    res = store.scan_release(SLUG, "1.0.0", {"script_lint": _lint(
        store, script=_script(GOOD), tree={"lib/helper.py": HELPER})})
    assert res["state"] == "pass"
    detail = res["checks"]["script_lint"]["detail"]
    assert "script v3" in detail and "lib/helper.py" in detail


def test_lint_check_fails_forbidden_import_in_stored_script(store):
    _rel(store, "1.0.0", scan="pending")
    res = store.scan_release(SLUG, "1.0.0", {"script_lint": _lint(store, script=_script(BAD))})
    assert res["state"] == "fail"
    assert "subprocess" in res["checks"]["script_lint"]["detail"]
    assert not store.installable(store.get_release(SLUG, "1.0.0"))


def test_lint_check_fails_forbidden_call_in_tree_file(store):
    _rel(store, "1.0.0", scan="pending")
    tree = {"lib/x.py": "def f():\n    return eval('1')\n"}
    res = store.scan_release(SLUG, "1.0.0", {"script_lint": _lint(store, tree=tree)})
    assert res["state"] == "fail"
    assert "lib/x.py" in res["checks"]["script_lint"]["detail"]


def test_lint_check_helper_without_run_is_fine_but_script_without_run_fails(store):
    _rel(store, "1.0.0", scan="pending")
    ok = store.scan_release(SLUG, "1.0.0", {"script_lint": _lint(store, tree={"h.py": HELPER})})
    assert ok["state"] == "pass"
    _rel(store, "1.0.1", scan="pending")
    bad = store.scan_release(SLUG, "1.0.1", {"script_lint": _lint(store, script=_script(HELPER))})
    assert bad["state"] == "fail"


def test_lint_check_reader_crash_fails_scan(store):
    _rel(store, "1.0.0", scan="pending")

    def boom(slug, sha):
        raise OSError("git object store unreadable")
    from functools import partial
    chk = partial(store.lint_check, stored_script=lambda s: None, tree_sources=boom)
    res = store.scan_release(SLUG, "1.0.0", {"script_lint": chk})
    assert res["state"] == "fail"
    assert "unreadable" in res["checks"]["script_lint"]["detail"]


def test_lint_check_declarative_app_passes(store):
    _rel(store, "1.0.0", scan="pending")
    res = store.scan_release(SLUG, "1.0.0", {"script_lint": _lint(store)})
    assert res["state"] == "pass"
    assert "declarative" in res["checks"]["script_lint"]["detail"]


def test_route_publish_scans_at_once(client, store, monkeypatch):
    client.who["email"] = OWNER
    body = {"version": "1.0.0", "commit_sha": ""}
    r = client.post(f"/api/app-store/{SLUG}/releases", json=body)
    assert r.status_code == 200 and r.json()["scan"]["state"] == "pass"
    assert store.installable(store.get_release(SLUG, "1.0.0"))
    # a release whose script the lint refuses is published but never installable
    from neo.domain import app_automations
    with monkeypatch.context() as m:        # stored before the rule existed
        m.setattr(app_automations, "lint_source", lambda src: [])
        _script_is(BAD)
    r = client.post(f"/api/app-store/{SLUG}/releases", json={**body, "version": "1.0.1"})
    assert r.json()["scan"]["state"] == "fail"
    assert not store.installable(store.get_release(SLUG, "1.0.1"))


# --- round 2: catalog -------------------------------------------------------

SPECS = [{"slug": SLUG, "display_name": "Acme Media", "_owner": OWNER, "category": "Media"},
         {"slug": "no_release", "display_name": "Nothing Yet"}]


def test_catalog_lists_only_installable_with_plain_access(store):
    _rel(store, "1.0.0", perms=("files",), egress=("media.example.org",))
    out = store.catalog(USER, specs=SPECS)
    assert [a["slug"] for a in out] == [SLUG]
    a = out[0]
    assert a["latest"]["version"] == "1.0.0" and a["installed"] is None
    assert any("example.org" in s for s in a["access"])
    assert all("files" != s for s in a["access"])  # sentences, not raw ids


def test_catalog_shows_pin_and_update(store):
    _rel(store, "1.0.0")
    store.install(SLUG, USER, accept_permissions=True)
    _rel(store, "1.1.0", perms=("files",))
    a = store.catalog(USER, specs=SPECS)[0]
    assert a["installed"] == "1.0.0"
    assert a["update"]["release"]["version"] == "1.1.0"
    assert a["update"]["diff"]["needs_grant"] is True


def test_catalog_hides_yanked_and_failed(store):
    _rel(store, "1.0.0", scan="fail")
    assert store.catalog(USER, specs=SPECS) == []
    assert store.catalog("", specs=SPECS) == []


def test_route_catalog_needs_session_and_uses_session_viewer(client, store, monkeypatch):
    seen = {}
    monkeypatch.setattr(store, "catalog", lambda v: seen.setdefault("v", v) and [])
    client.who["email"] = None
    assert client.get("/api/app-store").status_code == 401
    client.who["email"] = USER
    assert client.get("/api/app-store?viewer=blair@example.com").status_code == 200
    assert seen["v"] == USER


def test_first_install_egress_reads_under_this_app_can(store):
    first = store.permission_diff(None, {"permissions": [], "egress": ["a.example.com"]})
    assert first["added"] == ["Contact a.example.com."]
    grown = store.permission_diff({"permissions": [], "egress": []},
                                  {"permissions": [], "egress": ["a.example.com"]})
    assert grown["added"] == ["It will now be able to contact a.example.com."]
