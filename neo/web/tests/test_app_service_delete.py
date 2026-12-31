"""Deleting a service app never leaves its service running.

On a normal install Neo has no right to control systemd units: ``stop`` and
``disable`` fail. The app was deleted all the same, its service went on
answering with the deleted app's data, and the next app was given its port and
called healthy because the old service answered there."""
from __future__ import annotations

import http.server
import importlib
import json
import os
import subprocess
import sys
import threading
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

OLD, NEW = "blair@example.com", "finley@example.com"
SLUG = "acme_svc"
APP, EGRESS, RELAY = (f"neo-app-{SLUG}{x}.service" for x in ("", "-egress", "-netrelay"))
SPEC = {"slug": SLUG, "display_name": "Acme Svc", "kind": "service",
        "identity_mode": "org", "start_command": "node x.js"}


class Systemd:
    """systemd as Neo sees it: ``show`` always answers, the rest needs sudo."""

    def __init__(self, unit_dir):
        self.dir, self.units, self.calls = unit_dir, {}, []
        self.sudo, self.reachable, self.missing = True, True, False
        self.refuses: set[tuple[str, str]] = set()      # (verb, unit) that fail
        self.hangs: set[str] = set()                    # units that ignore stop
        self.cleaned: list[str] = []

    def add(self, *units, active="active", file="enabled", uid=os.getuid()):
        for u in units:
            self.units[u] = {"ActiveState": active, "UnitFileState": file, "UID": str(uid)}
            if file:
                (self.dir / u).write_text("[Service]\n")

    def all_down(self):
        return all(u["ActiveState"] in ("inactive", "failed")
                   and u["UnitFileState"] != "enabled" for u in self.units.values())

    def snapshot(self):
        return json.loads(json.dumps(self.units))

    def _sudo(self, argv, *, stdin=None):
        self.calls.append(" ".join(argv[1:]))
        done = lambda rc: subprocess.CompletedProcess(argv, rc, "", "no" if rc else "")
        if not self.sudo:
            return done(1)
        if argv[0].endswith("tee"):
            (self.dir / Path(argv[1]).name).write_text(stdin)
            return done(0)
        if argv[1] == "daemon-reload":
            return done(0)
        verb, unit = [a for a in argv[1:] if not a.startswith("--")]
        if (verb, unit) in self.refuses:
            return done(1)
        got = self.units.setdefault(
            unit, {"ActiveState": "inactive", "UnitFileState": "", "UID": "[not set]"})
        if verb == "stop" and unit in self.hangs:
            got["ActiveState"] = "deactivating"
            raise subprocess.TimeoutExpired(argv, 60)
        if verb == "clean":
            self.cleaned.append(unit)
        elif verb in ("reset-failed", "try-restart"):
            pass
        elif verb in ("enable", "disable"):
            if not (self.dir / unit).exists():
                return done(1)
            got["UnitFileState"] = verb + "d"
        else:
            got["ActiveState"] = "inactive" if verb == "stop" else "active"
        return done(0)

    def _run(self, argv, **k):
        if self.missing:
            raise FileNotFoundError(argv[0])
        if argv[:2] != ["systemctl", "show"]:
            return subprocess.CompletedProcess(argv, 0, "", "")
        if not self.reachable:
            return subprocess.CompletedProcess(argv, 1, "", "Failed to connect to bus")
        got = self.units.get(argv[-1], {"ActiveState": "inactive", "UnitFileState": "",
                                        "UID": "[not set]"})
        return subprocess.CompletedProcess(
            argv, 0, "".join(f"{k}={v}\n" for k, v in got.items()), "")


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
    return mod


@pytest.fixture()
def svc(oa):
    from neo.domain import app_service
    importlib.reload(app_service)
    return app_service


