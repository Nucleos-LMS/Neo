"""Settings > Updates live status: install progress steps written
by the updater, the security-update result, and restart completion inferred
from the real boot time. Same fakes as test_neo_update (no root, no network)."""
from __future__ import annotations

import importlib.util
import json
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("test_neo_update_base",
                                               Path(__file__).with_name("test_neo_update.py"))
base = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(base)
nu = base.nu
env = base.env  # the fixture


class RecordingStatus(nu.Status):
    """Status that keeps every progress snapshot it writes."""

    seen: list

    def write(self, **fields):
        st = super().write(**fields)
        if "progress" in fields:
            self.seen.append(dict(fields["progress"]))
        return st


def _recording(env):
    rs = RecordingStatus(env.L)
    rs.seen = []
    env.up.status = rs
    return rs


def test_successful_update_records_every_step_in_order(env):
    base.first(env)
    rs = _recording(env)
    tar, sig = env.build("2026.11.10.1")
    res = env.up.install_artifact(tar, sig, venvs=True)
    assert res["ok"]
    raw = [p["step"] for p in rs.seen if p.get("active") and p.get("step")]
    steps = [k for i, k in enumerate(raw) if i == 0 or raw[i - 1] != k]
    assert steps == ["verifying", "unpacking", "venvs", "draining", "stopping", "snapshot",
                     "migrating", "flipping", "restarting", "health"]
    idx = [p["index"] for p in rs.seen if p.get("active") and p.get("step")]
    assert idx == sorted(idx) and len(set(idx)) == len(steps)
    flip = next(p for p in rs.seen if p.get("step") == "flipping")
    assert flip["label"] == "Switching to 2026.11.10.1" and flip["total"] == 12
    assert flip["step_started_at"].endswith("Z") and flip["started_at"].endswith("Z")
    done = nu.Status(env.L).read()["progress"]
    assert done["active"] is False and done["result"] == "success" and done["ok"] is True
    assert done["from_version"] == "2026.11.09.1" and done["to_version"] == "2026.11.10.1"
    assert done["finished_at"].endswith("Z") and isinstance(done["duration_s"], int)
    assert "failed_step" not in done


def test_status_schema_stays_additive(env):
    base.first(env)
    tar, sig = env.build("2026.11.10.1")
    env.up.install_artifact(tar, sig, venvs=False)
    st = nu.Status(env.L).read()
    # every key old readers use is still there with its old meaning
    assert st["state"] == "idle" and st["current_version"] == "2026.11.10.1"
    assert st["last_result"]["ok"] is True and st["last_result"]["version"] == "2026.11.10.1"
    assert st["history"][0]["result"] == "success"


def test_rollback_records_failed_step_reason_and_target(env):
    base.first(env)
    tar, sig = env.build("2026.11.10.1", broken=True)
    res = env.up.install_artifact(tar, sig, venvs=False)
    assert res["rolled_back"]
    p = nu.Status(env.L).read()["progress"]
    assert p["active"] is False and p["result"] == "rolled_back" and p["ok"] is False
    assert p["failed_step"] == "health" and p["failed_label"] == "Health check"
    assert p["reason"] == "broken release" and p["rolled_back_to"] == "2026.11.09.1"


def test_failure_before_any_change_is_recorded_as_failed(env):
    base.first(env)
    other = base.ed25519.Ed25519PrivateKey.generate()
    tar, sig = env.build("2026.11.10.1", sign_with=other)
    with pytest.raises(nu.UpdateError):
        env.up.install_artifact(tar, sig, venvs=False)
    p = nu.Status(env.L).read()["progress"]
    assert p["result"] == "failed" and p["failed_step"] == "verifying"
    assert "signature" in p["reason"] and "\n" not in p["reason"]


def test_localmods_adds_a_step_and_pause_is_recorded(env):
    base.first(env)
    env.setting("allow_neo_mods", True)
    env.ops.localmods = {"ok": False, "mods": [{"name": "m1", "state": "conflict"}]}
    tar, sig = env.build("2026.11.10.1")
    with pytest.raises(nu.Paused):
        env.up.install_artifact(tar, sig, venvs=False)
    p = nu.Status(env.L).read()["progress"]
    assert p["total"] == 13 and "localmods" in p["steps"]
    assert p["result"] == "paused" and p["failed_step"] == "localmods"


