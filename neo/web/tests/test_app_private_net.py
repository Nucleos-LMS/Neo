"""private_network + artifacts on kind="service" apps.

A generic platform primitive: a service app may declare its OWN network
namespace (optionally with /dev/net/tun) and app-owned, sha256-pinned
artifacts laid read-only into its image. Whatever runs inside — a tunnel
client, a test fixture — is the APP's business; the platform knows no vendor.
Every test here uses a made-up one ("acme-tunnel").

Pinned:
* who may set it: the VALUE needs a super admin (or owner role), pinned by
  sha256 and re-checked at every render; sharing/co-owning/copying follow
  the normal app rules;
* the unit: no PrivateUsers= (its setgroups "deny" is permanent); the
  launcher's stage 0 makes the user namespace, holding only STAGE0_CAPS as
  host caps, writing "0 0 1" maps without "deny", dropping everything before
  the child runs; /dev/net/tun only when tun,
  IPAddressAllow = loopback + declared hosts + declared CIDRs, no host-network
  command, nothing over /proc — and every OTHER unit byte-identical;
* the relay: the only door out of the netns opens to the declared
  host:port pairs and to the app's own allow-list proxy;
* the launcher: namespaces before any network command, a private /proc is
  mandatory, pid 1 drops its caps before any thread starts;
* artifacts: sha256-checked before and after the copy, 0444, part of the
  image id; nothing is unpacked or executed by the platform.

No test here starts a unit, opens a tunnel or touches the host network.
"""
from __future__ import annotations

import base64
import hashlib
import importlib
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))
os.environ.setdefault("VULCAN_ENV", "dev")

from neo.domain import app_private_net as P                        # noqa: E402
from neo.domain import app_private_net_launcher as L               # noqa: E402
from neo.domain import app_private_net_relay as R                  # noqa: E402

pytestmark = pytest.mark.usefixtures("settings_there")

ADMIN = "avery@org7.example"
ADMIN2 = "staff13@example.com"
MEMBER = "staff19@example.com"
SLUG = "lab_net"
HOST = "gw.example.com"
CIDR = "10.20.0.0/24"
PN = {"tun": True, "allow": [HOST, CIDR], "caps": ["CAP_SETUID", "CAP_SETGID"],
      "scratch": ["/opt/acme-tunnel"]}
RI = {"distro": "ubuntu", "suite": "noble", "packages": ["curl"]}
SPEC = {"slug": SLUG, "display_name": "Lab Net", "kind": "service",
        "identity_mode": "org", "start_command": "python3 app.py",
        "health_path": "/healthz", "runtime_image": RI, "private_network": PN}
HOST_IPS = ["203.0.113.7"]          # TEST-NET-3; rendered only, never resolved
PUB = ["93.184.215.14", "93.184.215.15"]   # public; fake resolver only, never dialled
NET = {"hosts": {HOST: HOST_IPS}, "endpoints": [["203.0.113.7", 443]]}
IMG = {"id": "f" * 64, "rootfs": "/fixed/neo-data/apps/lab_net/images/x/rootfs",
       "manifest": {"overlay": {"layout": 1, "artifacts": [],
                                "mountpoints": ["dev/net", "opt/acme-tunnel",
                                                P.IN_RELAY_DIR.lstrip("/")],
                                "mountfiles": [P.IN_LAUNCHER.lstrip("/")]}}}
PLAIN_IMG = {"id": IMG["id"], "rootfs": IMG["rootfs"]}


def _seed_roles(org_apps, roles: dict) -> None:
    conn = org_apps._conn()
    try:
        conn.execute("CREATE TABLE IF NOT EXISTS users ("
                     " email TEXT PRIMARY KEY, role TEXT, is_primary INTEGER)")
        for e, r in roles.items():
            conn.execute("INSERT OR REPLACE INTO users (email, role, is_primary)"
                         " VALUES (?, ?, 0)", (e, r))
        conn.commit()
    finally:
        conn.close()


@pytest.fixture()
def mods(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "pnet.db"))
    monkeypatch.setenv("ECHO_APP_SERVICE_ROOT", str(tmp_path / "apps"))
    monkeypatch.setenv("ECHO_APP_STATE_ROOT", str(tmp_path / "state"))
    monkeypatch.setenv("NEO_HOME", str(_ROOT))
    from neo.domain import org_apps
    from neo.domain import app_ui
    from neo.domain import app_runner
    from neo.domain import app_service
    for m in (org_apps, app_ui, app_runner, app_service):
        importlib.reload(m)
    # Off in this version (test_private_network_apps_off.py). These tests keep
    # the switched-off code right for the update that turns it on.
    monkeypatch.setattr(app_service, "PRIVATE_NETWORK_APPS", True)
    _seed_roles(org_apps, {ADMIN: "super_admin", ADMIN2: "super_admin",
                           MEMBER: "member"})
    return org_apps, app_service


@pytest.fixture()
def app(mods):
    org_apps, app_service = mods
    org_apps.add_app(json.loads(json.dumps(SPEC)), created_by=ADMIN)
    return org_apps, app_service


def _unit(app_service, org_apps, **kw) -> str:
    port = org_apps.assign_service_port(SLUG)
    return app_service.unit_text(SLUG, org_apps.get_spec(SLUG), port=port,
                                 image=kw.pop("image", IMG), net=kw.pop("net", NET), **kw)


def _directives(text: str, key: str) -> list[str]:
    return [ln.split("=", 1)[1] for ln in text.splitlines() if ln.startswith(key + "=")]


def _without_pn(spec: dict) -> dict:
    return {k: v for k, v in spec.items() if k != "private_network"}


# ------------------------------------------------------------ validation --

def test_valid_private_network_passes(mods):
    org_apps, _ = mods
    assert org_apps.validate_spec(json.loads(json.dumps(SPEC))) == []
    assert org_apps.validate_private_network({"allow": ["api.example.com:8443"]}) == []
    assert org_apps.validate_private_network(
        {"allow": [HOST], "scratch": ["/opt/acme", "/opt/.acme"]}) == []


@pytest.mark.parametrize("bad, why", [
    ("yes", "object"),
    ({"tun": True}, "allow"),
    ({"tun": True, "allow": []}, "allow"),
    ({"tun": "1", "allow": [HOST]}, "tun"),
    ({"tun": True, "allow": [HOST], "vendor": "x"}, "unknown"),
    ({"tun": True, "allow": ["https://gw.example.com/"]}, "host"),
    ({"tun": True, "allow": ["203.0.113.7"]}, "host"),
    ({"tun": True, "allow": ["GW.example.com"]}, "host"),
    ({"tun": True, "allow": [HOST + ":0"]}, "port"),
    ({"tun": True, "allow": [HOST + ":0443"]}, "port"),
    ({"tun": True, "allow": ["192.0.2.97/24"]}, "private"),
    ({"tun": True, "allow": ["10.0.0.0/7"]}, "private"),
    ({"tun": True, "allow": ["10.20.0.1/24"]}, "network form"),
    ({"tun": True, "allow": ["10.255.0.0/24"]}, "reserves"),
    ({"tun": True, "allow": ["127.0.0.0/8"]}, "allow"),
    ({"tun": True, "allow": ["fd00::/8"]}, "IPv4"),
    ({"tun": False, "allow": [HOST, CIDR]}, "tun"),
    ({"allow": [CIDR]}, "tun"),
    ({"tun": True, "allow": [HOST, HOST]}, "repeat"),
    ({"tun": True, "allow": [f"h{i}.example.com" for i in range(9)]}, "allow"),
    ({"tun": True, "allow": [HOST], "caps": ["CAP_SYS_ADMIN"]}, "caps"),
    ({"tun": True, "allow": [HOST], "caps": ["CAP_DAC_OVERRIDE"]}, "caps"),
    ({"tun": True, "allow": [HOST], "scratch": ["/etc/acme"]}, "scratch"),
    ({"tun": True, "allow": [HOST], "scratch": ["/opt/../etc"]}, "scratch"),
    ({"tun": True, "allow": [HOST], "scratch": ["/opt"]}, "scratch"),
    ({"tun": True, "allow": [HOST], "scratch": ["/opt/./x"]}, "scratch"),
    ({"tun": True, "allow": [HOST], "scratch": ["/opt/.."]}, "scratch"),
])
def test_bad_private_network_is_refused(mods, bad, why):
    org_apps, _ = mods
    errs = org_apps.validate_private_network(bad)
    assert errs and any(why in e for e in errs), errs


def test_private_network_and_artifacts_need_a_runtime_image(mods):
    org_apps, _ = mods
    spec = {k: v for k, v in SPEC.items() if k != "runtime_image"}
    assert any("needs a runtime_image" in e for e in org_apps.validate_spec(spec))
    spec = {**spec, "private_network": None,
            "artifacts": [{"file": "a.tgz", "sha256": "0" * 64}]}
    assert any("artifacts needs a runtime_image" in e for e in org_apps.validate_spec(spec))


