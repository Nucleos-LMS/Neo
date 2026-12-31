"""Pausing a connection, or no longer sharing it, takes the key from the service
apps that run on it. Only systemd is pretended."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from neo.web.tests.test_app_service_delete import (  # noqa: F401  (fixtures)
    APP, CRED, NEW, OLD, SLUG, SPEC, _installed, oa, svc, sysd)

REPO = Path(__file__).resolve().parents[3]
RESTART = f"--no-block try-restart {APP}"


@pytest.fixture()
def keys(oa, svc, sysd, monkeypatch, tmp_path):  # noqa: F811
    from neo.domain import app_cred_unit, app_service_keys as mod
    monkeypatch.setattr(mod, "svc", svc)
    monkeypatch.setattr(mod, "org_apps", oa)
    monkeypatch.setattr(mod, "RUN", tmp_path / "run")
    monkeypatch.setattr(mod, "WAIT_S", 0.0)
    (tmp_path / "run").mkdir()
    _installed(oa, svc, sysd, CRED)
    key = tmp_path / "creds" / f"{SLUG}_token.json"
    key.write_text("{}")
    mod.may = str(key)          # what the choke point answers; a test changes it

    def grant(person, app, **k):
        if isinstance(mod.may, Exception):
            raise mod.may
        return SimpleNamespace(available=bool(mod.may), token_path=mod.may and Path(mod.may),
                               deny_reason=None)

    from neo.core import connections
    monkeypatch.setattr(connections, "credentials_for", grant)
    named = mod.publish(SLUG, str(key))
    (sysd.dir / CRED).write_text(app_cred_unit.copy_unit_text(APP, named, (1, 1)))
    (sysd.dir / APP).write_text(f"[Service]\n{app_cred_unit.load_line(APP)}\n")
    sysd.calls.clear()
    yield mod
    del mod.may


@pytest.fixture()
def conn(tmp_path, monkeypatch):
    """The connection the key belongs to, with its switch file."""
    from neo.core import integrations_registry as reg
    creds = tmp_path / "creds"
    flag = creds / f"{SLUG}_enabled.flag"
    flag.write_text("")
    monkeypatch.setattr(reg, "_user_flag_path", lambda i, u: flag)
    monkeypatch.setattr(reg, "_user_token_path", lambda i, u: creds / f"{i.slug}_token.json")
    monkeypatch.setattr(reg, "_write_flag", lambda i, u: flag.write_text(""))
    return SimpleNamespace(slug=SLUG, multi_account=False, kind="api_key", flag=flag,
                           display_name="Acme", reg=reg, registration=None)


def _has_key(keys):
    return os.path.exists(keys.link_path(SLUG))


# --- pausing ---


def test_the_unit_names_a_link_that_leads_to_the_key(keys, tmp_path):
    assert os.readlink(keys.link_path(SLUG)) == str(tmp_path / "creds" / f"{SLUG}_token.json")
    assert keys.folder().stat().st_mode & 0o777 == 0o700


def test_pausing_takes_the_key_from_a_running_app(keys, conn, sysd):
    assert conn.reg.pause(conn) == {"still_running": []}
    assert RESTART in sysd.calls and not os.path.lexists(keys.link_path(SLUG))
    assert sysd.cleaned == []


def test_pausing_clears_the_copy_of_a_stopped_app(keys, conn, sysd):
    sysd.units[APP]["ActiveState"] = "inactive"
    assert conn.reg.pause(conn) == {"still_running": []}
    assert sysd.cleaned == [CRED] and not _has_key(keys)


def test_switching_on_gives_the_key_back(keys, conn, sysd):
    conn.reg.pause(conn)
    sysd.calls.clear()
    conn.reg.enable(conn)
    assert _has_key(keys) and sysd.calls == []


def test_a_restart_that_failed_is_told_and_tried_again(keys, conn, sysd):
    sysd.sudo = False
    out = conn.reg.pause(conn)
    assert out == {"still_running": [SLUG]} and conn.reg.still_running_note(out)
    assert not _has_key(keys)                   # it cannot start with it again
    keys.heal(SLUG)
    sysd.sudo = True
    sysd.calls.clear()
    keys.heal(SLUG)
    assert RESTART in sysd.calls
    sysd.calls.clear()
    keys.heal(SLUG)
    assert sysd.calls == []


def test_the_pause_page_says_an_app_may_still_have_it(keys, conn, sysd, monkeypatch):
    from neo.web.routes import api
    monkeypatch.setattr(conn.reg, "get_integration", lambda *a, **k: conn)
    monkeypatch.setattr(api, "_integrations_canon", lambda r: OLD)
    r = SimpleNamespace(session={"user": {"email": OLD}})
    sysd.sudo = False
    said = json.loads(api.api_integration_pause(SLUG, r).body)
    assert said["ok"] and "ask an admin" in said["message"] and SLUG not in said["message"]
    sysd.sudo = True
    assert "ask an admin" not in json.loads(api.api_integration_pause(SLUG, r).body)["message"]


def test_another_connection_paused_restarts_nothing(keys, conn, sysd, tmp_path):
    (tmp_path / "creds" / "zed_token.json").write_text("{}")
    conn.slug = "zed"
    assert conn.reg.pause(conn) == {"still_running": []}
    assert sysd.calls == [] and _has_key(keys)


def test_an_app_on_a_borrowed_key_loses_it_too(keys, conn, sysd, tmp_path):
    zed = tmp_path / "creds" / "zed_token.json"
    zed.write_text("{}")
    keys.may = str(zed)
    keys.publish(SLUG, str(zed))
    conn.slug = "zed"
    conn.reg.pause(conn)
    assert RESTART in sysd.calls and not _has_key(keys)


@pytest.mark.parametrize("when", ["at once", "read before the pause"])
def test_an_install_or_restart_does_not_bring_a_paused_key_back(keys, conn, when):
    before = keys.may
    conn.reg.pause(conn)
    assert keys.publish(SLUG, before if when != "at once" else keys.granted(SLUG)) is None
    assert not _has_key(keys)


def test_a_connection_made_anew_after_a_pause_works_again(keys, conn):
    conn.reg.pause(conn)
    conn.flag.write_text("")                    # connecting writes the switch file
    keys.heal(SLUG)
    assert _has_key(keys)


def test_a_pause_that_could_not_be_noted_is_told(keys, conn, monkeypatch):
    def full(*a):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(keys, "mark_paused", full)
    assert conn.reg.pause(conn)["still_running"] == ["?"] and not conn.flag.exists()


# --- sharing ---


def test_no_longer_shared_takes_it_and_shared_again_gives_it_back(keys, sysd):
    was, keys.may = keys.may, None
    assert keys.changed(SLUG, []) == []
    assert RESTART in sysd.calls and not _has_key(keys)
    sysd.calls.clear()
    keys.may = was
    assert keys.changed(SLUG, []) == [] and _has_key(keys) and sysd.calls == []


def test_a_real_sharing_change_is_what_the_app_is_asked_about(oa, svc, sysd, tmp_path, monkeypatch):  # noqa: F811
    """Through the real choke point: the owner is a member, not the primary user."""
    from neo.core import connections
    from neo.core.storage import Store
    from neo.domain import app_service_keys as mod
    monkeypatch.setattr(mod, "svc", svc)
    monkeypatch.setattr(mod, "org_apps", oa)
    monkeypatch.setattr(connections, "_known_principal", lambda c: True)
    monkeypatch.setattr(connections, "_user_role", lambda e: "member")
    monkeypatch.setattr(connections, "_primary", lambda: "primary@example.com")
    monkeypatch.setattr(connections, "_borrow_refusal", lambda a: None)
    _installed(oa, svc, sysd, CRED)
    (tmp_path / "creds" / (connections._legacy_filename(SLUG) or f"{SLUG}.json")).write_text("{}")
    store = Store(tmp_path / "state.db")
    def after_each():
        got = {}
        for policy in ("org", "approve", "org", "personal"):
            store.set_connection_sharing(SLUG, policy, set_by=OLD)
            assert mod.changed(SLUG, []) == []
            got[policy] = os.path.exists(mod.link_path(SLUG))
        return got
    # "Ask me first" is about other people: the app of somebody who decides about
    # the sign-in keeps it, anybody else's app loses it.
    assert after_each() == {"org": True, "approve": True, "personal": False}
    monkeypatch.setattr(connections, "connection_approvers", lambda app: ["boss@example.com"])
    assert after_each() == {"org": True, "approve": False, "personal": False}


@pytest.mark.parametrize("sudo", [True, False])
def test_the_sharing_page_warns_when_an_app_may_still_have_it(keys, sysd, tmp_path, monkeypatch, sudo):
    from neo.core.storage import Store
    from neo.web.routes import api
    monkeypatch.setattr(api, "_is_primary_scope", lambda s: True)
    keys.may, sysd.sudo = None, sudo
    store = Store(tmp_path / "state.db")

    async def body():
        return {"policy": "personal"}
    r = SimpleNamespace(session={"user": {"email": OLD}}, json=body, headers={}, cookies={},
                        state=SimpleNamespace(), app=SimpleNamespace(state=SimpleNamespace(store=store)))
    for name in ("_viewer_scope", "_scope", "_caller_scope"):
        if hasattr(api, name):
            monkeypatch.setattr(api, name, lambda *a, **k: None)
    said = json.loads(asyncio.run(api.api_connection_sharing(SLUG, r)).body)
    assert said["ok"] and said["policy"] == "personal"
    assert ("warning" in said) is (not sudo)
    if not sudo:
        assert said["warning"].startswith("An app that uses it") and SLUG not in said["warning"]


def test_what_could_not_be_found_out_is_told_and_changes_nothing(keys, sysd):
    keys.may = RuntimeError("the database is locked")
    assert keys.changed(SLUG, []) == [SLUG] and _has_key(keys)
    keys.heal(SLUG)
    assert _has_key(keys) and RESTART not in sysd.calls


def test_the_regular_check_never_takes_a_key_by_itself(keys, sysd):
    keys.may = None
    keys.heal(SLUG)
    assert _has_key(keys) and sysd.calls == []


# --- apps installed before there was a link ---


def _old_style(keys, sysd):
    from neo.domain import app_cred_unit
    (sysd.dir / CRED).write_text(app_cred_unit.copy_unit_text(APP, keys.may, (1, 1)))
    keys.forget(SLUG)


def test_an_older_unit_is_rewritten_so_it_cannot_read_the_key_again(keys, conn, sysd):
    _old_style(keys, sysd)
    key = keys.may
    assert conn.reg.pause(conn) == {"still_running": []}
    unit = (sysd.dir / CRED).read_text()
    assert key not in unit and str(keys.link_path(SLUG)) in unit
    assert RESTART in sysd.calls and not _has_key(keys)


def test_an_older_unit_that_cannot_be_rewritten_is_told(keys, conn, sysd):
    _old_style(keys, sysd)
    sysd.sudo = False
    assert conn.reg.pause(conn) == {"still_running": [SLUG]}


def test_a_deleted_apps_link_does_not_go_to_the_next_of_its_name(keys, oa, sysd):  # noqa: F811
    keys._taken(SLUG).touch()
    assert oa.remove_app(SLUG, actor=OLD)
    assert not os.path.lexists(keys.link_path(SLUG)) and not keys._taken(SLUG).exists()


# --- asking root ---


@pytest.fixture()
def by_root(keys, sysd, tmp_path, monkeypatch):
    """An install without any sudo right, with neo-app-keys.path on."""
    monkeypatch.setenv("NEO_DATA", str(tmp_path / "data"))
    (tmp_path / "data").mkdir()
    (sysd.dir / "neo-app-keys.path").write_text("[Path]\n")
    monkeypatch.setattr(keys.os, "geteuid", lambda: 1000)
    sysd.sudo = False
    sysd.units[APP]["InvocationID"] = "a" * 32
    monkeypatch.setattr(keys, "WAIT_S", 5.0)
    seen = SimpleNamespace(answer=lambda: None, asked=[])

    def sleep(_):
        d = tmp_path / "data" / keys.REQUESTS
        seen.asked += [p.name for p in d.iterdir()]
        seen.answer()
    monkeypatch.setattr(keys, "time", SimpleNamespace(
        sleep=sleep, monotonic=iter(range(0, 1000, 1)).__next__))
    return seen


def test_root_is_asked_without_any_sudo(keys, conn, sysd, by_root):
    by_root.answer = lambda: sysd.units[APP].update(InvocationID="b" * 32)
    assert conn.reg.pause(conn) == {"still_running": []}
    assert set(by_root.asked) == {SLUG} and sysd.calls == []


def test_a_copy_that_is_gone_counts_for_a_stopped_app(keys, conn, sysd, by_root, tmp_path):
    sysd.units[APP]["ActiveState"] = "inactive"
    copy = tmp_path / "run" / CRED[: -len(".service")]
    copy.mkdir()
    by_root.answer = lambda: copy.exists() and copy.rmdir()
    assert conn.reg.pause(conn) == {"still_running": []}


@pytest.mark.parametrize("state", ["active", "inactive"])
def test_no_answer_from_root_is_told(keys, conn, sysd, by_root, tmp_path, state):
    sysd.units[APP]["ActiveState"] = state
    (tmp_path / "run" / CRED[: -len(".service")]).mkdir()
    assert conn.reg.pause(conn) == {"still_running": [SLUG]}
    assert keys._taken(SLUG).exists()


# --- root's half ---


def _root():
    spec = importlib.util.spec_from_file_location(
        "app_key_changes", REPO / "neo/install/app_key_changes.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_only_names_of_apps_are_taken_and_every_file_goes(tmp_path):
    root, d = _root(), tmp_path / "asked"
    d.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("x")
    for n in ("acme_svc", "neo-web", "Acme", "a", "x" * 42, "acme.service", "-rf", ".hidden"):
        (d / n).write_text("anything")
    (d / "linked_app").symlink_to(outside)
    (d / "folder_app").mkdir()
    assert root.requested(str(d), os.getuid()) == ["acme_svc", "folder_app", "linked_app"]
    assert list(d.iterdir()) == [] and outside.read_text() == "x"
    assert root.requested(str(tmp_path / "none"), os.getuid()) == []


def test_a_folder_that_is_a_link_or_not_neos_is_refused(tmp_path):
    root, d = _root(), tmp_path / "asked"
    d.mkdir()
    (d / "acme_svc").touch()
    with pytest.raises(SystemExit, match="does not belong"):
        root.requested(str(d), os.getuid() + 1)
    (tmp_path / "link").symlink_to(d)
    with pytest.raises(OSError):
        root.requested(str(tmp_path / "link"), os.getuid())
    assert (d / "acme_svc").exists()


def _act(root, state, monkeypatch, units="yes"):
    monkeypatch.setattr(root, "_root_owned_file", lambda p: units == "yes")
    calls = []

    def run(argv, **k):
        calls.append(argv[1:])
        return subprocess.CompletedProcess(argv, 0, state + "\n" if argv[1] == "show" else "", "")
    return root.act(SLUG, run=run), calls


def test_root_restarts_a_running_app_and_clears_the_copy_of_a_stopped_one(monkeypatch):
    said, calls = _act(_root(), "active", monkeypatch)
    assert calls[1:] == [["--no-block", "try-restart", APP]] and "restarted" in said
    said, calls = _act(_root(), "failed", monkeypatch)
    assert calls[1:] == [["reset-failed", CRED], ["clean", "--what=runtime", CRED]]


def test_root_touches_no_unit_that_is_not_its_own_file(tmp_path, monkeypatch):
    said, calls = _act(_root(), "active", monkeypatch, units="no")
    assert calls == [] and "not an installed app" in said
    (tmp_path / APP).write_text("")             # not root's
    (tmp_path / CRED).symlink_to("/etc/hostname")
    fresh = _root()
    assert not fresh._root_owned_file(str(tmp_path / CRED))
    if os.getuid():
        assert not fresh._root_owned_file(str(tmp_path / APP))


def test_units_wrapper_and_installer_are_wired():
    inst = REPO / "neo" / "install"
    assert "PathExistsGlob=@NEO_DATA@/app-key-changes/*" in (inst / "units/neo-app-keys.path").read_text()
    assert "ExecStart=/usr/local/bin/neo-setup app-keys" in (inst / "units/neo-app-keys.service").read_text()
    assert 'app_key_changes.py" "${NEO_DATA:?}/app-key-changes" "@NEO_USER@"' in (inst / "neo-setup").read_text()
    sh = (inst / "install.sh").read_text()
    assert '"$NEO_DATA/app-key-changes"' in sh and "enable --now neo-app-keys.path" in sh
    from neo.domain import app_service_keys as mod
    assert mod.REQUESTS == "app-key-changes" and mod.PATH_UNIT == "neo-app-keys.path"


# --- an older unit, when root does it ---


def _direct(keys, sysd):
    """As before there was a copy unit: root itself read the key file."""
    (sysd.dir / CRED).unlink()
    (sysd.dir / APP).write_text(f"[Unit]\n[Service]\nLoadCredential=app:{keys.may}\n")
    keys.forget(SLUG)


@pytest.mark.parametrize("old", [_old_style, _direct])
def test_root_has_an_older_unit_read_the_link_first(keys, conn, sysd, by_root, monkeypatch, old):
    old(keys, sysd)
    root = _root()
    ran = []

    def answer():
        root.read_the_link(SLUG, "", units=str(sysd.dir), run=lambda a, **k: ran.append(a) or
                           subprocess.CompletedProcess(a, 0, "", ""))
        sysd.units[APP].update(InvocationID="b" * 32)
    by_root.answer = answer
    assert conn.reg.pause(conn) == {"still_running": []}
    assert keys.svc._credential_source(SLUG) == str(keys.link_path(SLUG)) and not _has_key(keys)
    # Each run has systemd read again: an earlier one may have stopped before that.
    assert ran and all(a == ["systemctl", "daemon-reload"] for a in ran) and sysd.calls == []


def test_a_restart_that_read_the_key_again_does_not_count(keys, conn, sysd, by_root):
    _old_style(keys, sysd)
    by_root.answer = lambda: sysd.units[APP].update(InvocationID="b" * 32)
    assert conn.reg.pause(conn) == {"still_running": [SLUG]}


def test_the_regular_check_gives_an_older_app_its_link(keys, sysd):
    _old_style(keys, sysd)
    keys.heal(SLUG)
    assert os.readlink(keys.link_path(SLUG)) == keys.may and sysd.calls == []


@pytest.mark.skipif(not os.getuid(), reason="root removes anything")
def test_a_name_that_cannot_be_removed_holds_up_nobody(tmp_path, capsys):
    root, d, stuck = _root(), tmp_path / "asked", []
    (d / "full_app/inside").mkdir(parents=True)
    (d / "acme_svc").touch()
    assert root.requested(str(d), os.getuid(), stuck) == ["acme_svc"]
    assert stuck == ["full_app"] and "NOT taken" in capsys.readouterr().err
