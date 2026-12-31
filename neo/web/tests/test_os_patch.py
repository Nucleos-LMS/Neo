"""OS security-patch status, alert and "apply now".

No apt, no systemctl, no root: the probe takes a fake runner and tmp paths;
the updater's apply step takes a fake ``run``.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
from pathlib import Path

from neo.core import os_patch

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("neo_update_osp", ROOT / "neo" / "install" / "neo_update.py")
nu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nu)

SIM = """\
NOTE: This is only a simulation!
Inst nginx-common [1.24.0-2ubuntu7.19] (1.24.0-2ubuntu7.20 Ubuntu:24.04/noble-updates, Ubuntu:24.04/noble-security [all])
Inst nginx [1.24.0-2ubuntu7.19] (1.24.0-2ubuntu7.20 Ubuntu:24.04/noble-updates, Ubuntu:24.04/noble-security [amd64])
Inst htop [3.3.0-4] (3.3.0-4build1 Ubuntu:24.04/noble-updates [amd64])
Conf nginx (1.24.0-2ubuntu7.20 Ubuntu:24.04/noble-updates [amd64])
"""
CFG_ON = 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "1";\n'
CFG_OFF = 'APT::Periodic::Update-Package-Lists "1";\nAPT::Periodic::Unattended-Upgrade "0";\n'
DAY = 86400.0


def _runner(sim=SIM, cfg=CFG_ON, timer="enabled", result="success"):
    def run(cmd, timeout=0, **_):
        out = ""
        if cmd[0] == "apt-get":
            out = sim
        elif cmd[0] == "apt-config":
            out = cfg
        elif cmd[:2] == ["systemctl", "show"] and cmd[2].endswith(".timer"):
            out = f"UnitFileState={timer}\nActiveState=active\n"
        elif cmd[:2] == ["systemctl", "show"]:
            out = f"Result={result}\nExecMainStatus=0\n"
        return subprocess.CompletedProcess(cmd, 0, out, "")
    return run


def _probe(tmp_path, now, **kw):
    periodic = tmp_path / "periodic"
    periodic.mkdir(exist_ok=True)
    stamp = periodic / "unattended-upgrades-stamp"
    if not stamp.exists():
        stamp.touch()
        os.utime(stamp, (now - 3600, now - 3600))
    reboot = kw.pop("reboot_at", None)
    rf = tmp_path / "reboot-required"
    if reboot is not None:
        rf.write_text("*** System restart required ***\n")
        os.utime(rf, (reboot, reboot))
        (tmp_path / "reboot-required.pkgs").write_text("linux-image-6.8.0-149-generic\nlibc6\n")
    return os_patch.probe(run=_runner(**kw), now=now, periodic=periodic, reboot_file=rf,
                          reboot_pkgs=tmp_path / "reboot-required.pkgs",
                          pending_state=tmp_path / "pending.json")


def test_simulation_parse_flags_only_security_pockets():
    pkgs = os_patch.parse_simulated_upgrade(SIM)
    assert [(p["name"], p["security"]) for p in pkgs] == [
        ("nginx-common", True), ("nginx", True), ("htop", False)]


def test_fresh_pending_fix_is_reported_but_not_a_problem_yet(tmp_path):
    st = _probe(tmp_path, 1_800_000_000.0)
    assert st["security_pending"] == 2
    assert st["security_packages"] == ["nginx", "nginx-common"]
    assert st["auto_updates"]["on"] is True
    assert st["problems"] == []


def test_fix_pending_over_a_day_is_a_problem_and_first_seen_persists(tmp_path):
    t0 = 1_800_000_000.0
    _probe(tmp_path, t0)
    st = _probe(tmp_path, t0 + DAY + 60)
    assert st["security_pending_since"] == os_patch._iso(t0)
    assert [p["code"] for p in st["problems"]] == ["security_pending"]
    assert "nginx" in st["problems"][0]["text"]


def test_pending_clock_resets_once_patched(tmp_path):
    t0 = 1_800_000_000.0
    _probe(tmp_path, t0)
    st = _probe(tmp_path, t0 + 10, sim="")
    assert st["security_pending"] == 0 and st["security_pending_since"] is None
    st = _probe(tmp_path, t0 + 2 * DAY)  # a NEW fix starts a new clock
    assert st["security_pending_since"] == os_patch._iso(t0 + 2 * DAY)
    assert "security_pending" not in [p["code"] for p in st["problems"]]


def test_auto_updates_off_is_a_problem(tmp_path):
    st = _probe(tmp_path, 1_800_000_000.0, cfg=CFG_OFF)
    assert st["auto_updates"]["on"] is False
    assert "auto_updates_off" in [p["code"] for p in st["problems"]]
    st = _probe(tmp_path, 1_800_000_000.0, timer="disabled")
    assert "auto_updates_off" in [p["code"] for p in st["problems"]]


def test_failed_last_run_is_a_problem(tmp_path):
    st = _probe(tmp_path, 1_800_000_000.0, result="exit-code")
    assert "auto_updates_failed" in [p["code"] for p in st["problems"]]


def test_reboot_waiting_three_days_is_a_problem(tmp_path):
    now = 1_800_000_000.0
    st = _probe(tmp_path, now, sim="", reboot_at=now - DAY)
    assert st["reboot_required"] and st["problems"] == []
    st = _probe(tmp_path, now, sim="", reboot_at=now - 5 * DAY)
    assert st["reboot_packages"] == ["libc6", "linux-image-6.8.0-149-generic"]
    assert [p["code"] for p in st["problems"]] == ["reboot_required"]
    assert "5 days" in st["problems"][0]["text"]


def test_probe_never_raises_when_apt_breaks(tmp_path):
    def boom(cmd, timeout=0, **_):
        raise OSError("no apt")
    st = os_patch.probe(run=boom, now=1_800_000_000.0, periodic=tmp_path,
                        reboot_file=tmp_path / "rr", reboot_pkgs=tmp_path / "rp",
                        pending_state=tmp_path / "p.json")
    assert st["supported"] and st["security_pending"] is None and st["errors"]


# --- updater: apply now -------------------------------------------------------

def _layout(tmp_path):
    return nu.Layout(root=str(tmp_path / "opt"), data=str(tmp_path / "data"), etc=str(tmp_path / "etc"))


def test_apply_runs_update_then_unattended_upgrade_and_records(tmp_path):
    L = _layout(tmp_path)
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        out = "Packages that will be upgraded: nginx nginx-common\n" if cmd[0] == "unattended-upgrade" else ""
        return subprocess.CompletedProcess(cmd, 0, out, "")

    res = nu.apply_os_security(L, "avery@org7.example", run=run)
    assert calls == [["apt-get", "update", "-qq"], ["unattended-upgrade", "-v"]]
    assert res["ok"] and res["installed"] == ["nginx", "nginx-common"]
    st = json.loads(L.status_file.read_text())["os_security"]
    assert st["state"] == "done" and st["by"] == "avery@org7.example"


def test_apply_failure_is_recorded_and_stops(tmp_path):
    L = _layout(tmp_path)
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 100, "", "E: Could not get lock")

    res = nu.apply_os_security(L, run=run)
    assert not res["ok"] and "Could not get lock" in res["error"]
    assert len(calls) == 1  # never runs unattended-upgrade on stale lists
    assert json.loads(L.status_file.read_text())["os_security"]["state"] == "failed"


def test_request_file_with_os_security_action_runs_apply_not_a_neo_update(tmp_path, monkeypatch):
    L = _layout(tmp_path)
    for k, v in (("NEO_ROOT", L.root), ("NEO_DATA", L.data), ("NEO_ETC", L.etc)):
        monkeypatch.setenv(k, str(v))
    nu.request_os_security(L, "avery@org7.example")
    seen = {}
    monkeypatch.setattr(nu, "apply_os_security",
                        lambda layout, by="": seen.setdefault("by", by) and {"ok": True})
    monkeypatch.setattr(nu.Updater, "run_feed_update",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("feed update ran")))
    assert nu.main(["--from-request"]) == 0
    assert seen["by"] == "avery@org7.example"
    assert not L.request_file.exists()


# --- OS lane (git-checkout servers): os-security | reboot only ----------------

def _lane(tmp_path, monkeypatch, req):
    L = _layout(tmp_path)
    p = tmp_path / "data" / "os-lane" / "request.json"
    p.parent.mkdir(parents=True)
    monkeypatch.setenv("NEO_OS_LANE_REQUEST", str(p))
    if isinstance(req, dict):
        p.write_text(json.dumps(req))
    return L, p


def test_lane_reboot_runs_systemctl_reboot_and_records_who(tmp_path, monkeypatch):
    L, p = _lane(tmp_path, monkeypatch, {"action": "reboot", "by": "avery@org7.example"})
    calls = []
    res = nu.run_lane_request(L, run=lambda cmd, **kw: calls.append(cmd) or
                              subprocess.CompletedProcess(cmd, 0, "", ""), uptime=lambda: 5 * DAY)
    assert res["ok"] and calls == [["systemctl", "reboot"]]
    assert not p.exists()
    st = json.loads(L.status_file.read_text())["reboot"]
    assert st["state"] == "rebooting" and st["by"] == "avery@org7.example"


def test_lane_refuses_a_reboot_soon_after_boot(tmp_path, monkeypatch):
    L, _p = _lane(tmp_path, monkeypatch, {"action": "reboot", "by": "x@y.z"})
    calls = []
    res = nu.run_lane_request(L, run=lambda cmd, **kw: calls.append(cmd), uptime=lambda: 120.0)
    assert not res["ok"] and "refused" in res["error"] and calls == []
    assert json.loads(L.status_file.read_text())["reboot"]["state"] == "refused"


def test_lane_routes_os_security_to_apply(tmp_path, monkeypatch):
    L, _p = _lane(tmp_path, monkeypatch, {"action": "os-security", "by": "avery@org7.example"})
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    assert nu.run_lane_request(L, run=run, uptime=lambda: 5 * DAY)["ok"]
    assert calls == [["apt-get", "update", "-qq"], ["unattended-upgrade", "-v"]]


def test_lane_refuses_anything_else_including_a_neo_install(tmp_path, monkeypatch):
    for action in ("install", "", "reboot; rm -rf /", None):
        L, p = _lane(tmp_path / str(action), monkeypatch, {"action": action})
        calls = []
        res = nu.run_lane_request(L, run=lambda cmd, **kw: calls.append(cmd), uptime=lambda: 5 * DAY)
        assert not res["ok"] and "refused" in res["error"] and calls == []
        assert not p.exists()


def test_lane_never_follows_a_symlinked_request(tmp_path, monkeypatch):
    L, p = _lane(tmp_path, monkeypatch, None)
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps({"action": "reboot"}))
    os.symlink(target, p)
    calls = []
    res = nu.run_lane_request(L, run=lambda cmd, **kw: calls.append(cmd), uptime=lambda: 5 * DAY)
    assert not res["ok"] and calls == []
    assert target.exists() and not os.path.lexists(p)


def test_lane_ignores_an_oversized_request(tmp_path, monkeypatch):
    L, p = _lane(tmp_path, monkeypatch, None)
    p.write_text(json.dumps({"action": "reboot", "pad": "x" * 10000}))
    calls = []
    assert not nu.run_lane_request(L, run=lambda cmd, **kw: calls.append(cmd), uptime=lambda: 5 * DAY)["ok"]
    assert calls == []


def test_lane_mode_refuses_to_run_unprivileged(monkeypatch):
    monkeypatch.setattr(nu.os, "geteuid", lambda: 1000)
    assert nu.main(["--os-lane"]) == 2


def test_lane_units_run_a_root_owned_copy_not_the_repo():
    svc = (ROOT / "tools" / "neo-os-lane.service").read_text()
    assert "ExecStart=/usr/bin/python3 -I /usr/local/lib/neo-os-lane/neo_update.py --os-lane" in svc
    inst = (ROOT / "tools" / "os_lane_install.sh").read_text()
    assert "install -o root -g root -m 0755 \"$SRC\" /usr/local/lib/neo-os-lane/neo_update.py" in inst
    # echo's scoped sudo may rewrite echo-*.service; the root unit must not match
    assert not (ROOT / "tools" / "echo-os-lane.service").exists()


# --- web app: alert -----------------------------------------------------------

def test_watch_alerts_super_admins_with_a_daily_cooldown():
    from neo.web import app as webapp
    sent = []
    st = {"problems": [{"code": "reboot_required", "text": "Fixes wait on a reboot."}]}
    probs = webapp._os_patch_check(object(), status_fn=lambda: st,
                                   alert=lambda app, cause, text, cooldown: sent.append((cause, text, cooldown)))
    assert probs and sent[0][0] == "os_patch" and "reboot" in sent[0][1]
    assert sent[0][2] == 86400.0
    sent.clear()
    webapp._os_patch_check(object(), status_fn=lambda: {"problems": []}, alert=lambda *a, **k: sent.append(1))
    assert sent == []


def test_ops_alert_honours_a_custom_cooldown():
    from neo.web import app as webapp
    from types import SimpleNamespace
    app = SimpleNamespace(state=SimpleNamespace(store=None))
    webapp._ops_alert_last.pop("os_patch_t", None)
    n = []
    kw = dict(notify=lambda *a, **k: n.append(1), admins=["a@x"], cooldown=86400.0)
    assert webapp._ops_alert(app, "os_patch_t", "x", now=1000.0, **kw)
    assert not webapp._ops_alert(app, "os_patch_t", "x", now=1000.0 + 3600, **kw)
    assert webapp._ops_alert(app, "os_patch_t", "x", now=1000.0 + 86401, **kw)
    assert len(n) == 2