@pytest.fixture()
def sysd(oa, svc, monkeypatch, tmp_path):
    (tmp_path / "units").mkdir()
    s = Systemd(tmp_path / "units")
    monkeypatch.setattr(svc, "UNIT_DIR", s.dir)
    monkeypatch.setattr(svc, "_sudo", s._sudo)
    monkeypatch.setattr(svc, "subprocess", types.SimpleNamespace(
        **{**vars(subprocess), "run": s._run}))
    return s


def _installed(oa, svc, sysd, *extra, **spec):
    """An app whose service is installed and running."""
    oa.add_app({**SPEC, **spec}, created_by=OLD)
    port = oa.assign_service_port(SLUG)
    svc.releases_root(SLUG).mkdir(parents=True)
    svc.state_dir(SLUG).mkdir(parents=True)
    sysd.add(APP, EGRESS, *extra)
    return port


def _everything(oa, svc):
    """Every row and file Neo holds, to show that a refusal changed nothing."""
    conn = oa._conn()
    try:
        dump = list(conn.iterdump())
    finally:
        conn.close()
    files = sorted(str(p) for p in Path(svc.SERVICE_ROOT).rglob("*"))
    return dump, files


def _refused(oa, svc, sysd, match):
    """The delete is refused and rows, files and units are as they were."""
    rows, units = _everything(oa, svc), sysd.snapshot()
    with pytest.raises(Exception, match=match) as e:
        oa.remove_app(SLUG, actor=OLD)
    assert _everything(oa, svc) == rows
    assert sysd.snapshot() == units
    return str(e.value)


# --- a delete that must be refused ---


def test_without_the_right_to_stop_it_nothing_is_deleted_and_the_command_is_named(
        oa, svc, sysd):
    port = _installed(oa, svc, sysd)
    sysd.sudo = False
    said = _refused(oa, svc, sysd, "could not stop the service")
    assert said.endswith(f"sudo systemctl disable --now {APP} {EGRESS}")
    assert oa.service_port(SLUG) == port
    # The administrator runs it, and the delete goes through.
    sysd.add(APP, EGRESS, active="inactive", file="disabled")
    assert oa.remove_app(SLUG, actor=OLD)
    assert oa.get_spec(SLUG) is None and not svc.releases_root(SLUG).exists()


def test_a_stopped_service_that_would_be_back_after_a_reboot_counts(oa, svc, sysd):
    _installed(oa, svc, sysd)
    sysd.add(APP, active="failed")
    sysd.add(EGRESS, active="inactive", file="disabled")
    sysd.sudo = False
    assert _refused(oa, svc, sysd, "could not").endswith(f"disable --now {APP}")


def test_running_with_its_unit_file_gone_names_a_command_that_works(oa, svc, sysd):
    """``disable --now`` stops nothing at all when one unit file is missing."""
    _installed(oa, svc, sysd)
    sysd.add(APP, file="")
    sysd.sudo = False
    assert _refused(oa, svc, sysd, "could not").endswith(
        f"sudo systemctl stop {APP} {EGRESS} && sudo systemctl disable {EGRESS}")


def test_what_did_stop_is_started_again_when_the_rest_will_not(oa, svc, sysd):
    _installed(oa, svc, sysd)
    sysd.refuses = {("stop", EGRESS)}
    _refused(oa, svc, sysd, "could not stop")
    sysd.refuses = {("disable", APP)}
    _refused(oa, svc, sysd, "could not stop")


def test_a_private_network_app_that_did_stop_is_not_started_again(oa, svc, sysd):
    """Off in this version: root would start files that Neo's own account can change."""
    from neo.domain import app_private_net as pnet
    _installed(oa, svc, sysd)
    (sysd.dir / APP).write_text(f"[Service]\nExecStart=/usr/bin/python3 -I {pnet.IN_LAUNCHER}\n")
    sysd.refuses = {("disable", EGRESS)}
    with pytest.raises(Exception, match="could not stop"):
        oa.remove_app(SLUG, actor=OLD)
    assert oa.get_spec(SLUG) and sysd.units[APP]["ActiveState"] == "inactive"
    assert not [c for c in sysd.calls if c.startswith(("start", "enable"))]


