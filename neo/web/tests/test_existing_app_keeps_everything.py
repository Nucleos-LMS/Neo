"""An app that EXISTS never loses what is stored under its name.

Deleting an app clears everything under its slug, and registering a name
clears what an earlier app left. Pinned here: nothing short of a real delete
does either. Each test fills every table that can hold rows for an app, plus
its files, and compares all of it before and after."""
from __future__ import annotations

import os
import sqlite3
import pathlib
import subprocess
import sys

import pytest

from neo.web.tests.test_app_leftovers import (  # noqa: F401 — oa is a fixture
    NEW, OLD, SCRIPT, SLUG, SPEC, _files, _sql, _stray, oa)

ADMIN = "avery@example.com"
KEY_COLUMNS = ("slug", "provider", "connection", "key")
# The record itself is meant to change, the marker belongs to the seeder, and
# add_app drops an approval (network, borrowed key) the saved spec does not use.
NOT_COMPARED = ("org_apps", "org_app_seeds", "org_app_private_net_approvals",
                "org_app_borrowed_key_approvals")


def _super_admin(oa):
    _sql(oa, "INSERT INTO users (email, role, created_at) VALUES (?, 'super_admin', 1)", ADMIN)
    return ADMIN


def _tables(oa):
    from neo.domain import (app_actions, app_automations, app_git, app_installs,
                            app_seed, app_store, app_ui)
    for opener in (app_actions._conn, app_automations._conn, app_git._conn,
                   app_installs._conn, app_store._db, app_ui._conn, app_seed._marker_conn):
        opener().close()
    app_actions.ceilings()
    out = {}
    for (t,) in _sql(oa, "SELECT name FROM sqlite_master WHERE type='table'"
                         " AND name NOT LIKE 'sqlite_%' AND sql NOT LIKE '%VIRTUAL%'"):
        info = _sql(oa, f"PRAGMA table_info({t})")
        key = next((c for c in KEY_COLUMNS if c in [r[1] for r in info]), None)
        if key and t not in NOT_COMPARED:
            out[t] = (key, info)
    return out


def _fill(oa, slug):
    """One row for ``slug`` in every table that has a column for an app."""
    filled = set()
    for t, (key, info) in _tables(oa).items():
        vals = [slug if r[1] == key else 7 if "INT" in r[2] or "REAL" in r[2]
                else "{}" if "json" in r[1] or r[1] in ("scope", "ceiling")
                else "x" for r in info]
        try:
            _sql(oa, f"INSERT OR IGNORE INTO {t} VALUES ({','.join('?' * len(vals))})", *vals)
        except Exception:  # noqa: BLE001 — a CHECK this filler cannot meet
            continue
        filled.add(t)
    # The ones this change deletes from must all be covered.
    assert {"app_automations", "app_automation_versions", "app_runs", "app_releases",
            "app_store_installs", "app_store_forks", "app_installs", "app_action_log",
            "app_action_scopes", "connection_sharing", "connection_runtime",
            "connection_grants", "org_app_permissions", "org_app_shares",
            "org_app_owners", "org_app_group_shares"} <= filled
    return filled


def _marked(oa):
    """Names whose service data is remembered as left over by a deletion."""
    return (_sql(oa, "SELECT slug FROM app_service_data WHERE registration = ''")
            if _sql(oa, "SELECT 1 FROM sqlite_master WHERE name = 'app_service_data'") else [])


def _has_run(oa, monkeypatch, tmp_path):
    """The app's own install wrote its unit file, as every install does."""
    from neo.domain import app_service
    units = tmp_path / "units"
    units.mkdir()
    monkeypatch.setattr(app_service, "UNIT_DIR", units)
    unit = units / oa.service_unit_name(SLUG)
    unit.write_text("x")
    later = oa.record_stamp(SLUG)[1] + 60
    os.utime(unit, (later, later))


def _held(oa, slug):
    return {(t, *map(str, row)) for t, (key, _) in _tables(oa).items()
            for row in _sql(oa, f"SELECT * FROM {t} WHERE {key} = ?", slug)}