def test_private_network_is_refused_on_a_non_service_kind(mods):
    org_apps, _ = mods
    spec = {"slug": "x", "display_name": "X", "kind": "api_key",
            "identity_mode": "org", "private_network": PN}
    assert any("private_network" in e and "service" in e
               for e in org_apps.validate_spec(spec))


@pytest.mark.parametrize("bad", [
    [], "a.tgz", [{"file": "a.tgz"}], [{"file": "a.tgz", "sha256": "X" * 64}],
    [{"file": "../a.tgz", "sha256": "0" * 64}], [{"file": "d/a.tgz", "sha256": "0" * 64}],
    [{"file": "a.tgz", "sha256": "0" * 64, "url": "http://x"}],
    [{"file": "a.tgz", "sha256": "0" * 64}, {"file": "a.tgz", "sha256": "1" * 64}],
])
def test_bad_artifacts_are_refused(mods, bad):
    org_apps, _ = mods
    assert org_apps.validate_artifacts(bad)


# ----------------------------------------------------------- approvals --

def test_super_admin_may_create_and_is_the_approver(app):
    org_apps, _ = app
    ap = org_apps.private_network_approval(SLUG)
    assert ap["approved_by"] == ADMIN
    assert ap["sha256"] == org_apps.private_network_hash(PN)
    assert org_apps.private_network_blockers(SLUG) == []


def test_member_may_not_create(mods):
    org_apps, _ = mods
    with pytest.raises(ValueError, match="super admin"):
        org_apps.add_app(json.loads(json.dumps(SPEC)), created_by=MEMBER)
    assert org_apps.get_spec(SLUG) is None


def test_unknown_role_fails_closed(mods):
    org_apps, _ = mods
    with pytest.raises(ValueError, match="super admin"):
        org_apps.add_app(json.loads(json.dumps(SPEC)), created_by="who@org7.example")


def test_member_may_create_the_same_app_without_the_field(mods):
    org_apps, _ = mods
    org_apps.add_app(_without_pn(SPEC), created_by=MEMBER)
    assert org_apps.private_network_approval(SLUG) is None


def test_member_cannot_add_private_network_to_their_service(mods):
    org_apps, _ = mods
    org_apps.add_app(_without_pn(SPEC), created_by=MEMBER)
    with pytest.raises(ValueError, match="super admin"):
        org_apps.update_app(SLUG, {"private_network": PN}, actor=MEMBER)


def test_super_admin_may_add_it_to_a_members_service(mods):
    org_apps, _ = mods
    org_apps.add_app(_without_pn(SPEC), created_by=MEMBER)
    org_apps.update_app(SLUG, {"private_network": PN}, actor=ADMIN)
    assert org_apps.private_network_approval(SLUG)["approved_by"] == ADMIN
    assert org_apps.private_network_blockers(SLUG) == []


def test_a_member_co_owner_may_edit_everything_but_the_network(app):
    org_apps, _ = app
    org_apps.add_owner(SLUG, MEMBER, actor=ADMIN)
    org_apps.update_app(SLUG, {"start_command": "python3 other.py"}, actor=MEMBER)
    assert org_apps.private_network_approval(SLUG)["approved_by"] == ADMIN
    with pytest.raises(ValueError, match="super admin"):
        org_apps.update_app(SLUG, {"private_network": {**PN, "allow": [HOST]}},
                            actor=MEMBER)


def test_removing_the_network_drops_the_approval(app):
    org_apps, _ = app
    org_apps.update_app(SLUG, {"private_network": None}, actor=ADMIN)
    assert org_apps.private_network_approval(SLUG) is None


def test_super_admin_change_re_approves(app):
    org_apps, _ = app
    new = {**PN, "allow": [HOST]}
    org_apps.update_app(SLUG, {"private_network": new}, actor=ADMIN2)
    ap = org_apps.private_network_approval(SLUG)
    assert ap["approved_by"] == ADMIN2
    assert ap["sha256"] == org_apps.private_network_hash(new)


def test_a_copy_keeps_the_approval_only_for_an_identical_value(app):
    org_apps, _ = app
    org_apps.copy_app(SLUG, actor=ADMIN2, new_slug="lab_net2")
    ap = org_apps.private_network_approval("lab_net2")
    assert ap["approved_by"] == ADMIN and ap["sha256"] == org_apps.private_network_hash(PN)
    assert org_apps.private_network_blockers("lab_net2") == []


def test_demoted_approver_blocks_the_next_render(app):
    org_apps, app_service = app
    _seed_roles(org_apps, {ADMIN: "member"})
    assert any("no longer a super admin" in b
               for b in org_apps.private_network_blockers(SLUG))
    with pytest.raises(ValueError, match="no longer a super admin"):
        _unit(app_service, org_apps)
    org_apps.approve_private_network(SLUG, actor=ADMIN2)
    assert org_apps.private_network_blockers(SLUG) == []
    _unit(app_service, org_apps)


def test_member_cannot_approve(app):
    org_apps, _ = app
    with pytest.raises(PermissionError):
        org_apps.approve_private_network(SLUG, actor=MEMBER)


def test_tampered_value_blocks_render(app):
    org_apps, app_service = app
    conn = org_apps._conn()
    spec = org_apps.get_spec(SLUG)
    spec["private_network"]["allow"].append("evil.example.com")
    conn.execute("UPDATE org_apps SET spec_json = ? WHERE slug = ?",
                 (json.dumps(spec), SLUG))
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="changed since it was approved"):
        _unit(app_service, org_apps)


def test_a_row_written_around_org_apps_cannot_render(mods):
    org_apps, app_service = mods
    org_apps.add_app(_without_pn(SPEC), created_by=ADMIN)
    conn = org_apps._conn()
    conn.execute("UPDATE org_apps SET spec_json = ? WHERE slug = ?",
                 (json.dumps(SPEC), SLUG))
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="no super-admin approval"):
        _unit(app_service, org_apps)


def test_a_recreated_slug_does_not_inherit_a_stale_approval(app):
    org_apps, _ = app
    org_apps.remove_app(SLUG, actor=ADMIN)
    assert org_apps.private_network_approval(SLUG) is None


def test_sweep_does_not_bounce_an_unapproved_unit(app, monkeypatch):
    org_apps, app_service = app
    calls = []
    monkeypatch.setattr(app_service, "_systemctl", lambda *a: calls.append(a))
    _seed_roles(org_apps, {ADMIN: "member"})
    port = org_apps.assign_service_port(SLUG)
    out = app_service._bounce(SLUG, org_apps.get_spec(SLUG), port=port)
    assert out["ok"] is False and "refused" in out["error"] and calls == []


# -------------------------------------------------------------- the unit --

def test_unit_runs_the_launcher_which_makes_the_user_namespace(app):
    org_apps, app_service = app
    u = _unit(app_service, org_apps).splitlines()
    # PrivateUsers=yes on systemd 255 = setgroups "deny" forever: the app's
    # setgroups()/initgroups() would be EPERM again.
    assert "PrivateUsers=yes" not in u and "PrivateUsers=no" in u
    assert "DynamicUser=yes" not in u
    text = "\n".join(u)
    assert _directives(text, "User") == ["root"] and _directives(text, "Group") == ["root"]
    assert _directives(text, "ExecStart") == [f"/usr/bin/python3 -I {P.IN_LAUNCHER}"]
    assert _directives(text, "RestrictNamespaces") == ["user mnt net pid uts"]
    assert "NoNewPrivileges=yes" in u


def test_unit_bounding_set_is_exactly_stage_0s(app):
    org_apps, app_service = app
    (bset,) = _directives(_unit(app_service, org_apps), "CapabilityBoundingSet")
    assert bset.split() == ["CAP_SYS_ADMIN", "CAP_SETUID", "CAP_SETGID", "CAP_SETFCAP",
                            "CAP_SETPCAP"]
    assert tuple(bset.split()) == P.STAGE0_CAPS == L.STAGE0_CAPS
    # The app's declared caps are NOT host caps any more — not even briefly.
    for forbidden in ("CAP_NET_ADMIN", "CAP_NET_BIND_SERVICE", "CAP_DAC_OVERRIDE",
                      "CAP_SYS_PTRACE", "CAP_SYS_MODULE", "CAP_NET_RAW",
                      "CAP_SYS_RAWIO", "CAP_KILL", "CAP_CHOWN", "CAP_FOWNER"):
        assert forbidden not in bset