def test_a_stop_that_times_out_is_refused_and_can_be_tried_again(oa, svc, sysd):
    _installed(oa, svc, sysd)
    sysd.hangs = {APP}
    rows = _everything(oa, svc)
    with pytest.raises(Exception, match="still shutting down"):
        oa.remove_app(SLUG, actor=OLD)
    assert _everything(oa, svc) == rows
    assert sysd.units[APP]["UnitFileState"] == "enabled"
    assert sysd.units[EGRESS]["ActiveState"] == "active"
    sysd.hangs = set()
    sysd.units[APP]["ActiveState"] = "inactive"
    assert oa.remove_app(SLUG, actor=OLD)


def test_systemd_not_answering_is_not_taken_for_stopped(oa, svc, sysd):
    _installed(oa, svc, sysd)
    sysd.reachable = False
    assert APP in _refused(oa, svc, sysd, "could not check")
    assert sysd.calls == []


def test_a_relay_the_record_no_longer_names_is_stopped_too(oa, svc, sysd):
    _installed(oa, svc, sysd, RELAY)
    sysd.sudo = False
    assert RELAY in _refused(oa, svc, sysd, "could not stop")
    sysd.sudo = True
    assert oa.remove_app(SLUG, actor=OLD)
    assert sysd.all_down()


# --- the page and the command line ---


def test_the_page_shows_the_reason_in_plain_words(oa, svc, sysd, monkeypatch):
    from neo.web.routes import org
    _installed(oa, svc, sysd)
    sysd.sudo = False
    monkeypatch.setattr(org, "_signed_in", lambda r: ({"email": OLD}, None))
    r = org.org_apps_remove(SLUG, None)
    body = json.loads(r.body)
    assert r.status_code == 409 and body["code"] == "service_still_running"
    # AppOwnership.tsx shows ``error`` as it is.
    assert body["error"].startswith("The app was not deleted. Neo could not stop")
    assert body["error"].endswith(f"sudo systemctl disable --now {APP} {EGRESS}")
    sysd.sudo = True
    assert json.loads(org.org_apps_remove(SLUG, None).body) == {"ok": True, "removed": True}


def test_taking_a_service_down_by_command_keeps_its_port_when_it_fails(oa, svc, sysd):
    port = _installed(oa, svc, sysd)
    sysd.sudo = False
    with pytest.raises(Exception, match="could not stop"):
        svc.remove(SLUG)
    assert oa.service_port(SLUG) == port and svc.releases_root(SLUG).is_dir()


# --- a delete that must go through ---


def test_a_running_service_is_stopped_before_its_app_goes(oa, svc, sysd):
    _installed(oa, svc, sysd)
    assert oa.remove_app(SLUG, actor=OLD)
    assert sysd.all_down()
    assert not svc.releases_root(SLUG).exists()


@pytest.mark.parametrize("how", ["never installed", "units gone", "no systemd"])
def test_a_service_app_with_nothing_running_is_deleted(oa, svc, sysd, how):
    oa.add_app(dict(SPEC), created_by=OLD)
    sysd.sudo = False
    if how != "never installed":
        oa.assign_service_port(SLUG)
    if how == "no systemd":
        sysd.missing = True
        svc.os = types.SimpleNamespace(**{**vars(os), "path": types.SimpleNamespace(
            **{**vars(os.path), "isdir": lambda p: False})})
    try:
        assert oa.remove_app(SLUG, actor=OLD)
    finally:
        svc.os = os


def test_an_app_without_a_service_never_asks_systemd(oa, svc, sysd, monkeypatch):
    monkeypatch.setattr(svc.subprocess, "run", lambda *a, **k: pytest.fail("asked"))
    oa.add_app({"slug": "acme_page", "display_name": "Acme Page", "kind": "app",
                "identity_mode": "org"}, created_by=OLD)
    assert oa.remove_app("acme_page", actor=OLD)
    assert sysd.calls == []


# --- the port ---


