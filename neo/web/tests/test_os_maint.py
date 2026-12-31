"""Scheduled OS security maintenance: one-time run inside 24h,
a daily slot, and auto-restart only when a fix needs it."""
from __future__ import annotations

import importlib.util
import json
import subprocess
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from neo.core import os_maint

ROOT = Path(__file__).resolve().parents[3]
_spec = importlib.util.spec_from_file_location("neo_update_maint", ROOT / "neo" / "install" / "neo_update.py")
nu = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(nu)

LA = ZoneInfo("America/Los_Angeles")
DAY = 86400.0


def _ts(y, mo, d, h, mi):
    return datetime(y, mo, d, h, mi, tzinfo=LA).timestamp()


DAILY = {"enabled": True, "time": "23:00", "tz": "America/Los_Angeles", "auto_restart": True, "by": "n@x"}
PENDING = {"security_pending": 2, "reboot_required": False}
CLEAN = {"security_pending": 0, "reboot_required": False}
REBOOT = {"security_pending": 0, "reboot_required": True}


# --- validation ---------------------------------------------------------------

def test_once_must_be_in_the_next_24_hours():
    now = 1_000_000.0
    assert os_maint.validate_once({"at": now + 3600, "restart": 1}, now=now, by="n")["restart"] is True
    for at in (now - 1, now + DAY + 60, "soon"):
        with pytest.raises(os_maint.ScheduleError):
            os_maint.validate_once({"at": at}, now=now, by="n")
    assert os_maint.validate_once(None, now=now, by="n") is None


def test_daily_needs_a_real_time_and_zone():
    assert os_maint.validate_daily({"time": "23:00"}, by="n")["tz"] == "America/Los_Angeles"
    for bad in ({"time": "25:00"}, {"time": "11pm"}, {"time": "23:00", "tz": "Mars/Base"}):
        with pytest.raises(os_maint.ScheduleError):
            os_maint.validate_daily(bad, by="n")


# --- decide -------------------------------------------------------------------

def test_once_fires_when_due_and_clears():
    now = 5_000.0
    a, s, _ = os_maint.decide({"once": {"at": 4_000, "restart": True}}, CLEAN, now=now)
    assert a == "maintenance" and s["once"] is None
    a, s, _ = os_maint.decide({"once": {"at": 4_000, "restart": False}}, CLEAN, now=now)
    assert a == "os-security"
    a, s, _ = os_maint.decide({"once": {"at": 6_000, "restart": True}}, CLEAN, now=now)
    assert a is None and s["once"]


def test_daily_installs_and_restarts_only_when_something_is_waiting():
    t = _ts(2026, 11, 19, 23, 0) + 30
    assert os_maint.decide({"daily": DAILY}, PENDING, now=t)[0] == "maintenance"
    assert os_maint.decide({"daily": {**DAILY, "auto_restart": False}}, PENDING, now=t)[0] == "os-security"
    assert os_maint.decide({"daily": DAILY}, REBOOT, now=t)[0] == "reboot"
    # reboot pending but auto-restart off: never restarts on its own
    assert os_maint.decide({"daily": {**DAILY, "auto_restart": False}}, REBOOT, now=t)[0] is None
    # up to date: an up-to-date server is never restarted for nothing
    assert os_maint.decide({"daily": DAILY}, CLEAN, now=t)[0] is None


def test_daily_fires_once_per_day_and_not_outside_the_window():
    t = _ts(2026, 11, 19, 23, 0) + 30
    a, s, _ = os_maint.decide({"daily": DAILY}, PENDING, now=t)
    assert a == "maintenance"
    assert os_maint.decide(s, PENDING, now=t + 60)[0] is None          # same day: done
    assert os_maint.decide({"daily": DAILY}, PENDING, now=t - 3600)[0] is None   # before the slot
    assert os_maint.decide({"daily": DAILY}, PENDING, now=t + 3 * 3600)[0] is None  # past the grace
    assert os_maint.decide(s, PENDING, now=t + DAY)[0] == "maintenance"  # next day


def test_daily_probes_only_when_a_slot_is_due():
    calls = []
    probe = lambda: calls.append(1) or PENDING  # noqa: E731
    os_maint.decide({"daily": DAILY}, probe, now=_ts(2026, 11, 19, 12, 0))
    assert calls == []
    assert os_maint.decide({"daily": DAILY}, probe, now=_ts(2026, 11, 19, 23, 1))[0] == "maintenance"
    assert calls == [1]