@pytest.mark.parametrize("unit_fn", ["pnet", "plain", "egress", "relay"])
def test_only_the_launcher_ever_holds_a_host_capability(app, unit_fn):
    org_apps, app_service = app
    port = org_apps.assign_service_port(SLUG)
    spec = org_apps.get_spec(SLUG)
    text = {
        "pnet": lambda: _unit(app_service, org_apps),
        "plain": lambda: app_service.unit_text(SLUG, _without_pn(spec), port=port,
                                               image=PLAIN_IMG),
        "egress": lambda: app_service.egress_unit_text(SLUG, spec, port=port),
        "relay": lambda: app_service.private_net_relay_unit_text(SLUG, spec, port=port,
                                                                 net=NET),
    }[unit_fn]()
    caps = [c for v in _directives(text, "CapabilityBoundingSet") for c in v.split()]
    amb = [c for v in _directives(text, "AmbientCapabilities") for c in v.split()]
    if caps or amb:
        assert unit_fn == "pnet"
        assert tuple(caps) == tuple(amb) == P.STAGE0_CAPS
        assert _directives(text, "ExecStart") == [f"/usr/bin/python3 -I {P.IN_LAUNCHER}"]
        assert "NoNewPrivileges=yes" in text.splitlines()


def test_unit_ambient_caps_are_stage_0s_never_the_apps(app):
    org_apps, app_service = app
    u = _unit(app_service, org_apps)
    # systemd 255 leaves CAP_SETUID out of a root+NNP unit's permitted set
    # unless it is ambient (measured). The app's caps here would be HOST caps.
    (amb,) = _directives(u, "AmbientCapabilities")
    assert tuple(amb.split()) == P.STAGE0_CAPS
    for c in P.app_caps(org_apps.get_spec(SLUG)):
        if c not in P.STAGE0_CAPS:
            assert c not in amb
    assert "CAP_NET_ADMIN" not in amb


def test_tun_device_only_when_declared(app):
    org_apps, app_service = app
    u = _unit(app_service, org_apps)
    assert _directives(u, "DeviceAllow") == ["/dev/net/tun rw"]
    assert "PrivateDevices=yes" in u.splitlines()
    assert "BindPaths=/dev/net/tun:/dev/net/tun" in u.splitlines()
    org_apps.update_app(SLUG, {"private_network": {"allow": [HOST]}}, actor=ADMIN)
    u = _unit(app_service, org_apps)
    assert not _directives(u, "DeviceAllow") and "/dev/net/tun" not in u
    (bset,) = _directives(u, "CapabilityBoundingSet")
    assert bset.split() == list(P.STAGE0_CAPS)
    (allow,) = _directives(u, "IPAddressAllow")
    assert allow.split() == ["127.0.0.0/8", "::1", "203.0.113.7/32"]


def test_unit_egress_is_the_declared_hosts_and_cidrs_only(app):
    org_apps, app_service = app
    u = _unit(app_service, org_apps)
    assert "IPAddressDeny=any" in u.splitlines()
    (allow,) = _directives(u, "IPAddressAllow")
    assert allow.split() == ["127.0.0.0/8", "::1", "203.0.113.7/32", "10.255.0.0/30", CIDR]


def test_unit_carries_no_host_network_command(app):
    org_apps, app_service = app
    u = _unit(app_service, org_apps)
    for key in ("ExecStartPre", "ExecStartPost", "ExecStop", "ExecStopPost",
                "ExecReload", "PermissionsStartOnly"):
        assert not _directives(u, key), key
    for v in _directives(u, "ExecStart"):
        assert not v.startswith(("+", "!", "-+", "@")), v
    assert "PrivateNetwork" not in u


def test_unit_swaps_the_proc_overmounts_for_its_own_masking(app):
    org_apps, app_service = app
    u = _unit(app_service, org_apps).splitlines()
    assert "ProtectKernelTunables=no" in u and "ReadOnlyPaths=/sys" in u
    assert "ProtectKernelLogs=no" in u
    assert "SystemCallFilter=@system-service" in u
    assert "SystemCallFilter=mount umount2" in u
    assert not any(ln.startswith("ProtectHostname=") for ln in u)
    assert "SystemCallFilter=~sethostname setdomainname" in u
    assert "ProtectKernelModules=yes" in u and "ProtectControlGroups=yes" in u
    assert [ln for ln in u if app_service._proc_overmount(ln)] == []


@pytest.mark.parametrize("line", [
    "ProtectHostname=yes", "ProtectKernelLogs=yes", "ProtectKernelTunables=yes",
    "ProtectProc=invisible", "ProcSubset=pid", "InaccessiblePaths=-/proc/kcore",
    "ReadOnlyPaths=/proc/sys", "ReadOnlyPaths=/sys /proc", "TemporaryFileSystem=/proc/scsi:ro",
    "BindReadOnlyPaths=/dev/null:/proc/kallsyms", "BindPaths=-/proc/sys/net",
])
def test_proc_overmount_detector_catches(app, line):
    assert app[1]._proc_overmount(line)


@pytest.mark.parametrize("line", [
    "ProtectHostname=no", "ProtectKernelTunables=no", "ReadOnlyPaths=/sys",
    "BindReadOnlyPaths=/proc/x:/opt/x", "BindPaths=/dev/net/tun:/dev/net/tun",
    "TemporaryFileSystem=/root", "ProtectClock=yes", "PrivateDevices=yes",  # install-path-ok: sandbox hardening line under test
])
def test_proc_overmount_detector_passes(app, line):
    assert not app[1]._proc_overmount(line)


def test_a_new_proc_overmounting_hardening_line_fails_the_render(app, monkeypatch):
    org_apps, app_service = app
    monkeypatch.setattr(app_service, "SERVICE_HARDENING",
                        [*app_service.SERVICE_HARDENING, "ProtectProc=invisible"])
    with pytest.raises(RuntimeError, match="overmount /proc"):
        _unit(app_service, org_apps)
    assert "ProtectProc=invisible" in app_service.unit_text(
        SLUG, _without_pn(org_apps.get_spec(SLUG)),
        port=org_apps.assign_service_port(SLUG), image=PLAIN_IMG)


def test_plain_units_keep_every_proc_protection(app):
    org_apps, app_service = app
    u = app_service.unit_text(SLUG, _without_pn(org_apps.get_spec(SLUG)),
                              port=org_apps.assign_service_port(SLUG),
                              image=PLAIN_IMG).splitlines()
    for ln in ("ProtectHostname=yes", "ProtectKernelTunables=yes",
               "ProtectKernelLogs=yes", "RestrictNamespaces=yes", "DynamicUser=yes"):
        assert ln in u, ln
    assert "PrivateUsers=yes" not in u


def test_pnet_unit_is_the_plain_unit_with_only_named_rewrites(app):
    from neo.domain import app_runner
    org_apps, app_service = app
    u = _unit(app_service, org_apps).splitlines()
    rewritten = {"CapabilityBoundingSet=", "AmbientCapabilities=", "ProtectKernelTunables=yes",
                 "ProtectKernelLogs=yes", "ProtectHostname=yes",
                 "RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX",
                 "IPAddressAllow=127.0.0.0/8 ::1"}
    for ln in app_runner.HARDENING:
        if ln not in rewritten:
            assert ln in u, ln


def test_start_command_cannot_smuggle_unit_syntax(mods):
    org_apps, app_service = mods
    spec = {**json.loads(json.dumps(SPEC)),
            "start_command": 'python3 app.py "a b" %h $X \\ \'c\' ;ExecStartPre=+/x'}
    org_apps.add_app(spec, created_by=ADMIN)
    u = _unit(app_service, org_apps)
    assert not _directives(u, "ExecStartPre")
    (b64,) = [v for v in _directives(u, "Environment")
              if v.startswith('"ECHO_APP_START_COMMAND_B64=')]
    assert base64.b64decode(b64.split("=", 1)[1].rstrip('"')).decode() == \
        spec["start_command"].strip()


def test_unit_refuses_without_overlay_image_or_resolved_hosts(app):
    org_apps, app_service = app
    with pytest.raises(ValueError, match="runtime image"):
        _unit(app_service, org_apps, image=None)
    with pytest.raises(ValueError, match="mountpoints"):
        _unit(app_service, org_apps, image={**IMG, "manifest": {}})
    with pytest.raises(ValueError, match="resolved"):
        _unit(app_service, org_apps, net=None)


def test_unit_requires_and_orders_after_its_relay(app):
    org_apps, app_service = app
    u = _unit(app_service, org_apps)
    relay = f"neo-app-{SLUG}-netrelay.service"
    assert relay in _directives(u, "Requires") and relay in _directives(u, "After")
    assert f"BindPaths=/run/{P.relay_runtime_name(SLUG)}:{P.IN_RELAY_DIR}" in u.splitlines()
    assert "BindReadOnlyPaths=-/etc/resolv.conf:/etc/resolv.conf" not in u.splitlines()