def test_registering_an_app_again_keeps_the_port_its_service_runs_on(oa, svc, sysd):
    port = _installed(oa, svc, sysd)
    oa.add_app({**SPEC, "display_name": "Acme Again"}, created_by=OLD)
    assert oa.service_port(SLUG) == port
    oa.add_app({**SPEC, "slug": "other_svc"}, created_by=NEW)
    assert oa.assign_service_port("other_svc") != port


def test_an_installed_service_app_cannot_become_another_kind(oa, svc, sysd):
    port = _installed(oa, svc, sysd)
    with pytest.raises(ValueError, match="kind can't change"):
        oa.add_app({"slug": SLUG, "display_name": "x", "kind": "app",
                    "identity_mode": "org"}, created_by=OLD)
    assert oa.service_port(SLUG) == port


def test_a_record_that_lost_its_port_still_has_its_service_stopped(oa, svc, sysd):
    _installed(oa, svc, sysd)
    oa.release_service_port(SLUG)
    sysd.sudo = False
    _refused(oa, svc, sysd, "could not stop")


@pytest.mark.parametrize("offset", [0, 100])
def test_a_port_something_answers_on_is_not_given_out(oa, svc, sysd, monkeypatch, offset):
    from neo.domain import app_ports
    lo = oa.SERVICE_PORT_RANGE[0]
    monkeypatch.setattr(app_ports, "listeners",
                        lambda: [("127.89.72.68", lo + offset, 61234)])
    oa.add_app(dict(SPEC), created_by=OLD)
    assert oa.assign_service_port(SLUG) == lo + 1


def test_a_service_left_over_under_this_name_is_not_adopted(oa, svc, sysd, monkeypatch):
    """Starting a running unit does nothing, so the old app would answer."""
    sysd.add(APP, EGRESS)
    oa.add_app(dict(SPEC), created_by=NEW)
    sysd.sudo = False
    with pytest.raises(Exception, match=APP):
        svc.install(SLUG)
    assert oa.service_port(SLUG) is None


def test_deleting_twice_does_not_open_the_first_owners_data(oa, svc, sysd):
    """The new owner is refused the old data; deleting and registering the
    name once more must not turn it into theirs."""
    from neo.domain import app_leftovers
    _installed(oa, svc, sysd)
    oa.remove_app(SLUG, actor=OLD)
    for _ in range(2):
        oa.add_app(dict(SPEC), created_by=NEW)
        with pytest.raises(ValueError, match="left its data"):
            app_leftovers.claim_data(SLUG)
        assert oa.remove_app(SLUG, actor=NEW)


# --- health ---