@pytest.fixture()
def app(oa, monkeypatch, tmp_path):
    """The app of these tests, with rows everywhere and files on disk."""
    from neo.domain import app_service
    monkeypatch.setattr(app_service, "STATE_ROOT", tmp_path / "state")  # read at import
    _fill(oa, SLUG)
    # A real permission: an edit drops approvals the record does not ask for.
    _sql(oa, "UPDATE org_app_permissions SET permission = 'files'")
    monkeypatch.setitem(SPEC, "permissions", ["files"])
    _sql(oa, "UPDATE org_apps SET spec_json ="
             " json_set(spec_json, '$.permissions', json('[\"files\"]'))")
    files = list(_files(oa))
    state = app_service.state_dir(SLUG)
    state.mkdir(parents=True)
    (state / "data.db").write_text("the service's data")
    files.append(state / "data.db")
    before = _held(oa, SLUG)
    assert len(before) >= 16

    def check():
        lost = before - _held(oa, SLUG)
        assert not lost, lost
        assert all(p.exists() for p in files)
    return check


def test_saving_it_again_keeps_everything(oa, app):
    for i in range(3):
        oa.add_app({**SPEC, "display_name": f"Acme {i}"}, created_by=OLD)
        app()


def test_editing_it_keeps_everything(oa, app):
    oa.update_app(SLUG, {"display_name": "Acme Two", "note": "n"}, actor=OLD)
    app()


def test_archive_restore_and_saving_while_archived_keep_everything(oa, app):
    oa.set_archived(SLUG, True, actor=OLD)
    app()
    oa.add_app(dict(SPEC), created_by=OLD)
    app()
    oa.set_archived(SLUG, False, actor=OLD)
    app()


def test_another_person_cannot_register_a_taken_name(oa, app):
    for archived in (False, True):
        oa.set_archived(SLUG, archived, actor=OLD)
        with pytest.raises(ValueError, match="belongs to"):
            oa.add_app(dict(SPEC), created_by=NEW)
        app()


def test_a_new_owner_keeps_everything(oa, app, monkeypatch, tmp_path):
    """There is no function that hands an app over; it is done in the record."""
    from neo.domain import app_leftovers
    _sql(oa, "UPDATE org_apps SET owner_email = ? WHERE slug = ?", NEW, SLUG)
    app()
    oa.add_app({**SPEC, "display_name": "Finley's"}, created_by=NEW)
    oa.update_app(SLUG, {"note": "mine now"}, actor=NEW)
    app()
    # Its service, which runs and so has a port, may be installed again.
    _sql(oa, "UPDATE org_apps SET spec_json = json_set(spec_json, '$.port', 8790)")
    _has_run(oa, monkeypatch, tmp_path)
    app_leftovers.claim_data(SLUG)


@pytest.mark.parametrize("empty", ["", None])
def test_an_app_without_an_owner_keeps_everything(oa, app, empty):
    """_owner_of() answers None for it, exactly as for a name nobody has."""
    _sql(oa, "UPDATE org_apps SET owner_email = ?, created_by = '' WHERE slug = ?", empty, SLUG)
    assert oa._owner_of(SLUG) is None
    with pytest.raises(ValueError, match="no owner on record"):
        oa.add_app(dict(SPEC), created_by=NEW)
    app()
    oa.add_app(dict(SPEC), created_by=_super_admin(oa))
    app()


def test_co_owners_and_sharing_keep_everything(oa, app):
    oa.add_owner(SLUG, NEW, actor=OLD)
    oa.share_app(SLUG, NEW, actor=OLD)
    app()
    oa.update_app(SLUG, {"note": "by the co-owner"}, actor=NEW)
    app()
    oa.remove_owner(SLUG, NEW, actor=OLD)
    app()


def test_a_refused_delete_keeps_everything(oa, app):
    with pytest.raises(PermissionError):
        oa.remove_app(SLUG, actor=NEW)
    app()


def test_deleting_or_registering_other_names_keeps_everything(oa, app):
    for other in (SLUG + "_2", "acme", "acmexportal"):
        oa.add_app({**SPEC, "slug": other}, created_by=OLD)
        app()
        assert oa.remove_app(other, actor=OLD)
        app()