def test_launcher_env_carries_the_resolved_config(app):
    org_apps, app_service = app
    env = dict(v.strip('"').split("=", 1) for v in _directives(_unit(app_service, org_apps),
                                                                "Environment")
               if v.startswith('"ECHO_PNET_'))
    assert env["ECHO_PNET_TUN"] == "1"
    assert env["ECHO_PNET_HOSTS"] == f"{HOST}=203.0.113.7"
    assert env["ECHO_PNET_ENDPOINTS"] == "203.0.113.7:443"
    assert env["ECHO_PNET_SCRATCH"] == "/opt/acme-tunnel"
    assert env["ECHO_PNET_APP_CAPS"] == "CAP_NET_ADMIN,CAP_SETUID,CAP_SETGID"


def test_relay_unit_has_no_caps_and_reaches_only_the_declared_hosts(app):
    org_apps, app_service = app
    port = org_apps.assign_service_port(SLUG)
    net = {"hosts": {HOST: HOST_IPS + ["198.51.100.9"]},
           "endpoints": [["203.0.113.7", 443], ["198.51.100.9", 443]]}
    r = app_service.private_net_relay_unit_text(SLUG, org_apps.get_spec(SLUG),
                                                port=port, net=net)
    lines = r.splitlines()
    assert "DynamicUser=yes" in lines and "CapabilityBoundingSet=" in lines
    assert "IPAddressDeny=any" in lines
    assert _directives(r, "IPAddressAllow") == ["127.0.0.1/32 198.51.100.9/32 203.0.113.7/32"]
    assert _directives(r, "User")[0].startswith("neo-npr-")
    assert _directives(r, "User")[0] != app_service.unit_user(SLUG)
    assert "PrivateUsers" not in r and "DeviceAllow" not in r
    assert "Environment=ECHO_NETRELAY_ENDPOINTS=203.0.113.7:443,198.51.100.9:443" in lines


def test_relay_refuses_without_resolved_hosts(app):
    org_apps, app_service = app
    with pytest.raises(ValueError):
        app_service.private_net_relay_unit_text(SLUG, org_apps.get_spec(SLUG), port=1,
                                                net=None)


def test_units_without_the_field_are_byte_identical(app):
    """The golden hashes in test_app_service_unit.py pin every other app;
    here: dropping the field gives exactly the plain unit, net or not."""
    org_apps, app_service = app
    spec = _without_pn(org_apps.get_spec(SLUG))
    port = org_apps.assign_service_port(SLUG)
    plain = app_service._plain_unit_text(SLUG, spec, port=port, image=PLAIN_IMG)
    # ... narrowed to the app's own loopback address.
    want = app_service._narrow_loopback(plain, port)
    assert app_service.unit_text(SLUG, spec, port=port, image=PLAIN_IMG) == want
    assert app_service.unit_text(SLUG, spec, port=port, image=PLAIN_IMG, net=NET) == want


# --------------------------------------------------------- the lifecycle --

class _Rec:
    def __init__(self):
        self.calls, self.stdins = [], []

    def __call__(self, argv, *, stdin=None):
        self.calls.append(list(argv))
        self.stdins.append(stdin)
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    def written(self):
        return [c[1] for c in self.calls if c[0].endswith("tee")]

    def systemctl(self):
        return [" ".join(c) for c in self.calls if c[0].endswith("systemctl")]


def _gai(*ips):
    return lambda host, port, *a, **k: [(socket.AF_INET, socket.SOCK_STREAM, 6, "",
                                         (ip, port)) for ip in ips]


@pytest.fixture()
def lifecycle(app, monkeypatch):
    org_apps, app_service = app
    r = _Rec()
    monkeypatch.setattr(app_service, "_sudo", r)
    monkeypatch.setattr(app_service, "journal", lambda *a, **k: "")
    monkeypatch.setattr(app_service, "_unit_facts", lambda unit: {"ActiveState": "inactive", "UnitFileState": "disabled", "UID": "[not set]"})
    monkeypatch.setattr(app_service, "ensure_image", lambda slug, spec, refresh=False: IMG)
    monkeypatch.setattr(P, "resolve", lambda spec, getaddrinfo=None:
                        _REAL_RESOLVE(spec, getaddrinfo=_gai(PUB[0])))
    from neo.domain import app_ui
    app_ui.put_file(SLUG, "app.mjs", b"console.log('hi')\n", actor=ADMIN)
    return org_apps, app_service, r


_REAL_RESOLVE = P.resolve


def test_install_writes_relay_before_app_and_enables_all_three(lifecycle):
    org_apps, app_service, r = lifecycle
    out = app_service.install(SLUG)
    base = "/etc/systemd/system/neo-app-" + SLUG
    assert r.written() == [f"{base}-egress.service", f"{base}-netrelay.service",
                           f"{base}.service"]
    assert set(out["enabled"]) == {f"neo-app-{SLUG}-egress.service",
                                   f"neo-app-{SLUG}-netrelay.service",
                                   f"neo-app-{SLUG}.service"}


def test_a_refused_install_writes_nothing(lifecycle):
    org_apps, app_service, r = lifecycle
    _seed_roles(org_apps, {ADMIN: "member"})
    with pytest.raises(ValueError):
        app_service.install(SLUG)
    assert r.written() == []


def test_restart_restarts_relay_and_re_resolves(lifecycle, monkeypatch):
    org_apps, app_service, r = lifecycle
    app_service.install(SLUG)
    r.calls.clear()
    r.stdins.clear()
    monkeypatch.setattr(P, "resolve", lambda spec, getaddrinfo=None:
                        _REAL_RESOLVE(spec, getaddrinfo=_gai(PUB[1])))
    app_service.restart(SLUG, wait=False)
    restarts = [c for c in r.systemctl() if " restart " in c]
    assert restarts == [f"/usr/bin/systemctl restart neo-app-{SLUG}-egress.service",
                        f"/usr/bin/systemctl restart neo-app-{SLUG}-netrelay.service",
                        f"/usr/bin/systemctl restart neo-app-{SLUG}.service"]
    assert any(f"{PUB[1]}/32" in (b or "") for b in r.stdins)


def test_remove_disables_the_relay_too(lifecycle):
    org_apps, app_service, r = lifecycle
    app_service.install(SLUG)
    r.calls.clear()
    app_service.remove(SLUG)
    assert f"/usr/bin/systemctl disable neo-app-{SLUG}-netrelay.service" in r.systemctl()


# --------------------------------------------------------------- resolve --

def test_resolve_returns_sorted_public_ips_and_endpoints():
    spec = {"private_network": {"allow": [HOST, "api.example.com:8443", CIDR],
                                "tun": True}}
    net = P.resolve(spec, getaddrinfo=_gai(PUB[1], PUB[0]))
    assert net["hosts"][HOST] == PUB
    assert [PUB[0], 8443] in net["endpoints"]
    assert [PUB[1], 443] in net["endpoints"]
    assert len(net["endpoints"]) == 4


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "203.0.113.7", "172.16.0.3", "169.254.169.254",
                                "100.64.0.1", "224.0.0.1"])
def test_resolve_refuses_non_public(ip):
    with pytest.raises(P.HostError):
        P.resolve_host(HOST, 443, getaddrinfo=_gai(ip))


def test_resolve_refuses_nothing_or_too_much():
    with pytest.raises(P.HostError):
        P.resolve_host(HOST, 443, getaddrinfo=_gai())
    with pytest.raises(P.HostError):
        P.resolve_host(HOST, 443, getaddrinfo=_gai(*[f"93.184.215.{i}" for i in range(1, 10)]))


# ----------------------------------------------------------------- relay --

def _peer(relay, uid=None):
    a, b = socket.socketpair(socket.AF_UNIX, socket.SOCK_STREAM)
    a.settimeout(5)
    if uid is not None:
        relay.peer_uid = uid
    t = threading.Thread(target=relay.handle, args=(b,), daemon=True)
    t.start()
    return a, t


def _upstream():
    srv = socket.create_server(("127.0.0.1", 0))
    return srv, srv.getsockname()[1]


def _relay(endpoints, **kw):
    return R.Relay(sock_path="/nonexistent", listen_port=0, egress_port=kw.pop("egress", 1),
                   endpoints=endpoints, peer_uid=os.getuid(), **kw)


def test_relay_tcp_to_a_declared_endpoint_splices():
    srv, port = _upstream()
    relay = _relay([("127.0.0.1", port)])
    c, _ = _peer(relay)
    c.sendall(json.dumps({"op": "tcp", "ip": "127.0.0.1", "port": port}).encode() + b"\n")
    up, _ = srv.accept()
    assert c.recv(3) == b"OK\n"
    c.sendall(b"hello")
    assert up.recv(5) == b"hello"
    up.sendall(b"world")
    assert c.recv(5) == b"world"


