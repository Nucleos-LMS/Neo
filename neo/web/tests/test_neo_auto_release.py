"""Scheduled releases (neo/release/auto_release.py + /api/neo/releases/auto).

No vault, no detach, no git: the publisher gates, channel reads and launches
are faked; the schedule math and the train's state machine are real."""
from __future__ import annotations

import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from neo.release import auto_release as ar
from neo.release import job as rj
import neo.web.routes.neo_releases as nrr

PT = "America/Los_Angeles"
Z = ZoneInfo(PT)


def at(*a) -> datetime:
    return datetime(*a, tzinfo=Z)


# ------------------------------------------------------------ schedule math

@pytest.mark.parametrize("cadence,now,last,nxt", [
    ("daily", at(2026, 11, 27, 20, 32), at(2026, 11, 27, 10), at(2026, 11, 28, 10)),
    ("daily", at(2026, 11, 27, 9, 59), at(2026, 11, 26, 10), at(2026, 11, 27, 10)),
    ("daily", at(2026, 11, 27, 10), at(2026, 11, 27, 10), at(2026, 11, 28, 10)),
    # 2026-11-27 is a Friday; Mondays are 11-23 and 11-30.
    ("weekly", at(2026, 11, 27, 20), at(2026, 11, 23, 10), at(2026, 11, 30, 10)),
    ("weekly", at(2026, 11, 30, 9), at(2026, 11, 23, 10), at(2026, 11, 30, 10)),
    ("monthly", at(2026, 11, 27, 20), at(2026, 11, 1, 10), at(2026, 12, 1, 10)),
    ("monthly", at(2026, 1, 1, 9), at(2025, 12, 1, 10), at(2026, 1, 1, 10)),
    ("monthly", at(2026, 12, 15), at(2026, 12, 1, 10), at(2027, 1, 1, 10)),
    ("quarterly", at(2026, 11, 27, 20), at(2026, 10, 1, 10), at(2027, 1, 1, 10)),
    ("quarterly", at(2026, 1, 1, 9), at(2025, 10, 1, 10), at(2026, 1, 1, 10)),
    ("quarterly", at(2026, 5, 2), at(2026, 4, 1, 10), at(2026, 7, 1, 10)),
])
def test_slots(cadence, now, last, nxt):
    assert ar.last_slot(now, cadence, 10, PT) == last
    assert ar.next_slot(now, cadence, 10, PT) == nxt


def test_weekly_slot_is_a_monday_across_dst():
    # US DST ends 2026-11-01; the slot stays 10:00 local.
    s = ar.last_slot(at(2026, 11, 3, 12), "weekly", 10, PT)
    assert s.weekday() == 0 and s.hour == 10 and s.utcoffset().total_seconds() == -8 * 3600


def test_off_has_no_slot():
    assert ar.last_slot(at(2026, 11, 27), "off", 10, PT) is None
    assert ar.next_slot(at(2026, 11, 27), "off", 10, PT) is None


def test_version_key_orders_numerically():
    assert ar.version_key("2026.11.28.10") > ar.version_key("2026.11.28.9")
    assert ar.version_key("2026.11.28.1+local.2") > ar.version_key("2026.11.28.1")
    assert ar.version_key("2026.12.01.1") > ar.version_key("2026.11.30.99")


def test_soak_seconds():
    assert ar.soak_seconds("beta_only") is None
    assert ar.soak_seconds("0") == 0
    assert ar.soak_seconds("24") == 86400


# ------------------------------------------------------------- the train

