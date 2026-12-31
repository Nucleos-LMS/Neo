""""Auto" resumes where you were — never on whichever bridge beat last.

Avery: on the Mac mini, he refreshed, reconnected the
browser, and "auto" picked the MacBook Air — ``pick_device()`` hands back the
freshest heartbeat. He re-picked the Mac mini by hand and it came back right.

The rule these tests pin:
1. a live (or parked) session of THIS task on device A wins, even when B is
   the freshest bridge;
2. otherwise the device the requester last CHOSE — persisted server-side,
   per task then per requester (not localStorage);
3. only when that device is offline does it fall back, and it says so.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent.parent))

from neo.web.routes import browser_session as bs  # noqa: E402

ALEX = "alex@example.com"
TASK = 4242


def _dev(device_id, label, last_seen, ready=True):
    return {"device_id": device_id, "label": label, "cdp_url": f"https://{device_id}.example",
            "owner_email": ALEX, "user": ALEX, "online": ready,
            "bridge_ready": ready, "last_seen": last_seen}


@pytest.fixture()
def dv(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.core import devices
    importlib.reload(devices)
    # The MacBook Air is the FRESHEST bridge: the old heuristic's answer.
    fleet = {"mini": _dev("paired-mini", "Alex's Mac mini", 1000),
             "air": _dev("paired-air", "Alex's MacBook Air", 9000)}
    monkeypatch.setattr(devices, "visible_devices", lambda who: list(fleet.values()))
    monkeypatch.setattr(bs, "_devices", lambda: devices)
    bs._PANES.clear()
    bs._PANE_NOTES.clear()
    devices._fleet = fleet  # test handle
    yield devices
    bs._PANES.clear()
    bs._PANE_NOTES.clear()


def test_reload_resumes_on_the_live_sessions_device_not_the_freshest(dv):
    bs._note_pane(TASK, ALEX, bs.WEB_PLATFORM, live=True, live_at=1.0,
                  runtime="desktop", device="Alex's Mac mini", device_id="paired-mini")
    notes: list[str] = []
    got = bs._device_for(ALEX, "auto", task_number=TASK, notices=notes)
    assert got["device_id"] == "paired-mini"
    assert notes == []


def test_a_connect_session_in_the_same_task_counts_too(dv):
    bs._note_pane(TASK, ALEX, "acme", live=True, live_at=1.0,
                  runtime="desktop", device_id="paired-mini")
    assert bs._device_for(ALEX, "auto", task_number=TASK)["device_id"] == "paired-mini"


def test_another_persons_live_session_is_not_yours(dv):
    bs._note_pane(TASK, "bob@example.com", bs.WEB_PLATFORM, live=True, live_at=1.0,
                  runtime="desktop", device_id="paired-mini")
    assert bs._task_device(ALEX, TASK) is None


def test_no_live_session_resumes_on_the_last_pick(dv):
    # Chosen explicitly in some OTHER task: it is the requester's default.
    bs._record_device_pick(ALEX, "Alex's Mac mini", dv._fleet["mini"], 77)
    notes: list[str] = []
    got = bs._device_for(ALEX, "auto", task_number=TASK, notices=notes)
    assert got["device_id"] == "paired-mini"
    assert notes == []


def test_the_tasks_own_device_beats_the_requester_default(dv):
    bs._record_device_pick(ALEX, "Alex's Mac mini", dv._fleet["mini"], 77)
    # This task last RAN on the Air (recorded on attach, not a default).
    dv.remember_pick(ALEX, "paired-air", TASK, default=False)
    assert bs._device_for(ALEX, "auto", task_number=TASK)["device_id"] == "paired-air"
    # ...and that per-task record did not move the default.
    assert bs._device_for(ALEX, "auto", task_number=999)["device_id"] == "paired-mini"


def test_the_pick_is_server_side_and_survives_a_fresh_process(dv):
    bs._record_device_pick(ALEX, "paired-mini", dv._fleet["mini"], TASK)
    importlib.reload(dv)  # nothing in memory: only the DB remembers
    assert dv.remembered_pick(ALEX, TASK) == "paired-mini"
    assert dv.remembered_pick(ALEX, 31337) == "paired-mini"


def test_an_explicit_server_pick_sticks_for_this_task_only(dv):
    bs._record_device_pick(ALEX, "Alex's Mac mini", dv._fleet["mini"], 77)
    bs._record_device_pick(ALEX, "vps", None, TASK)
    assert bs._device_for(ALEX, "auto", task_number=TASK) is None
    assert bs._device_for(ALEX, "auto", task_number=78)["device_id"] == "paired-mini"


def test_remembered_device_offline_falls_back_and_says_so(dv):
    bs._record_device_pick(ALEX, "Alex's Mac mini", dv._fleet["mini"], TASK)
    dv._fleet["mini"].update(bridge_ready=False, online=False)
    notes: list[str] = []
    got = bs._device_for(ALEX, "auto", task_number=TASK, notices=notes)
    assert got["device_id"] == "paired-air"
    assert notes == ["Alex's Mac mini is offline, using Alex's MacBook Air."]


def test_offline_with_nothing_else_falls_back_to_the_server_and_says_so(dv):
    bs._record_device_pick(ALEX, "Alex's Mac mini", dv._fleet["mini"], TASK)
    for d in dv._fleet.values():
        d.update(bridge_ready=False, online=False)
    notes: list[str] = []
    assert bs._device_for(ALEX, "auto", task_number=TASK, notices=notes) is None
    assert notes == ["Alex's Mac mini is offline, using the Neo cloud browser."]


def test_first_ever_session_with_no_history_takes_an_online_device(dv):
    assert bs._device_for(ALEX, "auto", task_number=TASK)["device_id"] in (
        "paired-mini", "paired-air")


def test_auto_records_nothing_as_a_default(dv):
    bs._record_device_pick(ALEX, "auto", dv._fleet["air"], TASK)
    assert dv.remembered_pick(ALEX, TASK) is None