class _Old(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", "14")
        self.end_headers()
        self.wfile.write(b"blair's secret")


@pytest.fixture()
def answering(svc):
    for port in range(23100, 23200):
        try:
            srv = http.server.HTTPServer((svc.service_addr(port), port), _Old)
            break
        except OSError:
            continue
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield port
    srv.shutdown()
    srv.server_close()


def test_another_apps_answer_is_not_this_apps_health(svc, sysd, answering):
    """Real sockets and the real kernel table; only systemd is pretended."""
    for active, uid in (("active", os.getuid() + 1), ("active", "[not set]"),
                        ("activating", "[not set]"), ("inactive", os.getuid())):
        sysd.add(APP, active=active, uid=uid)
        r = svc.probe(SLUG, SPEC, port=answering)
        assert r["ok"] is False and "another program answers" in r["error"], (active, uid)
        assert "secret" not in json.dumps(r)
    sysd.add(APP)
    assert svc.probe(SLUG, SPEC, port=answering)["ok"] is True


def test_health_is_not_claimed_when_it_cannot_be_checked(svc, sysd, answering, monkeypatch):
    from neo.domain import app_ports
    sysd.add(APP)
    sysd.reachable = False
    assert "could not ask systemd" in svc.probe(SLUG, SPEC, port=answering)["error"]
    sysd.reachable = True
    monkeypatch.setattr(app_ports, "_TABLES", ("/nonexistent",))
    assert "could not check" in svc.probe(SLUG, SPEC, port=answering)["error"]


def test_a_private_network_app_is_known_by_its_relay(svc, sysd, monkeypatch):
    from neo.domain import app_ports
    spec = {**SPEC, "private_network": {"allow": ["db.example.com"]}}
    monkeypatch.setattr(svc, "_http_get", lambda *a, **k: (200, b"ok"))
    monkeypatch.setattr(app_ports, "listeners", lambda: [("127.0.0.1", 18500, 700)])
    sysd.add(APP, uid=600)
    sysd.add(RELAY, uid=700)
    assert svc.probe(SLUG, spec, port=18500)["ok"] is True
    sysd.add(RELAY, uid=701)
    assert svc.probe(SLUG, spec, port=18500)["ok"] is False


def test_the_kernel_table_is_read_right(tmp_path, monkeypatch):
    from neo.domain import app_ports
    head = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"
    four, six = tmp_path / "tcp", tmp_path / "tcp6"
    row = "   0: {} {} {} 00000000:00000000 00:00000000 00000000 {} 0 1 1\n"
    four.write_text(head + row.format("4448597F:4844", "00000000:0000", "0A", 61234)
                    + row.format("4448597F:4844", "4448597F:9999", "01", 5)
                    + row.format("00000000:0050", "00000000:0000", "0A", 0))
    six.write_text(head + row.format("0000000000000000FFFF00000100007F:0051", "0:0", "0A", 7)
                   + row.format("00000000000000000000000000000000:0052", "0:0", "0A", 8))
    monkeypatch.setattr(app_ports, "_TABLES", (str(four), str(six)))
    assert app_ports.listeners() == [
        ("127.89.72.68", 18500, 61234), ("0.0.0.0", 80, 0), ("127.0.0.1", 81, 7), ("::", 82, 8)]
    assert app_ports.owners("127.89.72.68", 18500) == {61234}
    assert app_ports.owners("127.89.72.69", 18500) == set()
    assert app_ports.owners("127.0.0.1", 80) == {0} and app_ports.owners("127.0.0.1", 82) == {8}


def test_the_monitor_does_not_restart_an_app_that_was_just_deleted(oa, svc, sysd):
    port = _installed(oa, svc, sysd)
    spec = oa.get_spec(SLUG)
    oa.remove_app(SLUG, actor=OLD)
    sysd.calls.clear()
    assert svc._bounce(SLUG, spec, port=port)["ok"] is False
    assert sysd.calls == []


# --- root's copy of the app's credential --------------------------------------------

CRED = f"neo-app-{SLUG}-cred.service"


def _with_key(oa, svc, sysd, tmp_path, name=f"{SLUG}_token.json"):
    _installed(oa, svc, sysd, CRED)
    key = tmp_path / "creds" / name
    key.write_text("{}")
    from neo.domain import app_cred_unit
    (sysd.dir / CRED).write_text(app_cred_unit.copy_unit_text(APP, str(key), (1, 1)))
    (sysd.dir / APP).write_text(f"[Service]\n{app_cred_unit.load_line(APP)}\n")
    return key


def test_a_deleted_apps_credential_copy_goes_with_it(oa, svc, sysd, tmp_path):
    _with_key(oa, svc, sysd, tmp_path)
    assert oa.remove_app(SLUG) and sysd.cleaned == [CRED]


def test_a_copy_that_cannot_be_cleared_is_in_the_log(oa, svc, sysd, tmp_path, caplog):
    _with_key(oa, svc, sysd, tmp_path)
    sysd.refuses.add(("clean", CRED))
    assert oa.remove_app(SLUG) and SLUG in caplog.text and "until the next reboot" in caplog.text


def _disconnect(tmp_path, name):
    from types import SimpleNamespace
    from neo.core import integrations_registry as reg
    got = SimpleNamespace(slug="any", multi_account=False,
                          token_file="any_token.json", flag_file="any_enabled.flag", identity_mode="org")
    path = tmp_path / "creds" / name
    import unittest.mock as m
    with m.patch.object(reg, "_disconnect_paths", lambda *a: [(path, "")]):
        return reg.disconnect(got, user=None)


# A key of its own, and one it borrows from another connection.
@pytest.mark.parametrize("name", [f"{SLUG}_token.json", "other_token.json"])
def test_a_running_app_loses_a_key_that_is_disconnected(oa, svc, sysd, tmp_path, name):
    key = _with_key(oa, svc, sysd, tmp_path, name)
    sysd.calls.clear()
    assert _disconnect(tmp_path, name)["still_running"] == [] and not key.exists()
    assert f"--no-block try-restart {APP}" in sysd.calls


def test_a_stopped_app_loses_the_copy_too(oa, svc, sysd, tmp_path):
    _with_key(oa, svc, sysd, tmp_path)
    sysd.units[APP]["ActiveState"] = "inactive"
    _disconnect(tmp_path, f"{SLUG}_token.json")
    assert sysd.cleaned == [CRED]


def test_another_key_disconnected_restarts_nothing(oa, svc, sysd, tmp_path):
    _with_key(oa, svc, sysd, tmp_path)
    (tmp_path / "creds" / "zed_token.json").write_text("{}")
    sysd.calls.clear()
    _disconnect(tmp_path, "zed_token.json")
    assert sysd.calls == []


def test_an_app_whose_key_went_missing_before_is_left_running(oa, svc, sysd, tmp_path):
    _with_key(oa, svc, sysd, tmp_path).unlink()
    (tmp_path / "creds" / "zed_token.json").write_text("{}")
    sysd.calls.clear()
    _disconnect(tmp_path, "zed_token.json")
    assert sysd.calls == []


def test_an_app_that_reaches_the_key_by_a_link_is_restarted_too(oa, svc, sysd, tmp_path):
    key = _with_key(oa, svc, sysd, tmp_path, "linked.json")
    key.unlink()
    (tmp_path / "creds" / "zed_token.json").write_text("{}")
    key.symlink_to("zed_token.json")
    _disconnect(tmp_path, "zed_token.json")
    assert f"--no-block try-restart {APP}" in sysd.calls


def test_apps_that_cannot_be_looked_up_are_told_too(oa, svc, sysd, tmp_path, monkeypatch):
    _with_key(oa, svc, sysd, tmp_path)
    monkeypatch.setattr(svc, "service_entries", lambda org: 1 / 0)
    assert _disconnect(tmp_path, f"{SLUG}_token.json")["still_running"]


def test_a_restart_that_is_refused_is_told(oa, svc, sysd, tmp_path):
    from neo.core import integrations_registry as reg
    _with_key(oa, svc, sysd, tmp_path)
    sysd.sudo = False
    out = _disconnect(tmp_path, f"{SLUG}_token.json")
    assert out["moved"] and out["still_running"] == [SLUG]
    note = reg.still_running_note(out)
    assert "ask an admin" in note and SLUG not in note


def test_an_app_that_no_longer_loads_a_key_is_left_alone(oa, svc, sysd, tmp_path):
    _with_key(oa, svc, sysd, tmp_path).unlink()
    (sysd.dir / APP).write_text("[Service]\n")         # its old copy unit stays behind
    (tmp_path / "creds" / "zed_token.json").write_text("{}")
    sysd.calls.clear()
    _disconnect(tmp_path, "zed_token.json")
    assert sysd.calls == []


def test_an_app_that_reads_the_key_itself_is_restarted_too(oa, svc, sysd, tmp_path):
    key = _with_key(oa, svc, sysd, tmp_path)
    (sysd.dir / APP).write_text(f"[Service]\nLoadCredential={svc.CRED_ID}:{key}\n")
    _disconnect(tmp_path, key.name)
    assert f"--no-block try-restart {APP}" in sysd.calls