@pytest.mark.parametrize("hdr", [
    {"op": "tcp", "ip": "127.0.0.2", "port": 443},
    {"op": "udp", "ip": "8.8.8.8", "port": 443},
    {"op": "tcp", "ip": "127.0.0.1", "port": 22},
    {"op": "tcp", "ip": "127.0.0.1", "port": "443"},
    {"op": "tcp", "ip": "127.0.0.1"},
    {"op": "tcp", "ip": "127.0.0.1", "port": 443, "via": "x"},
    {"op": "connect", "host": "example.com"},
])
def test_relay_refuses_anything_but_a_declared_endpoint(hdr):
    relay = _relay([("127.0.0.1", 443)])
    c, t = _peer(relay)
    c.sendall(json.dumps(hdr).encode() + b"\n")
    assert c.recv(512).startswith(b"ERR ")
    t.join(2)


def test_relay_refuses_a_peer_that_is_not_the_app_uid():
    relay = _relay([("127.0.0.1", 443)])
    c, t = _peer(relay, uid=os.getuid() + 1)
    t.join(2)
    assert c.recv(16) == b""


def test_relay_refuses_an_overlong_header():
    relay = _relay([("127.0.0.1", 443)])
    c, t = _peer(relay)
    c.sendall(b"x" * 600)
    assert c.recv(64).startswith(b"ERR")
    t.join(2)


def test_relay_proxy_goes_to_the_egress_port_only():
    srv, port = _upstream()
    relay = _relay([], egress=port)
    c, _ = _peer(relay)
    c.sendall(b'{"op":"proxy"}\n')
    up, _ = srv.accept()
    assert c.recv(3) == b"OK\n"
    c.sendall(b"CONNECT")
    assert up.recv(7) == b"CONNECT"


def test_relay_udp_frames_both_ways():
    u = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    u.bind(("127.0.0.1", 0))
    port = u.getsockname()[1]
    relay = _relay([("127.0.0.1", port)])
    c, _ = _peer(relay)
    c.sendall(json.dumps({"op": "udp", "ip": "127.0.0.1", "port": port}).encode() + b"\n")
    assert c.recv(3) == b"OK\n"
    R.write_frame(c, b"hello-dgram")
    data, addr = u.recvfrom(100)
    assert data == b"hello-dgram"
    u.sendto(b"reply-dgram", addr)
    assert R.read_frame(c) == b"reply-dgram"


def test_relay_ingress_hands_a_client_to_a_parked_slot():
    relay = _relay([])
    slot, _ = _peer(relay)
    slot.sendall(b'{"op":"listen"}\n')
    a, b = socket.socketpair()
    threading.Thread(target=relay.ingress, args=(b,), daemon=True).start()
    assert slot.recv(1) == b"G"
    a.sendall(b"GET /healthz")
    assert slot.recv(12) == b"GET /healthz"


def test_relay_ingress_gives_up_without_a_slot(monkeypatch):
    monkeypatch.setattr(R, "SLOT_WAIT_S", 0.1)
    relay = _relay([])
    a, b = socket.socketpair()
    relay.ingress(b)
    assert a.recv(1) == b""


def test_relay_from_env_parses_endpoints():
    r = R.from_env({"ECHO_NETRELAY_SOCK": "/x", "ECHO_NETRELAY_LISTEN_PORT": "9",
                    "ECHO_NETRELAY_EGRESS_PORT": "10",
                    "ECHO_NETRELAY_ENDPOINTS": "203.0.113.7:443,198.51.100.9:8443"})
    assert r.endpoints == frozenset({("203.0.113.7", 443), ("198.51.100.9", 8443)})


@pytest.mark.parametrize("mod", [R, L])
def test_sandbox_modules_import_nothing_from_echo(mod):
    src = Path(mod.__file__).read_text()
    assert not re.search(r"^\s*(from|import)\s+(neo|org_apps|app_)",
                         src, re.M)


# -------------------------------------------------------------- launcher --

def _env(spec=None, **over):
    spec = spec or SPEC
    env = P.launcher_env(spec, net=NET, port=9100, egress_port=9200)
    env["PORT"] = "9100"
    # launcher_env writes NEO_ + its ECHO_ twin (lane neoenv); an override
    # spelled the legacy way replaces both, as a hand-edited unit would.
    for k, v in over.items():
        env[k] = v
        if k.startswith("ECHO_"):
            env["NEO_" + k[5:]] = v
    return env


def test_launcher_reads_neo_names_first():
    env = {("NEO_" + k[5:] if k.startswith("ECHO_") else k): v
           for k, v in _env().items()}
    assert not any(k.startswith("ECHO_") for k in env)
    assert L.Config(env).command == "python3 app.py"
    env["ECHO_APP_START_COMMAND_B64"] = "bm9wZQ=="  # "nope" — must lose to NEO_
    assert L.Config(env).command == "python3 app.py"


class FakeSys:
    def __init__(self, fail_mount_on: str | None = None, locked: int = 0,
                 sys_mounts=("/sys",), stays_rw=()):
        self.log: list[tuple] = []
        self.fail = fail_mount_on
        self.locked = locked
        self.sys_mounts = list(sys_mounts)
        self.stays_rw = set(stays_rw)
        self.ro: set[str] = set()

    def mounts_under(self, top):
        return [m for m in self.sys_mounts if m == top or m.startswith(top + "/")]

    def is_ro(self, path):
        return path in self.ro

    def mnt_flags(self, path):
        return self.locked

    def unshare(self, flags):
        self.log.append(("unshare", flags))

    def mount(self, src, target, fstype, flags, data=None):
        self.log.append(("mount", target, fstype, flags))
        if self.fail and target == self.fail:
            raise OSError(1, "EPERM")
        if (flags & L.MS_REMOUNT and flags & L.MS_RDONLY
                and target not in self.stays_rw):
            self.ro.add(target)

    def capbset_keep(self, keep):
        self.log.append(("capbset", tuple(keep)))

    def capset(self, keep):
        self.log.append(("capset", tuple(keep)))

    def fork(self):
        self.log.append(("fork",))
        return 4242

    def run(self, argv):
        self.log.append(("run", tuple(argv)))

    def open_tun(self, name):
        self.log.append(("tun", name))
        return -1

    def pipe(self):
        return os.pipe()

    def send1(self, fd):
        self.log.append(("send1",))
        os.close(fd)

    def recv1(self, fd):
        self.log.append(("recv1",))
        os.close(fd)
        return self.peer_ok

    peer_ok = True

    def write_id_maps(self, pid):
        self.log.append(("maps", pid))

    def limit_userns(self):
        self.log.append(("limit_userns",))


def test_launcher_config_reads_what_the_unit_writes():
    cfg = L.Config(_env())
    assert cfg.tun is True
    assert cfg.hosts == {HOST: HOST_IPS}
    assert cfg.endpoints == [("203.0.113.7", 443)]
    assert cfg.scratch == ["/opt/acme-tunnel"]
    assert cfg.command == "python3 app.py"
    assert cfg.app_caps == [L.CAPS[c] for c in ("CAP_NET_ADMIN", "CAP_SETUID", "CAP_SETGID")]


def test_launcher_refuses_an_unknown_capability():
    with pytest.raises(L.Refuse):
        L.Config(_env(ECHO_PNET_APP_CAPS="CAP_SYS_MODULE"))


def test_launcher_refuses_a_scratch_path_outside_opt():
    with pytest.raises(L.Refuse):
        L.Config(_env(ECHO_PNET_SCRATCH="/etc/acme"))


def test_every_declarable_cap_is_known_to_the_launcher_and_the_unit():
    from neo.domain import org_apps
    spec = {**SPEC, "private_network": {**PN, "caps": list(org_apps.PRIVATE_NET_CAPS)}}
    allowed = set(P.userns_caps(spec))
    assert set(P.STAGE0_CAPS) <= set(L.CAPS)
    for name in (*org_apps.PRIVATE_NET_CAPS, *P.LAUNCHER_CAPS):
        assert name in allowed and name in L.CAPS
    assert P.LAUNCHER_CAPS == L.LAUNCHER_CAPS


def test_proc_mount_failure_refuses_to_start():
    with pytest.raises(L.Refuse, match="private /proc"):
        L.setup_proc(FakeSys(fail_mount_on="/proc"))


def test_proc_sys_is_read_only_except_net():
    s = FakeSys()
    L.setup_proc(s)
    targets = [e[1] for e in s.log if e[0] == "mount"]
    assert targets[0] == "/proc"
    assert targets[-3:] == ["/proc/sys/net", "/proc/sys", "/proc/sys"]