def test_purge_refuses_while_the_record_exists(oa, app):
    from neo.domain import app_leftovers
    for archived in (True, False):
        oa.set_archived(SLUG, archived, actor=OLD)
        conn = oa._conn()
        try:
            assert app_leftovers.purge(conn, SLUG) is False
            conn.commit()
        finally:
            conn.close()
        app()


def _meanwhile(oa, monkeypatch, do):
    """Run ``do`` once inside the next add_app: after it looked who owns the
    name, before it writes."""
    real, done = oa.private_network_change_blockers, []

    def hook(*a, **k):
        if not done:
            done.append(1)
            do()
        return real(*a, **k)
    monkeypatch.setattr(oa, "private_network_change_blockers", hook)
    return done


def test_the_same_name_registered_twice_at_once(oa, monkeypatch):
    """The second request looked while the name was free, and arrives after
    the first one registered it and stored a script."""
    from neo.domain import app_automations as store

    def do():
        oa.add_app({**SPEC, "slug": "twice"}, created_by=OLD)
        store.set_automation("twice", SCRIPT, actor=OLD, kind="python")
    done = _meanwhile(oa, monkeypatch, do)
    oa.add_app({**SPEC, "slug": "twice"}, created_by=OLD)
    assert done and store.get_automation("twice")


def test_nobody_can_take_the_name_between_the_check_and_the_record(oa, monkeypatch):
    """Another process that writes at that point has to wait."""
    from neo.domain import app_leftovers
    real, said = app_leftovers.purge, []

    def purge(conn, slug):
        cleared = real(conn, slug)
        other = sqlite3.connect(oa._db_path(), timeout=0)
        try:
            other.execute("INSERT INTO org_apps (slug, spec_json) VALUES (?, '{}')", (slug,))
        except sqlite3.OperationalError as e:
            said.append(str(e))
        finally:
            other.close()
        return cleared
    monkeypatch.setattr(app_leftovers, "purge", purge)
    looked = oa._record_for_update

    def look(conn, slug, **k):
        assert conn.in_transaction, "looked without the write lock"
        return looked(conn, slug, **k)
    monkeypatch.setattr(oa, "_record_for_update", look)
    for spec in ({**SPEC, "slug": "locked"}, dict(SPEC)):
        oa.add_app(spec, created_by=OLD)
    assert said == ["database is locked"] * 2


def test_an_app_that_could_not_be_stopped_is_not_remembered_as_deleted(
        oa, app, monkeypatch, tmp_path):
    """Else a later owner could not install the service over its own data."""
    from neo.domain import app_leftovers, app_service

    def refuse(slug, *a):
        assert not _marked(oa), "remembered as deleted before it was stopped"
        raise app_service.ServiceStillRunning("still up")
    monkeypatch.setattr(app_service, "take_down", refuse)
    _has_run(oa, monkeypatch, tmp_path)
    _sql(oa, "UPDATE org_apps SET spec_json = json_set(spec_json, '$.port', 18500)")
    record = _sql(oa, "SELECT * FROM org_apps")
    with pytest.raises(app_service.ServiceStillRunning):
        oa.remove_app(SLUG, actor=OLD)
    app()
    assert not _marked(oa) and _sql(oa, "SELECT * FROM org_apps") == record
    oa.add_app(dict(SPEC), created_by=OLD)      # and it can still be saved
    app()
    assert oa.service_port(SLUG) == 18500
    _sql(oa, "UPDATE org_apps SET owner_email = ? WHERE slug = ?", NEW, SLUG)
    app_leftovers.claim_data(SLUG)


# --- together with the rules for service apps ---


SERVICE = {"slug": "acme_svc", "display_name": "Acme Svc", "kind": "service",
           "identity_mode": "org", "start_command": "node x.js"}


def test_a_service_app_without_an_owner_keeps_its_port_and_kind(oa):
    """Without the port its service is lost track of, and another app gets it."""
    oa.add_app(dict(SERVICE), created_by=OLD)
    port = oa.assign_service_port("acme_svc")
    _sql(oa, "UPDATE org_apps SET owner_email = '', created_by = '' WHERE slug = 'acme_svc'")
    oa.add_app({**SERVICE, "display_name": "Again"}, created_by=_super_admin(oa))
    assert oa.service_port("acme_svc") == port
    with pytest.raises(ValueError, match="kind can't change"):
        oa.add_app({**SPEC, "slug": "acme_svc"}, created_by=ADMIN)
    assert oa.service_port("acme_svc") == port


