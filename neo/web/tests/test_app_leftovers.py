"""A deleted app leaves nothing for the next owner of its name.

A slug can be registered again by anyone. Pinned here: what goes with the app,
what is kept on purpose, and what happens to work that was under way."""
from __future__ import annotations

import importlib
import json
import os
import sys
import threading
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

OLD, NEW = "blair@example.com", "finley@example.com"
SLUG = "acme_portal"
SPEC = {"slug": SLUG, "display_name": "Acme Portal", "kind": "app",
        "identity_mode": "org"}
IID = "0123456789abcdef"
SCRIPT = "def run(app):\n    return 1\n"


@pytest.fixture()
def oa(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("NEO_CREDS_DIR", str(tmp_path / "creds"))
    monkeypatch.setenv("ECHO_APP_SERVICE_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APP_STATE_ROOT", str(tmp_path / "state"))
    (tmp_path / "creds").mkdir()
    from neo.domain import org_apps as mod
    importlib.reload(mod)
    from neo.core.storage import Store
    Store(tmp_path / "state.db")
    mod.add_app(dict(SPEC), created_by=OLD)
    return mod


def _sql(oa, q, *a):
    conn = oa._conn()
    try:
        rows = [tuple(r) for r in conn.execute(q, a).fetchall()]
        conn.commit()
        return rows
    finally:
        conn.close()


def _again(oa, slug=SLUG, **kw):
    oa.add_app({**SPEC, "slug": slug, **kw}, created_by=NEW)


def _files(oa):
    from neo.domain import app_installs
    client = app_installs.client_path(SLUG)
    token = app_installs._cred_path(SLUG, IID)
    other = app_installs._cred_path(SLUG + "__x", IID)
    for p in (client, token, other):
        p.write_text("{}")
    return client, token, other


def _install_row(oa):
    from neo.domain import app_installs
    app_installs._conn().close()
    _sql(oa, "INSERT INTO app_installs VALUES (?,?,'google','c.example','a@c.example',"
             "'oauth','active','{}',1,1)", IID, SLUG)


def _store_rows(oa):
    from neo.domain import app_store
    app_store._db().close()
    for t in ("app_releases", "app_store_installs", "app_store_forks"):
        cols = [(r[1], r[2]) for r in _sql(oa, f"PRAGMA table_info({t})")]
        vals = [SLUG if c == "slug" else (1 if "INT" in ty else "x") for c, ty in cols]
        _sql(oa, f"INSERT INTO {t} VALUES ({','.join('?' * len(vals))})", *vals)


def _count(oa, table, col="slug"):
    return _sql(oa, f"SELECT COUNT(*) FROM {table} WHERE {col} = ?", SLUG)[0][0]


def test_store_and_customer_installs_go_with_the_app(oa):
    _store_rows(oa)
    _install_row(oa)
    client, token, other = _files(oa)
    assert oa.remove_app(SLUG)
    for t in ("app_releases", "app_store_installs", "app_store_forks", "app_installs"):
        assert _count(oa, t) == 0, t
    assert not client.exists() and not token.exists()
    assert other.exists()       # another app's, with a longer name


@pytest.mark.parametrize("google_says", ["ok", "no", "already"])
def test_deleting_an_app_ends_its_customers_google_tokens(oa, monkeypatch, google_says):
    """A copy of the token (a backup) must not outlive the app."""
    from neo.domain import app_installs
    asked = []

    def http(method, url, *, data=None, **k):
        asked.append((method, url, data))
        if google_says == "no":
            raise OSError("no network")
        if google_says == "already":
            raise app_installs.GoogleError(400, {"error": "invalid_token"})
    monkeypatch.setattr(app_installs, "_http", http)
    monkeypatch.setattr(app_installs, "_REVOKE_AGAIN_AFTER", (0, 0))
    from neo.core import self_improve
    monkeypatch.setattr(self_improve, "super_admin_emails", lambda store: ["admin@example.com"])
    _, token, other = _files(oa)
    for p, t in ((token, "mine"), (other, "someone-elses")):
        p.write_text(json.dumps({"mode": "oauth", "refresh_token": t}))
    assert oa.remove_app(SLUG)
    for t in threading.enumerate():
        if t.name == f"revoke-{SLUG}":
            t.join(10)
    # Tried again before giving up, and then the admins are told.
    assert asked == [("POST", app_installs.GOOGLE["revoke_uri"], {"token": "mine"})] * (3 if google_says == "no" else 1)
    told = _sql(oa, "SELECT user_email, title FROM notifications")
    assert [w for w, _ in told] == (["admin@example.com"] if google_says == "no" else [])
    assert all(SLUG in t for _, t in told)
    assert not token.exists() and other.exists()


def test_the_audit_log_is_kept_but_the_next_owner_cannot_read_it(oa):
    from neo.domain import app_actions
    app_actions._conn().close()
    _sql(oa, "INSERT INTO app_action_log (ts, slug, action, dry_run, status)"
             " VALUES (1, ?, 'move', 0, 'ok')", SLUG)
    oa.remove_app(SLUG)
    _again(oa)
    assert app_actions.audit_rows(SLUG) == []
    (kept,), = _sql(oa, "SELECT slug FROM app_action_log")
    assert kept.startswith(SLUG + "#deleted-")


@pytest.mark.parametrize("had_scope", [True, False])
def test_a_write_grant_is_not_inherited(oa, had_scope):
    from neo.domain import app_actions
    app_actions.ceilings()
    full = json.dumps({"ou_roots": ["/Lab"], "device_serials": [], "device_origins": {}})
    _sql(oa, "INSERT INTO app_action_ceilings (kind, key, ceiling, set_by, set_at)"
             " VALUES ('connection', ?, ?, 'x', 1)", SLUG, full)
    if had_scope:
        app_actions._conn().close()
        _sql(oa, "INSERT INTO app_action_scopes VALUES (?,?,'x',1,'')", SLUG, full)
    assert app_actions.effective_scope(SLUG)["ou_roots"] == ["/Lab"]
    oa.remove_app(SLUG)
    _again(oa)
    assert not (app_actions.effective_scope(SLUG) or {}).get("ou_roots")
    assert app_actions.ceiling_for(SLUG)["ou_roots"] == ["/Lab"]


def test_connection_grants_end_with_the_app(oa):
    _sql(oa, "INSERT INTO connection_sharing (slug, policy) VALUES (?, 'org')", SLUG)
    _sql(oa, "INSERT INTO connection_runtime (slug, runtime) VALUES (?, 'vps')", SLUG)
    _sql(oa, "INSERT INTO connection_grants (owner_email, borrower_email, provider,"
             " created_at, updated_at) VALUES ('a@x', 'b@x', ?, 1, 1)", SLUG)
    for st in ("pending", "denied"):
        _sql(oa, "INSERT INTO connection_borrow_requests (requester_email, owner_email,"
                 " slug, status, created_at) VALUES ('b@x', 'a@x', ?, ?, 1)", SLUG, st)
    oa.remove_app(SLUG)
    assert _count(oa, "connection_sharing") == _count(oa, "connection_runtime") == 0
    assert _count(oa, "connection_grants", "provider") == 0
    assert _sql(oa, "SELECT status FROM connection_borrow_requests") == [("denied",)]


def _stray(oa, slug):
    from neo.domain import app_automations as store
    store._conn().close()
    _sql(oa, "INSERT INTO app_automations VALUES (?, 'python', 1, ?, 'x', ?, 1, '')",
         slug, SCRIPT, OLD)
    return store


def test_leftovers_of_an_earlier_deletion_go_at_registration(oa):
    oa.remove_app(SLUG)
    store = _stray(oa, SLUG)
    _install_row(oa)
    client, token, _ = _files(oa)
    _again(oa)
    assert store.get_automation(SLUG) is None
    assert _count(oa, "app_installs") == 0
    assert not token.exists()
    assert client.exists()      # an operator may place this one first


def test_an_update_keeps_the_script(oa):
    from neo.domain import app_automations as store
    store.set_automation(SLUG, SCRIPT, actor=OLD, kind="python")
    oa.add_app({**SPEC, "display_name": "Renamed"}, created_by=OLD)
    assert store.get_automation(SLUG)


def test_a_shipped_app_keeps_a_script_stored_before_its_record(oa, monkeypatch):
    from neo.domain import app_seed
    monkeypatch.setattr(app_seed, "_seeds_cache", {"shipped_app": {"spec": {}}})
    store = _stray(oa, "shipped_app")
    assert not oa.remove_app("shipped_app")     # no record: nothing deleted
    assert store.get_automation("shipped_app")
    _again(oa, "shipped_app")
    assert store.get_automation("shipped_app")


# --- work that was under way ---


def _replace(oa):
    oa.remove_app(SLUG)
    _again(oa)


def test_a_run_started_for_the_old_app_is_not_recorded_for_the_new_one(oa):
    from neo.domain import app_automations as store
    stamp = oa.record_stamp(SLUG)
    kw = dict(version=1, requester=OLD, task_number=None, device=None, status="running")
    assert store.record_run(SLUG, stamp=stamp, **kw)
    _replace(oa)
    with pytest.raises(store.AppGone):
        store.record_run(SLUG, stamp=stamp, **kw)
    assert store.recent_runs(SLUG) == []
    assert store.record_run("no_record", stamp=None, **kw)     # built-in, no row


def test_a_script_saved_during_the_deletion_does_not_land(oa, monkeypatch):
    from neo.domain import app_automations as store
    real = store.lint_source

    def lint(src):
        _replace(oa)
        return real(src)
    monkeypatch.setattr(store, "lint_source", lint)
    with pytest.raises(store.AppGone):
        store.set_automation(SLUG, SCRIPT, actor=OLD, kind="python")
    monkeypatch.undo()


def _facts():
    from neo.web import automations
    return automations.landing_facts(SLUG)


def _land(oa, monkeypatch, stamp):
    from neo.web import automations
    got = []
    monkeypatch.setattr(automations, "merge_result_into_card",
                        lambda w, o, r: got.append((w["app"], o)) or "merged")
    return automations.land_result(SLUG, stamp, None, {"n": 1}), got


def _with_card(oa):
    oa.add_app({**SPEC, "schedule": {"every": "hourly", "writes": {
        "app": "acme_card", "key": "k", "scope": "shared"}}}, created_by=OLD)


def test_a_result_lands_only_for_the_app_that_ran(oa, monkeypatch):
    _with_card(oa)
    stamp = _facts()
    oa.add_app({**SPEC, "slug": "acme_card"}, created_by=OLD)
    assert _land(oa, monkeypatch, stamp) == ("merged", [("acme_card", OLD)])
    note, got = _land(oa, monkeypatch, (("someone", 1), *stamp[1:]))
    assert "deleted during the run" in note and got == []


@pytest.mark.parametrize("change", ["schedule", "script"])
def test_a_run_of_what_was_there_before_the_change_does_not_land(oa, monkeypatch, change):
    """The yes showed the new script and schedule; an older run ends after it."""
    from neo.domain import app_automations
    script = {"sha256": "old"}
    monkeypatch.setattr(app_automations, "get_automation", lambda slug: dict(script))
    _with_card(oa)
    oa.add_app({**SPEC, "slug": "acme_card"}, created_by=OLD)
    stamp = _facts()
    if change == "script":
        script["sha256"] = "new"
    else:
        oa.update_app(SLUG, {"schedule": {"every": "daily", "writes": {
            "app": "acme_card", "key": "k", "scope": "shared"}}}, actor=OLD)
    note, got = _land(oa, monkeypatch, stamp)
    assert "changed during the run" in note and got == []
    assert _land(oa, monkeypatch, _facts())[0] == "merged"


def test_a_result_does_not_land_in_a_strangers_card(oa, monkeypatch):
    _with_card(oa)
    stamp = _facts()
    note, got = _land(oa, monkeypatch, stamp)
    assert "there is no app" in note and got == []
    _again(oa, "acme_card")
    note, got = _land(oa, monkeypatch, stamp)
    assert "cannot see" in note and got == []


def test_a_result_does_not_land_where_only_managers_may_write(oa, monkeypatch):
    _with_card(oa)
    stamp = _facts()
    oa.add_app({**SPEC, "slug": "acme_card", "data_acl": [
        {"key": "k", "write": "managers"}]}, created_by=NEW)
    oa.share_app("acme_card", OLD, actor=NEW)
    note, got = _land(oa, monkeypatch, stamp)
    assert "only the managers" in note and got == []
    oa.add_owner("acme_card", OLD, actor=NEW)
    assert _land(oa, monkeypatch, stamp)[1] == [("acme_card", OLD)]


# --- a service's own data folder ---


@pytest.fixture()
def svc(oa, monkeypatch):
    from neo.domain import app_service
    importlib.reload(app_service)
    stopped = []
    monkeypatch.setattr(app_service, "take_down", lambda slug, *a: stopped.append(slug))
    return app_service, stopped


def _service(oa, svc, port=True):
    """Pretend the app had a service that ran and wrote data."""
    svc[0].state_dir(SLUG).mkdir(parents=True)
    if port:
        real = oa.get_spec
        oa.get_spec = lambda slug, *a: (
            {**(real(slug, *a) or {}), "port": 1} if real(slug, *a) else None)


@pytest.mark.parametrize("port", [True, False])
def test_a_service_is_stopped_and_its_data_is_not_handed_on(oa, svc, port):
    from neo.domain import app_leftovers
    real = oa.get_spec
    _service(oa, svc, port)
    assert oa.remove_app(SLUG)
    oa.get_spec = real
    assert svc[1] == [SLUG]      # a data folder is trace enough to check
    _again(oa)
    with pytest.raises(ValueError, match="a deleted app named"):
        app_leftovers.claim_data(SLUG)
    with pytest.raises(ValueError, match="a deleted app named"):
        app_leftovers.claim_data(SLUG)       # and it stays refused
    svc[0].state_dir(SLUG).rmdir()                  # the administrator's part
    app_leftovers.claim_data(SLUG)


def _folders(svc):
    """What systemd makes: the data in private/, and a link to it."""
    link = svc[0].state_dir(SLUG)
    real = link.parent / "private" / link.name
    real.mkdir(parents=True)
    link.symlink_to(real)
    return link, real


def _refused():
    from neo.domain import app_leftovers
    with pytest.raises(ValueError, match="a deleted app named") as e:
        app_leftovers.claim_data(SLUG)
    return str(e.value)


@pytest.fixture()
def closed():
    """private/ as on a real server: Neo's own account may not look inside."""
    if os.geteuid() == 0:
        pytest.skip("root can always look")
    shut = []

    def close(folder):
        folder.chmod(0)
        shut.append(folder)
    yield close
    for f in shut:
        f.chmod(0o700)


def test_deleting_only_the_link_does_not_hand_the_data_on(oa, svc):
    import shutil
    from neo.domain import app_leftovers
    link, real = _folders(svc)
    assert oa.remove_app(SLUG)
    _again(oa)
    link.unlink()
    _refused()
    shutil.rmtree(real)
    app_leftovers.claim_data(SLUG)


def test_what_neo_may_not_look_at_is_not_taken_for_gone(oa, svc, closed):
    """The link is gone, the data is not, and Neo's own account cannot see it.
    A later install as root, which can, must still refuse."""
    link, real = _folders(svc)
    oa.remove_app(SLUG)
    _again(oa)
    link.unlink()
    closed(real.parent)
    _refused()
    real.parent.chmod(0o700)
    _refused()


@pytest.mark.parametrize("root", ["my data; x", "plain"])
def test_the_command_names_the_two_folders_of_this_app_only(oa, monkeypatch, tmp_path, root):
    import shlex
    from neo.domain import app_service
    monkeypatch.setenv("ECHO_APP_STATE_ROOT", str(tmp_path / root))
    importlib.reload(app_service)
    monkeypatch.setattr(app_service, "take_down", lambda *a: None)
    link, real = _folders((app_service,))
    oa.remove_app(SLUG)
    _again(oa)
    command = _refused().split("To delete it: ")[1]
    assert shlex.split(command) == ["sudo", "rm", "-rf", str(link), str(real)]
    from neo.domain import app_leftovers
    for bad in ("../x", "a b", "", "x;y", "/"):
        with pytest.raises(ValueError) as e:
            app_leftovers.claim_data(bad)
        assert "rm -rf" not in str(e.value)


@pytest.mark.parametrize("trace", ["link", "data", "unit"])
def test_an_app_deleted_before_notes_were_kept_is_noticed(oa, svc, monkeypatch, tmp_path,
                                                          closed, trace):
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setattr(svc[0], "UNIT_DIR", units)
    link, real = _folders(svc)
    unit = units / oa.service_unit_name(SLUG)
    unit.write_text("x")
    os.utime(unit, (1, 1))
    if trace != "unit":
        unit.unlink()
    if trace != "link":
        link.unlink()
    if trace != "data":
        closed(real.parent)
    _sql(oa, "DELETE FROM org_apps WHERE slug = ?", SLUG)
    _again(oa)
    _refused()


def test_a_first_install_is_refused_where_neo_cannot_look(oa, svc, closed):
    """Every server with a service app has a closed private/, and there "no
    trace" is not "no data". Root can look, and then it is allowed."""
    from neo.domain import app_leftovers
    private = svc[0].state_dir(SLUG).parent / "private"
    private.mkdir(parents=True)
    closed(private)
    with pytest.raises(ValueError, match="cannot see whether"):
        app_leftovers.claim_data(SLUG)
    private.chmod(0o700)
    app_leftovers.claim_data(SLUG)


def test_a_service_taken_down_and_installed_again_keeps_its_data(oa, svc, monkeypatch,
                                                                 tmp_path, closed):
    """Also one taken down before notes were kept: its unit files are its own."""
    from neo.domain import app_leftovers
    monkeypatch.setattr(svc[0], "UNIT_DIR", tmp_path)
    _link, real = _folders(svc)
    closed(real.parent)
    unit = tmp_path / oa.service_unit_name(SLUG)
    unit.write_text("x")
    os.utime(unit, (2 ** 32, 2 ** 32))
    app_leftovers.claim_data(SLUG)


def test_taking_a_service_down_notes_whose_data_stays(oa, svc):
    """remove() hands the port back; then the app goes, and the link too."""
    link, _real = _folders(svc)
    svc[0].remove(SLUG)
    link.unlink()
    _sql(oa, "DELETE FROM org_apps WHERE slug = ?", SLUG)
    _again(oa)
    _refused()


def test_two_apps_without_an_owner_are_not_the_same_owner(oa, svc):
    _folders(svc)
    _sql(oa, "UPDATE org_apps SET owner_email = '', created_by = ''")
    oa.remove_app(SLUG)
    _again(oa)
    _sql(oa, "UPDATE org_apps SET owner_email = '', created_by = ''")
    _refused()


def test_the_log_of_an_earlier_app_is_not_shown(oa, svc, monkeypatch):
    import types
    ran = []
    monkeypatch.setattr(svc[0].subprocess, "run", lambda argv, **k: ran.append(argv)
                        or types.SimpleNamespace(stdout="", stderr=""))
    svc[0].journal(SLUG)
    created = oa.record_stamp(SLUG)[1]
    assert ran[0][ran[0].index("--since") + 1] == f"@{created}"


def test_the_same_owner_may_use_their_own_service_data_again(oa, svc):
    from neo.domain import app_leftovers
    app_leftovers.claim_data(SLUG)                  # as its install did
    _service(oa, svc, port=False)
    oa.remove_app(SLUG)
    oa.add_app(dict(SPEC), created_by=OLD)
    app_leftovers.claim_data(SLUG)


def test_an_old_thread_is_not_told_about_the_new_app(oa, monkeypatch):
    from neo.domain import app_threads
    monkeypatch.setattr(app_threads, "binding", lambda s, n: {"slug": SLUG, "viewer": OLD})
    assert "Acme Portal" in app_threads.context_block(None, 1, OLD)
    oa.remove_app(SLUG)
    _again(oa, note="x", display_name="a private matter")
    told = app_threads.context_block(None, 1, OLD)
    assert "no longer visible" in told
    assert "private matter" not in told and NEW not in told
    assert "private matter" in app_threads.context_block(None, 1, NEW)


# --- a delete that is cut short, and work that lands after it -------------------

def _saved(oa):
    from neo.domain import app_ui
    app_ui.put_file(SLUG, "index.html", b"OLD PAGE", actor=OLD)
    app_ui.data_put(SLUG, "notes", "OLD NOTES", scope="shared", viewer=OLD)
    return app_ui


def test_saved_data_does_not_outlive_a_cleanup_that_failed(oa, monkeypatch):
    from neo.domain import app_git
    ui = _saved(oa)

    def boom(*a, **k):
        raise __import__("sqlite3").OperationalError("database is locked")
    with monkeypatch.context() as m:
        m.setattr(ui, "_conn", boom)
        m.setattr(app_git, "remove", boom)
        assert oa.remove_app(SLUG, actor=OLD)
    _again(oa)
    assert ui.data_get(SLUG, "notes", scope="shared", viewer=NEW) is None
    assert ui.list_files(SLUG) == []


def test_a_key_does_not_outlive_a_delete_that_was_killed(oa, monkeypatch, tmp_path):
    oa.add_app({"slug": "acme_api", "display_name": "Acme", "kind": "api_key", "identity_mode": "org",
                "api_base_url": "https://a.example"}, created_by=OLD)
    key = tmp_path / "creds" / "acme_api_token.json"
    key.write_text("{}")

    class Killed(BaseException):
        pass

    def die(*a, **k):
        raise Killed
    monkeypatch.setattr(oa, "_bump_registry_cache", die)
    with pytest.raises(Killed):
        oa.remove_app("acme_api", actor=OLD)
    assert oa.get_spec("acme_api") is None      # the name is free ...
    assert not key.exists()                     # ... and leads to nothing


def test_a_file_saved_while_the_app_is_deleted_is_not_the_next_owners(oa, monkeypatch):
    ui = _saved(oa)
    real, first = ui._conn, [1]

    def late():
        if first:
            first.clear()
            oa.remove_app(SLUG, actor=OLD)
            _again(oa)
        return real()
    monkeypatch.setattr(ui, "_conn", late)
    with pytest.raises(ValueError, match="deleted"):
        ui.put_file(SLUG, "index.html", b"PLANTED", actor=OLD)
    assert ui.list_files(SLUG) == []


def test_removing_one_customer_tries_again_and_tells_the_admins_too(oa, monkeypatch):
    from neo.core import self_improve
    from neo.domain import app_installs
    _, token, _ = _files(oa)
    asked = []

    def http(method, url, **k):
        asked.append(url)
        raise RuntimeError("the line broke")
    monkeypatch.setattr(app_installs, "_http", http)
    monkeypatch.setattr(app_installs, "_REVOKE_AGAIN_AFTER", (0, 0))
    monkeypatch.setattr(self_improve, "super_admin_emails", lambda store: ["admin@example.com"])
    monkeypatch.setattr(app_installs, "get_install", lambda slug, iid: {"domain": "x.example"})
    monkeypatch.setattr(app_installs, "_cred_path", lambda slug, iid: token)
    monkeypatch.setattr(app_installs, "google_token", lambda path: "mine")
    monkeypatch.setattr(app_installs, "_set", lambda *a, **k: None)
    monkeypatch.setattr(app_installs, "mirror", lambda slug: [])
    assert app_installs.uninstall(SLUG, "1")["revoked"] is False
    end = time.monotonic() + 20
    while not (told := _sql(oa, "SELECT user_email FROM notifications")) and time.monotonic() < end:
        time.sleep(0.05)
    assert [tuple(r) for r in told] == [("admin@example.com",)]
    assert len(asked) == 4          # at once, then three times in the background
