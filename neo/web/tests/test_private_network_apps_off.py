"""Private-network apps are switched off in this version: systemd would start
them as root from files Neo's own account can change. Nothing installs, writes
or starts one, no setting turns it back on, and the record stays."""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from neo.domain import app_private_net as P
from neo.domain import app_private_net_launcher as L

pytestmark = pytest.mark.usefixtures("settings_there")

SLUG, PLAIN, ADMIN = "lab_net", "plain_one", "avery@example.com"
SAID = "Private-network apps come in the next update"
BASE = {"kind": "service", "identity_mode": "org", "start_command": "node app.mjs", "health_path": "/healthz"}
PN = {"tun": True, "allow": ["gw.example.com"]}
SPEC = {**BASE, "slug": SLUG, "display_name": "Lab Net", "private_network": PN,
        "runtime_image": {"distro": "ubuntu", "suite": "noble", "packages": ["curl"]}}
IMG = {"id": "f" * 64, "rootfs": "/x/rootfs", "manifest": {"overlay": {
    "layout": 1, "artifacts": [], "mountpoints": ["dev/net", P.IN_RELAY_DIR.lstrip("/")],
    "mountfiles": [P.IN_LAUNCHER.lstrip("/")]}}}
NET = {"hosts": {"gw.example.com": ["203.0.113.7"]}, "endpoints": [["203.0.113.7", 443]]}


@pytest.fixture(params=[None, "1"], ids=["plain", "every setting says yes"])
def w(request, monkeypatch, tmp_path):
    """An approved app of this kind, and a systemd that only writes down what it is told."""
    import importlib
    for k, v in {"NEO_STATE_DB": "s.db", "ECHO_APP_SERVICE_ROOT": "apps", "ECHO_APP_STATE_ROOT": "state",
                 "NEO_SYSTEMD_DIR": "units"}.items():
        monkeypatch.setenv(k, str(tmp_path / v))
    monkeypatch.setenv("NEO_HOME", str(Path(__file__).resolve().parents[3]))
    if request.param:
        for k in ("NEO_CUTOVER_PRIVATE_NETWORK", "PRIVATE_NETWORK_APPS", "NEO_PRIVATE_NETWORK_APPS",
                  "ECHO_PRIVATE_NETWORK_APPS"):
            monkeypatch.setenv(k, "1")
    from neo.domain import app_runner, app_service, app_ui, org_apps
    for m in (org_apps, app_ui, app_runner, app_service, L):
        importlib.reload(m)
    conn = org_apps._conn()
    conn.execute("CREATE TABLE IF NOT EXISTS users (email TEXT PRIMARY KEY, role TEXT, is_primary INTEGER)")
    conn.execute("INSERT INTO users VALUES (?, 'super_admin', 0)", (ADMIN,))
    conn.commit()
    conn.close()
    org_apps.add_app(dict(SPEC), created_by=ADMIN)
    org_apps.add_app({**BASE, "slug": PLAIN, "display_name": "Plain"}, created_by=ADMIN)
    for s in (SLUG, PLAIN):
        app_ui.put_file(s, "app.mjs", b"1\n", actor=ADMIN)
    app_service.UNIT_DIR = tmp_path / "units"
    app_service.UNIT_DIR.mkdir()
    done = []

    def sudo(argv, *, stdin=None):
        done.append([Path(argv[0]).name, *argv[1:]])
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")
    monkeypatch.setattr(app_service, "_sudo", sudo)
    monkeypatch.setattr(app_service, "journal", lambda *a, **k: "")
    monkeypatch.setattr(app_service, "_unit_facts", lambda unit: {"ActiveState": "inactive"})
    monkeypatch.setattr(app_service, "ensure_image", lambda slug, spec, refresh=False:
                        done.append(["image", slug]) or (IMG if slug == SLUG else None))
    monkeypatch.setattr(app_service, "wait_healthy", lambda *a, **k: {"ok": True, "url": "x", "ms": 1})
    monkeypatch.setattr(P, "resolve", lambda spec, getaddrinfo=None: NET)
    app_service.done = done
    yield org_apps, app_service
    importlib.reload(app_service)


def test_nothing_installs_or_starts_one(w):
    org_apps, svc = w
    before = org_apps.get_spec(SLUG)
    assert not org_apps.private_network_blockers(SLUG, before)       # approved: only the switch says no
    for call in (svc.install, svc.restart):
        with pytest.raises(ValueError, match=SAID):
            call(SLUG)
    assert svc.done == [] and org_apps.get_spec(SLUG) == before      # not even a port was taken
    port = org_apps.assign_service_port(SLUG)                        # as an older install left it
    for call in (svc.install, svc.restart, svc.start):
        with pytest.raises(ValueError, match=SAID):
            call(SLUG)
    got = svc._bounce(SLUG, org_apps.get_spec(SLUG), port=port)
    assert not got["ok"] and SAID in got["error"]
    assert svc.done == []
    assert org_apps.get_spec(SLUG)["private_network"] == before["private_network"]


def test_no_unit_text_is_made_for_one(w):
    org_apps, svc = w
    port, spec = org_apps.assign_service_port(SLUG), org_apps.get_spec(SLUG)
    for call in (lambda: svc.unit_text(SLUG, spec, port=port, image=IMG, net=NET),
                 lambda: svc.private_net_unit_text(SLUG, spec, port=port, image=IMG, net=NET),
                 lambda: svc.private_net_relay_unit_text(SLUG, spec, port=port, net=NET),
                 lambda: svc.net_context(SLUG, spec)):
        with pytest.raises(ValueError, match=SAID):
            call()


def test_an_older_installs_unit_is_not_started_for_a_record_that_dropped_the_field(w):
    org_apps, svc = w
    port = org_apps.assign_service_port(PLAIN)
    unit = svc.UNIT_DIR / org_apps.service_unit_name(PLAIN)
    unit.write_text(f"[Service]\nExecStart=/usr/bin/python3 -I {P.IN_LAUNCHER}\n")
    with pytest.raises(ValueError, match=SAID):
        svc.start(PLAIN)
    assert SAID in svc._bounce(PLAIN, org_apps.get_spec(PLAIN), port=port)["error"]
    assert svc.done == []
    svc.restart(PLAIN)          # writes an ordinary unit over it first
    assert ["tee", str(unit)] in svc.done


def test_an_ordinary_app_installs_and_starts(w):
    org_apps, svc = w
    svc.install(PLAIN)
    assert svc.start(PLAIN)["ok"] and svc.restart(PLAIN)["ok"]
    assert svc._bounce(PLAIN, org_apps.get_spec(PLAIN), port=org_apps.service_port(PLAIN))["ok"]


def test_one_that_is_left_can_be_stopped(w):
    org_apps, svc = w
    org_apps.assign_service_port(SLUG)
    svc.stop(SLUG)
    units = {"neo-app-lab_net.service", "neo-app-lab_net-netrelay.service", "neo-app-lab_net-egress.service"}
    assert {c[-1] for c in svc.done} == units == set(svc._units(SLUG))
    guide = (Path(__file__).resolve().parents[2] / "core/cards/apps.md").read_text()
    assert SAID.upper().split(" COME")[0] in guide
    assert all(u.replace("lab_net", "<slug>") in guide for u in units)


def test_the_launcher_that_root_runs_says_no_by_itself(w):
    """Everything it could do to the system is a fake that fails the test."""
    class Nothing:
        def __getattr__(self, name):
            raise AssertionError(f"it went on: {name}")
    with pytest.raises(L.Refuse, match=SAID):
        L.main({}, Nothing())