def test_a_port_given_meanwhile_is_kept(oa, monkeypatch):
    def do():
        oa.add_app(dict(SERVICE), created_by=OLD)
        oa.assign_service_port("acme_svc")
    done = _meanwhile(oa, monkeypatch, do)
    oa.add_app({**SERVICE, "display_name": "Second"}, created_by=OLD)
    assert done and oa.service_port("acme_svc")


def test_a_name_someone_else_took_meanwhile_is_theirs(oa, monkeypatch):
    from neo.domain import app_automations as store

    def do():
        oa.add_app({**SPEC, "slug": "twice", "display_name": "First"}, created_by=OLD)
        store.set_automation("twice", SCRIPT, actor=OLD, kind="python")
    done = _meanwhile(oa, monkeypatch, do)
    with pytest.raises(ValueError, match="belongs to"):
        oa.add_app({**SPEC, "slug": "twice", "display_name": "Second"}, created_by=NEW)
    assert done and store.get_automation("twice")
    assert oa.get_spec("twice")["display_name"] == "First"


# --- apps that Neo ships ---


def test_a_seeded_app_keeps_everything_when_it_is_refreshed(oa):
    from neo.domain import app_seed
    slug = next(iter(app_seed.seeds()))
    _fill(oa, slug)                     # stored before the record exists
    before = _held(oa, slug)
    assert app_seed.ensure(slug)[slug] == "created"
    assert before <= _held(oa, slug)
    assert app_seed.ensure(slug)[slug] == "unchanged"
    # An older release's record: this start-up brings it up to date.
    _sql(oa, "UPDATE org_apps SET spec_json = json_set(spec_json, '$.note', 'old')"
             " WHERE slug = ?", slug)
    app_seed._set_marker(slug, app_seed._sha(oa.get_spec(slug)))
    assert app_seed.ensure(slug)[slug] == "updated"
    assert before <= _held(oa, slug)


def test_a_built_in_connection_keeps_everything(oa):
    from neo.core.integrations_registry import REGISTRY
    from neo.domain import app_leftovers
    slugs = [i.slug for i in REGISTRY]
    assert slugs and all(app_leftovers.is_shipped(s) for s in slugs)
    slug = next(s for s in slugs if oa.get_spec(s) is None)
    _fill(oa, slug)
    before = _held(oa, slug)
    assert not oa.remove_app(slug)
    # remove_app has always cleared the sharing rows (org_app_*) of any name.
    assert {r for r in before if not r[0].startswith("org_app_")} <= _held(oa, slug)


def test_when_the_shipped_list_cannot_be_read_nothing_is_cleared(oa, monkeypatch):
    from neo.domain import app_leftovers, app_seed
    store = _stray(oa, "unsure")

    def broken():
        raise OSError("unreadable")
    monkeypatch.setattr(app_seed, "seeds", broken)
    assert app_leftovers.is_shipped("unsure")
    # Whose key files the name could reach is not known either: no registration.
    with pytest.raises(OSError):
        oa.add_app({**SPEC, "slug": "unsure"}, created_by=NEW)
    assert oa.get_spec("unsure") is None
    assert store.get_automation("unsure")


# --- install and start-up ---


def test_start_up_deletes_nothing(oa, app):
    """Leftovers of long-deleted apps included: only a registration of that
    very name clears them. A new process imports the web app and seeds."""
    store = _stray(oa, "long_gone")
    _fill(oa, "long_gone")
    gone = _held(oa, "long_gone")
    code = ("import neo.web.app, neo.web.automations, neo.domain.app_service\n"
            "from neo.domain import app_seed, org_apps\n"
            "from neo.core.storage import Store\n"
            "Store(org_apps._db_path()); app_seed.ensure_once()\n"
            "org_apps.list_specs()\n"
            "assert app_seed._ensured\n")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=240,
                       cwd=pathlib.Path(__file__).resolve().parents[3])
    assert r.returncode == 0, r.stderr[-2000:]
    app()
    assert gone <= _held(oa, "long_gone") and store.get_automation("long_gone")