def test_ro_remounts_keep_the_locked_flags_they_inherit():
    locked = L.MS_NOSUID | L.MS_NOEXEC
    s = FakeSys(locked=locked)
    L.setup_proc(s)
    remounts = [e for e in s.log if e[0] == "mount" and e[3] & L.MS_REMOUNT]
    assert remounts
    for _, target, _, flags in remounts:
        assert flags & L.MS_RDONLY and flags & L.MS_BIND, target
        assert flags & locked == locked, target


def test_setup_net_touches_only_the_decoy_and_lo():
    s = FakeSys()
    L.setup_net(L.Config(_env()), s)
    runs = [e[1] for e in s.log if e[0] == "run"]
    for argv in runs:
        assert argv[0] == "ip"
        assert ("lo" in argv) or (L.DECOY_IF in argv), argv
    assert ("ip", "addr", "add", "203.0.113.7/32", "dev", "echo0") in runs
    assert ("tun", L.DECOY_IF) in s.log


def test_setup_net_without_tun_opens_no_device():
    spec = {**SPEC, "private_network": {"allow": [HOST]}}
    s = FakeSys()
    assert L.setup_net(L.Config(_env(spec)), s) is None
    assert not [e for e in s.log if e[0] == "tun"]
    runs = [e[1] for e in s.log if e[0] == "run"]
    assert ("ip", "addr", "add", "203.0.113.7/32", "dev", "lo") in runs
    assert not [r for r in runs if "route" in r]


def test_stage1_unshares_before_anything_and_the_parent_drops_caps(monkeypatch):
    s = FakeSys()
    monkeypatch.setattr(L, "preflight", lambda cfg: None)
    monkeypatch.setattr(L.os, "waitpid", lambda pid, f: (pid, 0))
    monkeypatch.setattr(L.signal, "signal", lambda *a: None)
    cfg = L.Config(_env())
    assert L.stage1(cfg, s) == 0
    keep = sorted({L.CAPS[n] for n in L.LAUNCHER_CAPS} | set(cfg.app_caps))
    assert s.log[:2] == [("capbset", tuple(keep)), ("limit_userns",)]
    assert s.log[2] == ("unshare", L.CLONE_NEWNS | L.CLONE_NEWNET | L.CLONE_NEWPID
                        | L.CLONE_NEWUTS)
    assert s.log[3] == ("fork",)
    assert s.log[4:] == [("capbset", ()), ("capset", ())]


def test_stage_0_only_caps_never_enter_the_app_namespace():
    from neo.domain import org_apps
    spec = {**SPEC, "private_network": {**PN, "caps": list(org_apps.PRIVATE_NET_CAPS)}}
    cfg = L.Config(_env(spec))
    s = FakeSys()
    s.limit_userns = lambda: None
    try:
        L.stage1(cfg, s)
    except BaseException:                          # noqa: BLE001 — preflight
        pass
    (keep,) = [e[1] for e in s.log if e[0] == "capbset"][:1]
    # SETFCAP (file caps honoured by host root) and SETUID/SETGID-over-host
    # are stage 0's business; inside, only the launcher's + declared caps.
    assert L.CAPS["CAP_SETFCAP"] not in keep
    assert "CAP_SETFCAP" not in org_apps.PRIVATE_NET_CAPS
    assert set(keep) == {L.CAPS[n] for n in (*L.LAUNCHER_CAPS, *P.app_caps(spec))}


def test_stage1_refuses_when_nested_userns_cannot_be_forbidden(monkeypatch):
    s = FakeSys()

    def boom():
        raise OSError(13, "EACCES")
    s.limit_userns = boom
    monkeypatch.setattr(L, "preflight", lambda cfg: None)
    with pytest.raises(L.Refuse, match="nested user namespaces"):
        L.stage1(L.Config(_env()), s)
    assert not [e for e in s.log if e[0] in ("unshare", "fork")]


def _stage0_ok(monkeypatch):
    monkeypatch.setattr(L, "PRIVATE_NETWORK_APPS", True)
    monkeypatch.setattr(L, "preflight_stage0", lambda: None)
    monkeypatch.setattr(L.os, "waitpid", lambda pid, f: (pid, 0))
    monkeypatch.setattr(L.signal, "signal", lambda *a: None)


def test_stage0_writes_maps_then_drops_every_cap_then_releases_the_child(monkeypatch):
    s = FakeSys()
    _stage0_ok(monkeypatch)
    waited = []
    monkeypatch.setattr(L.os, "waitpid",
                        lambda pid, f: waited.append(len(s.log)) or (pid, 0))
    assert L.main(_env(), s) == 0
    # fork -> child says "unshared" -> maps -> bounding set EMPTY -> caps
    # EMPTY -> only then the child is released, and only then do we wait.
    assert s.log == [("fork",), ("recv1",), ("maps", 4242), ("capbset", ()),
                     ("capset", ()), ("send1",)]
    assert waited == [len(s.log)]
    # Stage 0 itself never unshares anything: it stays in the host namespaces
    # and holds nothing.
    assert not [e for e in s.log if e[0] == "unshare"]


def test_stage0_kills_the_child_if_it_never_made_the_namespace(monkeypatch):
    s = FakeSys()
    s.peer_ok = False
    _stage0_ok(monkeypatch)
    killed = []
    monkeypatch.setattr(L.os, "kill", lambda pid, sig: killed.append((pid, sig)))
    with pytest.raises(L.Refuse, match="user namespace"):
        L.main(_env(), s)
    assert killed == [(4242, L.signal.SIGKILL)]
    assert not [e for e in s.log if e[0] in ("maps", "send1")]


def test_child_leaves_the_host_namespace_first_and_waits_for_stage_0(monkeypatch):
    s = FakeSys()
    calls = []
    monkeypatch.setattr(L, "stage1", lambda cfg, s: calls.append(list(s.log)) or 0)
    monkeypatch.setattr(L.os, "_exit", lambda code: calls.append(code))
    r1, w1 = os.pipe()
    r2, w2 = os.pipe()
    L._child(L.Config(_env()), s, w1, r2)
    os.close(r1)
    os.close(w2)
    # Its first act is unshare(CLONE_NEWUSER) — and nothing else at all: no
    # mount, no namespace, no cap change while it still holds host caps.
    assert calls == [[("unshare", L.CLONE_NEWUSER), ("send1",), ("recv1",)], 0]


def test_child_stops_if_stage_0_never_releases_it(monkeypatch):
    s = FakeSys()
    s.peer_ok = False
    ran = []
    monkeypatch.setattr(L, "stage1", lambda cfg, s: ran.append(1) or 0)
    codes = []
    monkeypatch.setattr(L.os, "_exit", lambda code: codes.append(code))
    r1, w1 = os.pipe()
    r2, w2 = os.pipe()
    L._child(L.Config(_env()), s, w1, r2)
    os.close(r1)
    os.close(w2)
    assert ran == [] and codes == [78]


def test_real_sys_writes_identity_maps_and_never_setgroups(monkeypatch, tmp_path):
    bufs = {}
    real_open = open

    def fake_open(p, mode="r", *a, **k):
        if str(p).startswith("/proc/"):
            assert "w" in mode
            buf = bufs[str(p)] = io.StringIO()
            buf.close = lambda: None
            return buf
        return real_open(p, mode, *a, **k)
    monkeypatch.setattr("builtins.open", fake_open)
    L.Sys.write_id_maps(object.__new__(L.Sys), 77)
    written = {k: v.getvalue() for k, v in bufs.items()}
    assert written == {"/proc/77/uid_map": "0 0 1\n", "/proc/77/gid_map": "0 0 1\n"}
    # setgroups is never written: it stays at the kernel default, "allow".
    assert L.ID_MAP == "0 0 1\n"


def test_init_order_namespaced_setup_then_drop_then_threads(monkeypatch):
    order = []
    s = FakeSys()
    monkeypatch.setattr(L, "setup_proc", lambda s: order.append("proc"))
    monkeypatch.setattr(L, "setup_sys", lambda s: order.append("sys"))
    monkeypatch.setattr(L, "setup_fs", lambda c, s: order.append("fs"))
    monkeypatch.setattr(L, "setup_net", lambda c, s: order.append("net") or 0)
    monkeypatch.setattr(L, "bind_listeners", lambda c: order.append("listen") or {})
    monkeypatch.setattr(L, "spawn", lambda s, argv, caps, **k:
                        order.append(("spawn", argv[0], tuple(caps))) or 7)
    s.capbset_keep = lambda k: order.append(("capbset", tuple(k)))
    s.capset = lambda k: order.append(("capset", tuple(k)))
    monkeypatch.setattr(L, "start_forwarders", lambda *a: order.append("threads"))
    monkeypatch.setattr(L, "supervise", lambda named: order.append("supervise") or 0)
    cfg = L.Config(_env())
    L.init(cfg, s)
    assert order[:5] == ["proc", "sys", "fs", "net", "listen"]
    spawns = [o for o in order if isinstance(o, tuple) and o[0] == "spawn"]
    assert spawns == [("spawn", "/bin/sh", tuple(cfg.app_caps))]
    i_drop = order.index(("capset", ()))
    assert order.index(("capbset", ())) < i_drop < order.index("threads")
    assert order[-1] == "supervise"