def test_busy_updater_does_not_touch_the_running_install(env):
    base.first(env)
    st = nu.Status(env.L)
    st.begin_install(from_version="2026.11.09.1", to_version="X")
    st.state("stopping")
    before = st.read()["progress"]
    import fcntl, os
    fd = os.open(env.L.lock_file, os.O_CREAT | os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        tar, sig = env.build("2026.11.10.1")
        with pytest.raises(nu.Busy):
            env.up.install_artifact(tar, sig, venvs=False)
    finally:
        os.close(fd)
    assert st.read()["progress"] == before


def test_feed_run_keeps_its_clock_when_the_install_reopens_the_record(env):
    """run_feed_update opens the record at "checking"; install_artifact's
    begin_install must keep that start time and step, only filling gaps."""
    st = nu.Status(env.L)
    t0 = nu.now_iso()
    st.begin_install(from_version="a", started_at=t0)
    st.state("downloading")
    p = st.begin_install(from_version="a", to_version="b", started_at="2099-01-01T00:00:00Z")
    assert p["started_at"] == t0 and p["step"] == "downloading" and p["to_version"] == "b"
    assert st.read()["progress"]["started_at"] == t0


def test_stale_active_progress_is_replaced(env, monkeypatch):
    st = nu.Status(env.L)
    st.write(progress={"active": True, "started_at": "2020-01-01T00:00:00Z", "step": "stopping"})
    assert st.install_active() is False
    p = st.begin_install(from_version="a", to_version="b")
    assert p["step"] is None and p["started_at"] != "2020-01-01T00:00:00Z"


def test_state_outside_an_install_writes_no_progress(env):
    st = nu.Status(env.L)
    st.state("checking")
    st.state("idle")
    assert "progress" not in st.read()


def test_os_security_records_count_duration_and_reason(env):
    class R:
        def __init__(self, rc, out=""):
            self.returncode, self.stdout, self.stderr = rc, out, ""

    def ok_run(cmd, **k):
        return R(0, "Packages that will be upgraded: nginx openssl\n" if cmd[0] == "unattended-upgrade" else "")

    res = nu.apply_os_security(env.L, "a@b", run=ok_run)
    sec = nu.Status(env.L).read()["os_security"]
    assert sec["state"] == "done" and sec["package_count"] == 2 and res["installed"] == ["nginx", "openssl"]
    assert isinstance(sec["duration_s"], int) and sec["started_at"] and sec["finished_at"]

    nu.apply_os_security(env.L, "a@b", run=lambda cmd, **k: R(100))
    sec = nu.Status(env.L).read()["os_security"]
    assert sec["state"] == "failed" and sec["reason"].startswith("apt-get update -qq exited 100")


def test_epoch_and_one_line_helpers():
    assert nu._epoch("2026-11-20T22:18:00Z") == nu._epoch(1795213080)
    assert nu._epoch("nope") is None and nu._epoch(None) is None
    assert nu.one_line("a\nb") == "a" and nu.one_line("x" * 300).endswith("…")
    assert nu.step_label("flipping", None) == "Switching to the new version"


# ---------------------------------------------------------------------------
# route: restart completion inferred from the boot time
# ---------------------------------------------------------------------------

from neo.web.routes import neo_updates as r_upd  # noqa: E402

AT = "2026-11-20T22:18:00Z"
AT_E = r_upd._epoch(AT)


def test_reboot_marked_done_when_the_server_booted_after_the_request():
    v = r_upd.reboot_view({"state": "rebooting", "by": "n@x", "at": AT},
                          boot_at=AT_E + 20, now=AT_E + 600, web_started_at=AT_E + 48)
    assert v["state"] == "done" and v["ok"] is True and v["inferred"] is True
    assert v["offline_s"] == 48 and v["back_online_at"] == "2026-11-20T22:18:48Z"
    assert v["by"] == "n@x" and v["at"] == AT  # original keys kept


def test_reboot_offline_time_ignores_a_later_web_restart():
    v = r_upd.reboot_view({"state": "rebooting", "at": AT},
                          boot_at=AT_E + 30, now=AT_E + 9000, web_started_at=AT_E + 5000)
    assert v["offline_s"] == 30


def test_reboot_still_in_progress_and_gives_up_after_15_min():
    rb = {"state": "rebooting", "at": AT}
    assert r_upd.reboot_view(rb, boot_at=AT_E - 3600, now=AT_E + 60)["state"] == "rebooting"
    v = r_upd.reboot_view(rb, boot_at=AT_E - 3600, now=AT_E + 16 * 60)
    assert v["state"] == "failed" and "did not restart" in v["error"]


def test_reboot_other_states_pass_through():
    rb = {"state": "refused", "at": AT, "error": "refused: too soon"}
    assert r_upd.reboot_view(rb, boot_at=AT_E + 99, now=AT_E + 100) == rb
    assert r_upd.reboot_view(None, boot_at=1, now=2) is None
    assert r_upd.reboot_view({"state": "rebooting", "at": AT}, boot_at=None, now=AT_E)["state"] == "rebooting"


def test_boot_time_reads_proc_uptime():
    b = r_upd._boot_time(1000.0)
    up = float(Path("/proc/uptime").read_text().split()[0])
    assert b is not None and abs((1000.0 - b) - up) < 5