def test_disabled_daily_never_fires():
    t = _ts(2026, 11, 19, 23, 0) + 30
    assert os_maint.decide({"daily": {**DAILY, "enabled": False}}, PENDING, now=t)[0] is None


# --- the web scheduler tick --------------------------------------------------

def test_tick_queues_through_the_root_path_and_retries_when_busy(tmp_path, monkeypatch):
    from neo.web.routes import neo_updates as nupd
    monkeypatch.setenv("NEO_OS_MAINT_SCHEDULE", str(tmp_path / "s.json"))
    os_maint.save({"once": {"at": 100, "restart": True, "by": "n@x"}})
    q = []
    assert nupd.scheduler_tick(now=50, patch_fn=lambda: CLEAN, queue=lambda a, b: q.append(a) or (True, "")) is None
    assert nupd.scheduler_tick(now=150, patch_fn=lambda: CLEAN, queue=lambda a, b: (False, "busy")) is None
    assert os_maint.load()["once"]  # kept for the next minute
    assert nupd.scheduler_tick(now=210, patch_fn=lambda: CLEAN,
                               queue=lambda a, b: q.append((a, b)) or (True, "")) == "maintenance"
    assert q == [("maintenance", "schedule:n@x")] and os_maint.load()["once"] is None


def test_tick_with_no_schedule_does_nothing(tmp_path, monkeypatch):
    from neo.web.routes import neo_updates as nupd
    monkeypatch.setenv("NEO_OS_MAINT_SCHEDULE", str(tmp_path / "s.json"))
    assert nupd.scheduler_tick(now=1, patch_fn=lambda: 1 / 0, queue=lambda a, b: 1 / 0) is None


# --- the root side ------------------------------------------------------------

def _layout(tmp_path, monkeypatch, req):
    L = nu.Layout(root=str(tmp_path / "opt"), data=str(tmp_path / "data"), etc=str(tmp_path / "etc"))
    p = tmp_path / "data" / "os-lane" / "request.json"
    p.parent.mkdir(parents=True)
    monkeypatch.setenv("NEO_OS_LANE_REQUEST", str(p))
    p.write_text(json.dumps(req))
    return L


def _ok(calls):
    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")
    return run


def test_maintenance_installs_then_restarts_only_if_required(tmp_path, monkeypatch):
    flag = tmp_path / "reboot-required"
    monkeypatch.setattr(nu, "REBOOT_REQUIRED_FILE", flag)
    L = _layout(tmp_path / "a", monkeypatch, {"action": "maintenance", "by": "schedule:n@x"})
    calls = []
    res = nu.run_lane_request(L, run=_ok(calls), uptime=lambda: 5 * DAY)
    assert res["ok"] and not res["rebooted"] and ["systemctl", "reboot"] not in calls
    flag.write_text("*** System restart required ***\n")
    L = _layout(tmp_path / "b", monkeypatch, {"action": "maintenance", "by": "schedule:n@x"})
    calls = []
    res = nu.run_lane_request(L, run=_ok(calls), uptime=lambda: 5 * DAY)
    assert res["rebooted"] and calls[-1] == ["systemctl", "reboot"]


def test_maintenance_never_restarts_after_a_failed_install(tmp_path, monkeypatch):
    flag = tmp_path / "reboot-required"
    flag.write_text("x")
    monkeypatch.setattr(nu, "REBOOT_REQUIRED_FILE", flag)
    L = _layout(tmp_path, monkeypatch, {"action": "maintenance"})
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 100 if cmd[0] == "unattended-upgrade" else 0, "", "boom")

    res = nu.run_lane_request(L, run=run, uptime=lambda: 5 * DAY)
    assert not res["ok"] and ["systemctl", "reboot"] not in calls


def test_maintenance_keeps_the_restart_loop_guard(tmp_path, monkeypatch):
    flag = tmp_path / "reboot-required"
    flag.write_text("x")
    monkeypatch.setattr(nu, "REBOOT_REQUIRED_FILE", flag)
    L = _layout(tmp_path, monkeypatch, {"action": "maintenance"})
    calls = []
    res = nu.run_lane_request(L, run=_ok(calls), uptime=lambda: 120.0)
    assert not res["rebooted"] and ["systemctl", "reboot"] not in calls