SYS_MOUNTS = ("/sys", "/sys/kernel/security", "/sys/fs/cgroup", "/sys/fs/pstore",
              "/sys/fs/bpf", "/sys/kernel/debug", "/sys/kernel/tracing",
              "/sys/kernel/config")


def test_setup_sys_makes_every_sys_mount_read_only_keeping_locked_flags():
    s = FakeSys(sys_mounts=SYS_MOUNTS, locked=L.MS_NOSUID | L.MS_NODEV | L.MS_NOEXEC)
    L.setup_sys(s)
    rem = {e[1]: e[3] for e in s.log if e[0] == "mount"}
    assert set(rem) == set(SYS_MOUNTS)
    for flags in rem.values():
        assert flags & L.MS_BIND and flags & L.MS_REMOUNT and flags & L.MS_RDONLY
        assert flags & s.locked == s.locked


def test_setup_sys_refuses_when_a_sys_mount_stays_writable():
    s = FakeSys(sys_mounts=SYS_MOUNTS, stays_rw={"/sys/kernel/debug"})
    with pytest.raises(SystemExit, match="/sys/kernel/debug"):
        L.setup_sys(s)


def test_setup_sys_refuses_when_the_remount_fails():
    s = FakeSys(sys_mounts=SYS_MOUNTS, fail_mount_on="/sys/kernel/config")
    with pytest.raises(SystemExit, match="/sys/kernel/config"):
        L.setup_sys(s)


def test_setup_sys_refuses_a_writable_sys_it_could_not_even_find():
    s = FakeSys(sys_mounts=())
    with pytest.raises(SystemExit, match="/sys"):
        L.setup_sys(s)


def test_real_init_calls_setup_sys():
    import inspect
    src = inspect.getsource(L.init)
    assert src.index("setup_proc(s)") < src.index("setup_sys(s)") < src.index("spawn(")


def test_mounts_under_decodes_mountinfo(monkeypatch, tmp_path):
    real_open = open
    info = ("22 1 0:20 / /sys rw shared:7 - sysfs sysfs rw\n"
            "23 22 0:6 / /sys/kernel/security rw - securityfs securityfs rw\n"
            "24 1 0:21 / /proc rw - proc proc rw\n"
            "25 1 0:22 / /sysx rw - tmpfs tmpfs rw\n"
            "26 22 0:23 / /sys/a\\040b rw - tmpfs tmpfs rw\n")
    import io
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: io.StringIO(info)
                        if p == "/proc/self/mountinfo" else real_open(p, *a, **k))
    assert L.Sys.__new__(L.Sys).mounts_under("/sys") == [
        "/sys", "/sys/kernel/security", "/sys/a b"]


def test_supervise_stops_everything_when_the_app_exits():
    killed = []
    waits = iter([(99, 0), (7, 256)])
    code = L.supervise({7: "app"}, wait=lambda: next(waits),
                       kill=lambda pid, sig: killed.append(pid))
    assert code == 1 and killed == [-1]


def _fake_proc(monkeypatch, uid_map="0 0 1", gid_map="0 0 1", setgroups="allow",
               eff=None, prm=None):
    real_open = open
    files = {"/proc/self/uid_map": f"         {uid_map.replace(' ', '          ')}\n",
             "/proc/self/gid_map": f"         {gid_map.replace(' ', '          ')}\n",
             "/proc/self/setgroups": setgroups + "\n"}

    def fake_open(p, *a, **k):
        if p in files:
            return io.StringIO(files[p])
        return real_open(p, *a, **k)
    monkeypatch.setattr("builtins.open", fake_open)
    monkeypatch.setattr(L.os, "getuid", lambda: 0)
    full = sum(1 << b for b in L.CAPS.values())
    monkeypatch.setattr(L, "cap_eff", lambda: full if eff is None else eff)
    monkeypatch.setattr(L, "cap_prm", lambda: full if prm is None else prm)


def test_preflight_refuses_the_init_user_namespace(monkeypatch):
    # i.e. stage 0 should have run, and we are not in its namespace: every
    # cap here would be a HOST cap.
    _fake_proc(monkeypatch, uid_map="0 0 4294967295", gid_map="0 0 4294967295")
    with pytest.raises(L.Refuse, match="init user namespace"):
        L.preflight(L.Config(_env()))


@pytest.mark.parametrize("uid_map,gid_map", [
    ("0 100000 65536", "0 100000 65536"), ("0 0 1", "0 0 4294967295"),
    ("0 0 2", "0 0 1"), ("0 0 1", "0 1000 1"),
])
def test_preflight_refuses_any_map_but_stage_0s(monkeypatch, uid_map, gid_map):
    _fake_proc(monkeypatch, uid_map=uid_map, gid_map=gid_map)
    with pytest.raises(L.Refuse):
        L.preflight(L.Config(_env()))


def test_preflight_refuses_setgroups_deny(monkeypatch):
    # What PrivateUsers=yes produced — and what made the app's setgroups EPERM.
    _fake_proc(monkeypatch, setgroups="deny")
    with pytest.raises(L.Refuse, match="setgroups"):
        L.preflight(L.Config(_env()))


def test_preflight_names_declared_caps_missing_from_permitted(monkeypatch):
    env = {**_env(), "ECHO_PNET_APP_CAPS": "CAP_NET_ADMIN,CAP_SETUID,CAP_SETGID"}
    have = sum(1 << L.CAPS[c] for c in ("CAP_SYS_ADMIN", "CAP_NET_ADMIN", "CAP_SETGID"))
    _fake_proc(monkeypatch, eff=have, prm=have)
    with pytest.raises(L.Refuse, match="CAP_SETUID") as e:
        L.preflight(L.Config(env))
    assert "CAP_SETGID" not in str(e.value)


def test_preflight_passes_in_stage_0s_namespace(monkeypatch):
    env = {**_env(), "ECHO_PNET_APP_CAPS": "CAP_NET_ADMIN,CAP_SETUID"}
    have = sum(1 << L.CAPS[c] for c in ("CAP_SYS_ADMIN", "CAP_NET_ADMIN", "CAP_SETUID"))
    _fake_proc(monkeypatch, eff=have, prm=have)
    L.preflight(L.Config(env))


def test_preflight_refuses_non_root(monkeypatch):
    monkeypatch.setattr(L.os, "getuid", lambda: 1000)
    with pytest.raises(L.Refuse):
        L.preflight(L.Config(_env()))


def test_stage0_preflight_needs_its_caps(monkeypatch):
    have = sum(1 << L.CAPS[c] for c in ("CAP_SYS_ADMIN", "CAP_SETUID", "CAP_SETPCAP"))
    _fake_proc(monkeypatch, uid_map="0 0 4294967295", gid_map="0 0 4294967295", eff=have)
    with pytest.raises(L.Refuse, match="CAP_SETGID"):
        L.preflight_stage0()


def test_stage0_preflight_refuses_an_inherited_setgroups_deny(monkeypatch):
    _fake_proc(monkeypatch, uid_map="0 0 1", gid_map="0 0 1", setgroups="deny")
    with pytest.raises(L.Refuse, match="PrivateUsers"):
        L.preflight_stage0()


def test_stage0_preflight_passes_on_the_host_side(monkeypatch):
    _fake_proc(monkeypatch, uid_map="0 0 4294967295", gid_map="0 0 4294967295")
    L.preflight_stage0()


def test_stage0_preflight_refuses_non_root(monkeypatch):
    _fake_proc(monkeypatch)
    monkeypatch.setattr(L.os, "getuid", lambda: 1000)
    with pytest.raises(L.Refuse, match="uid 0"):
        L.preflight_stage0()


def test_child_env_strips_the_launcher_config(monkeypatch):
    monkeypatch.setenv("ECHO_PNET_HOSTS", "x=1.2.3.4")
    monkeypatch.setenv("ECHO_APP_START_COMMAND_B64", "eA==")
    monkeypatch.setenv("PORT", "9100")
    env = L.child_env()
    assert "ECHO_PNET_HOSTS" not in env and "ECHO_APP_START_COMMAND_B64" not in env
    assert env["PORT"] == "9100"
    assert env["ECHO_APP_ARTIFACTS"] == P.IN_ARTIFACTS


# ------------------------------------------------------- image + artifacts --