@pytest.fixture()
def train(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_PUBLISHER_JOBS", str(tmp_path / "jobs"))
    s = {
        "cfg": {"cadence": "daily", "hour": 10, "tz": PT, "soak": "24",
                "by": "admin@example.org"},
        "gates_ok": True, "super": True, "live": "a" * 40,
        "beta": {"version": "2026.11.20.1", "source_sha": "b" * 40},
        "stable": {"version": "2026.11.20.1"},
        "beta_history": {"2026.11.20.1"},
        "jobs": {}, "active": None, "launched": [],
    }
    monkeypatch.setattr(ar, "config", lambda: dict(s["cfg"]))

    def gates():
        if not s["gates_ok"]:
            raise rj.GateError("publisher_enabled is off for this org")
    monkeypatch.setattr(rj, "check_gates", gates)
    monkeypatch.setattr(ar, "_is_super", lambda email, store: s["super"] and bool(email))
    monkeypatch.setattr(ar, "_live_sha", lambda: s["live"])
    monkeypatch.setattr(ar, "_channels", lambda: {"beta": s["beta"], "stable": s["stable"]})
    monkeypatch.setattr(ar, "_on_beta_history", lambda v: v in s["beta_history"])
    monkeypatch.setattr(ar, "_same_sha", lambda a, b: bool(a and b and a[:12] == b[:12]))
    monkeypatch.setattr(rj, "read_job", lambda jid: s["jobs"].get(jid))
    monkeypatch.setattr(rj, "effective", lambda j, now=None: dict(j))
    monkeypatch.setattr(rj, "active_job", lambda action: s["active"])

    def launch(action, *, sha=None, version=None, by="", via=None, parent=None):
        jid = f"{action}-{len(s['launched'])}"
        s["launched"].append({"action": action, "sha": sha, "version": version,
                              "by": by, "via": via, "job": jid})
        s["jobs"][jid] = {"id": jid, "action": action, "state": "queued"}
        return {"job": jid, "state": "queued"}
    monkeypatch.setattr(rj, "launch_detached", launch)
    return s


def tick(now):
    return ar.tick(None, now=now, force=True)


def test_off_does_nothing(train):
    train["cfg"]["cadence"] = "off"
    assert tick(at(2026, 11, 28, 11)) is None
    assert not train["launched"]


def test_arming_waits_for_the_next_slot(train):
    ar.arm(now=at(2026, 11, 27, 20, 32))
    assert tick(at(2026, 11, 27, 21)) is None
    assert not train["launched"]
    r = tick(at(2026, 11, 28, 10, 1))
    assert r["action"] == "cut"
    assert train["launched"][0] == {"action": "cut-beta", "sha": "a" * 40, "version": None,
                                    "by": "admin@example.org", "via": "auto-release",
                                    "job": "cut-beta-0"}
    # Same slot never cuts twice.
    assert tick(at(2026, 11, 28, 10, 30)) is None
    assert len(train["launched"]) == 1


def test_full_train_beta_then_stable_after_soak(train):
    ar.arm(now=at(2026, 11, 27, 20))
    tick(at(2026, 11, 28, 10, 1))
    jid = train["launched"][0]["job"]
    done = int(time.time())
    train["jobs"][jid] = {"id": jid, "action": "cut-beta", "state": "done",
                          "version": "2026.11.28.1", "finished_at": done}
    train["beta"] = {"version": "2026.11.28.1", "source_sha": "a" * 40}
    train["beta_history"].add("2026.11.28.1")
    r = tick(at(2026, 11, 28, 10, 20))
    assert r == {"action": "beta", "version": "2026.11.28.1"}
    assert len(train["launched"]) == 1  # soaking, no publish yet
    # Next day's slot WAITS while the beta soaks (pending blocks the cut).
    assert tick(at(2026, 11, 29, 10, 1)) is None
    assert len(train["launched"]) == 1
    # Soak elapses -> publish exactly that version to stable.
    st = ar.read_state()
    st["pending"]["beta_at"] = done - 86400 - 1
    ar.write_state(st)
    r = tick(at(2026, 11, 29, 10, 15))
    assert r["action"] == "stable"
    pub = train["launched"][1]
    assert pub["action"] == "publish-stable" and pub["version"] == "2026.11.28.1"
    assert pub["via"] == "auto-release"
    assert "pending" not in ar.read_state()


def test_nothing_new_records_a_skip_and_consumes_the_slot(train):
    ar.arm(now=at(2026, 11, 27, 20))
    train["live"] = train["beta"]["source_sha"]
    r = tick(at(2026, 11, 28, 10, 1))
    assert r == {"action": "skipped"}
    assert not train["launched"]
    assert tick(at(2026, 11, 28, 11)) is None


def test_running_cut_makes_the_slot_wait(train):
    ar.arm(now=at(2026, 11, 27, 20))
    train["active"] = {"id": "manual", "state": "running"}
    assert tick(at(2026, 11, 28, 10, 1)) is None
    assert not train["launched"]
    train["active"] = None
    assert tick(at(2026, 11, 28, 10, 6))["action"] == "cut"


def test_failed_beta_is_recorded_and_clears(train):
    ar.arm(now=at(2026, 11, 27, 20))
    tick(at(2026, 11, 28, 10, 1))
    jid = train["launched"][0]["job"]
    train["jobs"][jid] = {"id": jid, "action": "cut-beta", "state": "failed",
                          "error": "LEAK GATE: 3 blocking hit(s) in 1 file(s)"}
    r = tick(at(2026, 11, 28, 10, 30))
    assert r == {"action": "failed"}
    st = ar.read_state()
    assert "pending" not in st and "LEAK GATE" in st["last"]["detail"]
    assert len(train["launched"]) == 1


def test_beta_only_never_publishes_stable(train):
    train["cfg"]["soak"] = "beta_only"
    ar.arm(now=at(2026, 11, 27, 20))
    tick(at(2026, 11, 28, 10, 1))
    jid = train["launched"][0]["job"]
    train["jobs"][jid] = {"id": jid, "action": "cut-beta", "state": "done",
                          "version": "2026.11.28.1", "finished_at": 1}
    assert tick(at(2026, 11, 29, 9))["action"] == "beta_only"
    assert [l["action"] for l in train["launched"]] == ["cut-beta"]


def test_hand_moved_beta_is_not_published(train):
    train["cfg"]["soak"] = "0"
    ar.arm(now=at(2026, 11, 27, 20))
    tick(at(2026, 11, 28, 10, 1))
    jid = train["launched"][0]["job"]
    train["jobs"][jid] = {"id": jid, "action": "cut-beta", "state": "done",
                          "version": "2026.11.28.1", "finished_at": 1}
    train["beta"] = {"version": "2026.11.28.2", "source_sha": "c" * 40}
    assert tick(at(2026, 11, 28, 11))["action"] == "skipped"
    assert [l["action"] for l in train["launched"]] == ["cut-beta"]


def test_stable_already_newer_is_skipped(train):
    train["cfg"]["soak"] = "0"
    ar.arm(now=at(2026, 11, 27, 20))
    tick(at(2026, 11, 28, 10, 1))
    jid = train["launched"][0]["job"]
    train["jobs"][jid] = {"id": jid, "action": "cut-beta", "state": "done",
                          "version": "2026.11.28.9", "finished_at": 1}
    train["beta"] = {"version": "2026.11.28.9", "source_sha": "a" * 40}
    train["stable"] = {"version": "2026.11.28.10"}
    assert tick(at(2026, 11, 28, 11))["action"] == "skipped"


@pytest.mark.parametrize("breaker", ["gates", "super"])
def test_fails_closed_and_pauses_once(train, breaker):
    ar.arm(now=at(2026, 11, 27, 20))
    if breaker == "gates":
        train["gates_ok"] = False
    else:
        train["super"] = False
    r = tick(at(2026, 11, 28, 10, 1))
    assert r["action"] == "paused"
    assert tick(at(2026, 11, 28, 10, 6)) is None  # same reason: logged once
    assert not train["launched"]


def test_throttled_without_force(train):
    ar._last_tick = time.time()
    assert ar.tick(None, now=at(2026, 11, 28, 10, 1)) is None


# ------------------------------------------------------------------ route

@pytest.fixture()
def api(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_PUBLISHER_JOBS", str(tmp_path / "jobs"))
    s = {"role": "super_admin", "ready": True,
         "store": {"auto_release_cadence": "off", "auto_release_hour": "10",
                   "auto_release_tz": PT, "auto_release_soak_hours": "24",
                   "auto_release_by": ""}}
    from neo.core import org_config

    monkeypatch.setattr(org_config, "get", lambda k, d=None, **kw: s["store"].get(k, d))

    def set_many(values, by=None, **kw):
        s["store"].update(values)
        s["by"] = by
        return values
    monkeypatch.setattr(org_config, "set_many", set_many)

    def fake_super(request):
        if s["role"] != "super_admin":
            return None, JSONResponse({"error": "super_admin_required"}, status_code=403)
        return {"email": "Admin@Example.org"}, None
    monkeypatch.setattr(nrr, "_require_super", fake_super)
    monkeypatch.setattr(nrr, "_gates", lambda: {"ready": s["ready"],
                                                "publisher_enabled": s["ready"],
                                                "signing_key_present": s["ready"]})
    monkeypatch.setattr(nrr, "_refuse_unless_ready", lambda: None if s["ready"] else
                        JSONResponse({"error": "publisher_disabled"}, status_code=409))
    app = FastAPI()
    nrr.register_router(app)
    s["c"] = TestClient(app)
    return s


def test_route_requires_super_admin(api):
    api["role"] = "member"
    assert api["c"].get("/api/neo/releases/auto").status_code == 403
    assert api["c"].post("/api/neo/releases/auto", json={"cadence": "weekly"}).status_code == 403
    assert api["store"]["auto_release_cadence"] == "off"


def test_route_turn_on_records_who_and_arms(api):
    r = api["c"].post("/api/neo/releases/auto",
                      json={"cadence": "weekly", "hour": 9, "soak_hours": "72"})
    assert r.status_code == 200, r.text
    sch = r.json()["schedule"]
    assert sch["cadence"] == "weekly" and sch["hour"] == 9 and sch["soak"] == "72"
    assert sch["by"] == "admin@example.org" and sch["next_at"]
    assert api["store"]["auto_release_by"] == "admin@example.org"
    assert ar.read_state().get("last_slot")  # armed: current slot handled


def test_route_refuses_on_when_not_ready_but_allows_off(api):
    api["ready"] = False
    r = api["c"].post("/api/neo/releases/auto", json={"cadence": "daily"})
    assert r.status_code == 409 and api["store"]["auto_release_cadence"] == "off"
    api["store"]["auto_release_cadence"] = "daily"
    r = api["c"].post("/api/neo/releases/auto", json={"cadence": "off"})
    assert r.status_code == 200 and api["store"]["auto_release_cadence"] == "off"


@pytest.mark.parametrize("body,err", [
    ({"cadence": "hourly"}, "bad_cadence"),
    ({"cadence": "daily", "hour": 24}, "bad_hour"),
    ({"cadence": "daily", "soak_hours": "5"}, "bad_soak"),
    ({"cadence": "daily", "tz": "Mars/Base"}, "bad_tz"),
])
def test_route_validates(api, body, err):
    r = api["c"].post("/api/neo/releases/auto", json=body)
    assert r.status_code == 400 and r.json()["error"] == err
    assert api["store"]["auto_release_cadence"] == "off"


def test_org_keys_registered():
    from neo.core import org_keys
    keys = org_keys.load_all(strict=True)
    assert keys["auto_release_cadence"][1] == "off"  # off by default
    assert set(keys["auto_release_cadence"][0]) == {"off", "daily", "weekly", "monthly", "quarterly"}
