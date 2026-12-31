"""Auto never parks the pane on a device that isn't drawing.

A pane could sit on "Opening www.vendor.example..." under "Auto: <laptop>
(your last pick)" although the server already KNEW the laptop wasn't drawing
(``pane_frame_stall`` said so on the status endpoint): ``_device_for`` only
skipped a device that wasn't ``bridge_ready``, so every park/reconnect cycle
picked the frozen laptop again while another machine was online and healthy.

The rule these tests pin:
1. on "auto", a stalled device is skipped at every rung (this task's pane,
   the sign-in device / app pin, the remembered pick, the freshest fallback)
   as long as ANOTHER ready device is drawing, and the pane is told why;
2. with no drawing alternative, Auto stays put (the stall banner explains);
3. an EXPLICIT pick of the stalled device is honoured.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent.parent))

from neo.web import pane_frame_stall as pfs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402

ALEX = "alex@example.com"
TASK = 4281
AIR = "Owners-MacBook-Air.local · alex"
MINI = "Owners-Mac-mini.local · alex"


def _dev(device_id, label, last_seen, ready=True):
    return {"device_id": device_id, "label": label, "cdp_url": f"https://{device_id}.example",
            "owner_email": ALEX, "user": ALEX, "online": ready,
            "bridge_ready": ready, "last_seen": last_seen}


@pytest.fixture()
def dv(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.core import devices
    importlib.reload(devices)
    # The Air is the freshest bridge AND the stalled one.
    fleet = {"mini": _dev("paired-mini", MINI, 1000),
             "air": _dev("paired-air", AIR, 9000)}
    monkeypatch.setattr(devices, "visible_devices", lambda who: list(fleet.values()))
    monkeypatch.setattr(bs, "_devices", lambda: devices)
    bs._PANES.clear()
    bs._PANE_NOTES.clear()
    pfs._STALLS.clear()
    devices._fleet = fleet
    yield devices
    bs._PANES.clear()
    bs._PANE_NOTES.clear()
    pfs._STALLS.clear()


def test_remembered_pick_on_a_stalled_device_switches_to_the_drawing_one(dv):
    bs._record_device_pick(ALEX, AIR, dv._fleet["air"], 77)
    pfs.note_stall("paired-air")
    notes: list[str] = []
    why: dict = {}
    got = bs._device_for(ALEX, "auto", task_number=TASK, notices=notes, why=why)
    assert got["device_id"] == "paired-mini"
    assert why["source"] == "stall"
    assert notes and "Owners-MacBook-Air.local" in notes[0] and "Owners-Mac-mini.local" in notes[0]
    reason = bs._auto_reason(why["source"], None, avoided=why.get("avoided"))
    assert "Owners-MacBook-Air.local" in reason and "drawing" in reason


def test_this_tasks_pane_on_a_stalled_device_switches_too(dv):
    bs._note_pane(TASK, ALEX, bs.WEB_PLATFORM, live=False, parked=True, live_at=1.0,
                  runtime="desktop", device=AIR, device_id="paired-air")
    pfs.note_stall("paired-air")
    assert bs._device_for(ALEX, "auto", task_number=TASK)["device_id"] == "paired-mini"


def test_app_pin_on_a_stalled_device_switches(dv, monkeypatch):
    monkeypatch.setattr(bs, "_app_pinned_device", lambda p: "paired-air")
    pfs.note_stall("paired-air")
    why: dict = {}
    got = bs._device_for(ALEX, "auto", task_number=TASK, platform="acme", why=why)
    assert got["device_id"] == "paired-mini"
    assert why["source"] == "stall"


def test_freshest_fallback_skips_a_stalled_device(dv):
    pfs.note_stall("paired-air")  # no history at all: the freshest is the Air
    assert bs._device_for(ALEX, "auto", task_number=TASK)["device_id"] == "paired-mini"


def test_no_drawing_alternative_stays_on_the_stalled_device(dv):
    bs._record_device_pick(ALEX, AIR, dv._fleet["air"], 77)
    pfs.note_stall("paired-air")
    pfs.note_stall("paired-mini")
    assert bs._device_for(ALEX, "auto", task_number=TASK)["device_id"] == "paired-air"


def test_a_device_that_is_not_ready_is_no_alternative(dv):
    dv._fleet["mini"]["bridge_ready"] = False
    bs._record_device_pick(ALEX, AIR, dv._fleet["air"], 77)
    pfs.note_stall("paired-air")
    assert bs._device_for(ALEX, "auto", task_number=TASK)["device_id"] == "paired-air"


def test_an_explicit_pick_of_the_stalled_device_is_honoured(dv):
    pfs.note_stall("paired-air")
    assert bs._device_for(ALEX, AIR, task_number=TASK)["device_id"] == "paired-air"


def test_healthy_devices_are_unchanged(dv):
    bs._record_device_pick(ALEX, AIR, dv._fleet["air"], 77)
    why: dict = {}
    assert bs._device_for(ALEX, "auto", task_number=TASK, why=why)["device_id"] == "paired-air"
    assert why["source"] == "last_pick"


def test_auto_reconnect_retargets_away_from_a_parked_stalled_device(dv):
    """The open path re-adopts the newest PARKED tab on "auto" before
    _device_for runs; with the Air stalled it must aim at the mini instead."""
    bs._note_pane(TASK, ALEX, bs.WEB_PLATFORM, live=False, parked=True, live_at=1.0,
                  runtime="desktop", device=AIR, device_id="paired-air")
    pfs.note_stall("paired-air")
    target, notice = bs._auto_stall_target(ALEX, TASK, bs.WEB_PLATFORM)
    assert target == "desktop:paired-mini"
    assert notice and "Owners-MacBook-Air.local" in notice


def test_auto_reconnect_untouched_when_nothing_is_stalled(dv):
    bs._note_pane(TASK, ALEX, bs.WEB_PLATFORM, live=False, parked=True, live_at=1.0,
                  runtime="desktop", device=AIR, device_id="paired-air")
    assert bs._auto_stall_target(ALEX, TASK, bs.WEB_PLATFORM) == (None, None)


def test_status_offers_the_drawing_device_to_switch_to(dv):
    pfs.note_stall("paired-air")
    alt = bs._drawing_alternative(ALEX, "paired-air")
    assert alt == {"device_id": "paired-mini", "label": MINI}
    pfs.note_stall("paired-mini")
    assert bs._drawing_alternative(ALEX, "paired-air") is None