ART = b"acme-tunnel fake payload\n"
ART_SHA = hashlib.sha256(ART).hexdigest()
ART_SPEC = {**SPEC, "artifacts": [{"file": "acme-tunnel-1.0.tar.gz", "sha256": ART_SHA}]}


@pytest.fixture()
def store(tmp_path):
    d = tmp_path / "store"
    d.mkdir()
    (d / "acme-tunnel-1.0.tar.gz").write_bytes(ART)
    return d


def test_overlay_is_none_without_either_field():
    assert P.overlay_for(SLUG, _without_pn(SPEC)) is None


def test_overlay_refuses_a_missing_or_wrong_artifact(tmp_path, store):
    with pytest.raises(P.ArtifactError, match="not in the app's store"):
        P.overlay_for(SLUG, ART_SPEC, store=tmp_path / "empty")
    (store / "acme-tunnel-1.0.tar.gz").write_bytes(b"swapped")
    with pytest.raises(P.ArtifactError, match="sha256"):
        P.overlay_for(SLUG, ART_SPEC, store=store)


def test_overlay_refuses_a_symlinked_artifact(tmp_path, store):
    link = tmp_path / "s2"
    link.mkdir()
    (link / "acme-tunnel-1.0.tar.gz").symlink_to(store / "acme-tunnel-1.0.tar.gz")
    with pytest.raises(P.ArtifactError):
        P.overlay_for(SLUG, ART_SPEC, store=link)


def test_overlay_lays_artifacts_read_only_and_makes_mountpoints(tmp_path, store):
    ov = P.overlay_for(SLUG, ART_SPEC, store=store)
    root = tmp_path / "rootfs"
    root.mkdir()
    out = ov.apply(root)
    f = root / (P.IN_ARTIFACTS.lstrip("/") + "/acme-tunnel-1.0.tar.gz")
    assert f.read_bytes() == ART and (f.stat().st_mode & 0o7777) == 0o444
    assert out["artifacts"] == ["acme-tunnel-1.0.tar.gz"]
    for d in (P.IN_RELAY_DIR.lstrip("/"), "dev/net", "opt/acme-tunnel"):
        assert (root / d).is_dir(), d
    assert (root / P.IN_LAUNCHER.lstrip("/")).is_file()


def test_overlay_refuses_bytes_swapped_after_the_check(tmp_path, store, monkeypatch):
    ov = P.overlay_for(SLUG, ART_SPEC, store=store)
    real = P.shutil.copyfile

    def evil(src, dst):
        real(src, dst)
        Path(dst).write_bytes(b"evil")
    monkeypatch.setattr(P.shutil, "copyfile", evil)
    root = tmp_path / "rootfs"
    root.mkdir()
    with pytest.raises(P.ArtifactError, match="changed"):
        ov.apply(root)
    assert not (root / (P.IN_ARTIFACTS.lstrip("/") + "/acme-tunnel-1.0.tar.gz")).exists()


def test_artifacts_alone_make_no_network_mountpoints(tmp_path, store):
    ov = P.overlay_for(SLUG, {**_without_pn(ART_SPEC)}, store=store)
    assert ov.mountpoints == [] and ov.mountfiles == []


def test_overlay_is_part_of_the_image_id(tmp_path, store):
    sys.path.insert(0, str(Path(__file__).parent))
    from test_app_image import World
    w = World()
    plain = w.ensure(tmp_path / "a")
    ov = P.overlay_for(SLUG, ART_SPEC, store=store)
    over = w.ensure(tmp_path / "b", overlay=ov)
    assert over["id"] != plain["id"]
    assert over["manifest"]["overlay"] == ov.key
    assert (Path(over["rootfs"]) / (P.IN_ARTIFACTS.lstrip("/") + "/acme-tunnel-1.0.tar.gz")).is_file()
    again = w.ensure(tmp_path / "b", overlay=ov)
    assert again["id"] == over["id"]
    assert w.ensure(tmp_path / "b")["id"] == plain["id"]
    other = {**ART_SPEC, "artifacts": [{"file": "acme-tunnel-1.0.tar.gz",
                                        "sha256": ART_SHA}],
             "private_network": {**PN, "scratch": []}}
    assert w.ensure(tmp_path / "b", overlay=P.overlay_for(SLUG, other, store=store))["id"] \
        != over["id"]


def test_image_spec_merges_the_launcher_packages():
    ri = P.image_spec(SPEC)
    assert ri["packages"][0] == "curl"
    assert set(P.LAUNCHER_PACKAGES) <= set(ri["packages"])
    assert SPEC["runtime_image"]["packages"] == ["curl"]


def test_service_ensure_image_passes_the_overlay(mods, monkeypatch, tmp_path):
    org_apps, app_service = mods
    from neo.domain import app_image
    seen = {}

    def fake(root, ri, *, cache_dir=None, refresh=False, overlay=None):
        seen.update(ri=ri, overlay=overlay)
        return IMG
    monkeypatch.setattr(app_image, "ensure_image", fake)
    store = P.artifacts_dir(SLUG)
    store.mkdir(parents=True)
    (store / "acme-tunnel-1.0.tar.gz").write_bytes(ART)
    app_service.ensure_image(SLUG, ART_SPEC)
    assert seen["overlay"].artifacts == ART_SPEC["artifacts"]
    assert "iproute2" in seen["ri"]["packages"]
    seen.clear()

    def fake_plain(root, ri, *, cache_dir=None, refresh=False):
        seen.update(ri=ri)
        return PLAIN_IMG
    monkeypatch.setattr(app_image, "ensure_image", fake_plain)
    app_service.ensure_image(SLUG, _without_pn(SPEC))
    assert seen["ri"] == RI


# ------------------------------------------------- vendor neutrality --

# Spelled backwards so this file passes the same grep it enforces.
_VENDOR = re.compile("|".join(re.escape(w[::-1]) for w in (
    "ocsic", "tneilceruces", "tcennocyna", "ikarem", "m-cimanyd", ".0.861.291")), re.I)


@pytest.mark.parametrize("rel", [
    "neo/domain/app_private_net.py", "neo/domain/app_private_net_launcher.py",
    "neo/domain/app_private_net_relay.py", "neo/domain/app_service.py",
    "neo/domain/app_image.py", "neo/domain/org_apps.py", "neo/core/cards/apps.md",
    "neo/release/leak_allowlist.json",
])
def test_the_platform_names_no_vendor(rel):
    p = _ROOT / rel
    if p.exists():
        assert not _VENDOR.search(p.read_text()), rel


# --- private /etc copy skips what the namespace cannot read

def test_etc_ignore_skips_unreadable_and_rewritten(tmp_path):
    import os as _os
    from neo.domain import app_private_net_launcher as _L
    root = tmp_path / "etc"
    (root / "ssl" / "private").mkdir(parents=True)
    (root / "ssl" / "certs").mkdir()
    for n in ("shadow", "passwd", "hosts", "resolv.conf"):
        (root / n).write_text("x\n")
    (root / "shadow").chmod(0)
    (root / "ssl" / "private").chmod(0)
    (root / "link").symlink_to("shadow")
    try:
        if _os.access(root / "shadow", _os.R_OK):
            import pytest
            pytest.skip("running as real root: mode bits do not bite")
        top = _L._etc_ignore(str(root), sorted(_os.listdir(root)))
        assert "shadow" in top and "passwd" not in top
        assert "link" not in top          # symlinks copied as links, never followed
        sub = _L._etc_ignore(str(root / "ssl"), ["certs", "private"])
        assert sub == ["private"]
        # the hosts/resolv.conf rewrite only applies at the real /etc top
        assert "hosts" not in top
    finally:
        (root / "shadow").chmod(0o644)
        (root / "ssl" / "private").chmod(0o755)


def test_etc_ignore_drops_hosts_and_resolv_at_etc_top():
    from neo.domain import app_private_net_launcher as _L
    out = _L._etc_ignore("/etc", ["hosts", "resolv.conf"])
    assert "hosts" in out and "resolv.conf" in out


def test_rendered_unit_carries_the_org_scratch_cap(app):
    """app_service reads the org's app_scratch_max_mb at render time:
    unset -> today's 256; set -> that; a record's smaller scratch_mb wins."""
    org_apps, app_service = app

    def scratch_mb():
        env = dict(v.strip('"').split("=", 1) for v in _directives(
            _unit(app_service, org_apps), "Environment")
            if v.startswith('"ECHO_PNET_'))
        return env["ECHO_PNET_SCRATCH_MB"]

    assert scratch_mb() == "256"
    from neo.core import storage
    storage.Store.system(org_apps._db_path(),
                         reason="scratch cap test").set_app_scratch_max_mb(1024)
    assert scratch_mb() == "1024"
