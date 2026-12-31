""""Auto" opens a sign-in where you last signed in to THAT site.

Example: an example_crm connect card on "Auto" goes to the person's global
default machine, set by an explicit pick in an unrelated task, and nothing
visible happens, because that site's sign-in lives on their other machine.
Auto has to remember where the last sign-in happened.

The rule these tests pin, for a sign-in stream of platform P on "auto":
1. this task's live/parked pane device still wins (unchanged);
2. then the device the requester last SIGNED IN to P on (recorded on a
   successful capture), then the app record's ``device`` pin;
3. then the old remembered_pick chain;
offline → fall through with a notice; another person's device is never
chosen, and its name is never shown.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT.parent.parent))

from neo.web.routes import browser_session as bs  # noqa: E402

OWNER = "owner@example.com"
TASK = 4044
OTHER_TASK = 4045
SF = "example_crm"


def _dev(device_id, label, last_seen, ready=True):
    return {"device_id": device_id, "label": label, "cdp_url": f"https://{device_id}.example",
            "owner_email": OWNER, "user": OWNER, "online": ready,
            "bridge_ready": ready, "last_seen": last_seen}


@pytest.fixture()
def dv(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.core import devices
    importlib.reload(devices)
    # The Mac mini is the FRESHEST bridge AND will be the global default.
    fleet = {"mini": _dev("paired-mini", "Owners-Mac-mini.local", 9000),
             "air": _dev("paired-air", "Owners-MacBook-Air.local", 1000)}
    monkeypatch.setattr(devices, "visible_devices", lambda who: list(fleet.values()))
    monkeypatch.setattr(bs, "_devices", lambda: devices)
    pins: dict[str, str] = {}
    monkeypatch.setattr(bs, "_app_pinned_device", lambda p: pins.get(p or ""))
    monkeypatch.setattr(bs, "_app_owner", lambda p: OWNER, raising=False)
    bs._PANES.clear()
    bs._PANE_NOTES.clear()
    devices._fleet = fleet  # test handles
    devices._pins = pins
    yield devices
    bs._PANES.clear()
    bs._PANE_NOTES.clear()


def _global_pick_mini(dv):
    # An explicit pick of the mini in an UNRELATED task: the global default.
    bs._record_device_pick(OWNER, "Owners-Mac-mini.local", dv._fleet["mini"], OTHER_TASK)


def test_auto_prefers_where_this_platform_was_last_signed_in(dv):
    _global_pick_mini(dv)
    dv.remember_signin(OWNER, SF, "paired-air")
    notes: list[str] = []
    got = bs._device_for(OWNER, "auto", task_number=TASK, notices=notes, platform=SF)
    assert got["device_id"] == "paired-air"
    assert notes == []


def test_without_platform_the_old_chain_is_unchanged(dv):
    _global_pick_mini(dv)
    dv.remember_signin(OWNER, SF, "paired-air")
    assert bs._device_for(OWNER, "auto", task_number=TASK)["device_id"] == "paired-mini"
    # ...and another platform's sign-in is no hint for this one.
    assert bs._device_for(OWNER, "auto", task_number=TASK,
                          platform="acme")["device_id"] == "paired-mini"


def test_the_app_record_pin_counts_when_there_is_no_personal_record(dv):
    _global_pick_mini(dv)
    dv._pins[SF] = "paired-air"
    assert bs._device_for(OWNER, "auto", task_number=TASK, platform=SF)["device_id"] == "paired-air"


def test_personal_signin_beats_the_app_record_pin(dv):
    dv._pins[SF] = "paired-mini"
    dv.remember_signin(OWNER, SF, "paired-air")
    assert bs._device_for(OWNER, "auto", task_number=TASK, platform=SF)["device_id"] == "paired-air"


def test_this_tasks_live_pane_still_wins(dv):
    dv.remember_signin(OWNER, SF, "paired-air")
    bs._note_pane(TASK, OWNER, SF, live=True, live_at=1.0,
                  runtime="desktop", device_id="paired-mini")
    assert bs._device_for(OWNER, "auto", task_number=TASK, platform=SF)["device_id"] == "paired-mini"


def test_signin_device_offline_falls_back_and_says_so(dv):
    _global_pick_mini(dv)
    dv.remember_signin(OWNER, SF, "paired-air")
    dv._fleet["air"].update(bridge_ready=False, online=False)
    notes: list[str] = []
    got = bs._device_for(OWNER, "auto", task_number=TASK, notices=notes, platform=SF)
    assert got["device_id"] == "paired-mini"
    assert notes == ["Owners-MacBook-Air.local is offline, using Owners-Mac-mini.local."]


def test_everything_offline_says_cloud(dv):
    dv.remember_signin(OWNER, SF, "paired-air")
    for d in dv._fleet.values():
        d.update(bridge_ready=False, online=False)
    notes: list[str] = []
    assert bs._device_for(OWNER, "auto", task_number=TASK, notices=notes, platform=SF) is None
    assert notes == ["Owners-MacBook-Air.local is offline, using the Neo cloud browser."]


def test_a_foreign_pin_is_never_chosen_nor_named(dv):
    # The org-wide app pin names someone else's box (not in Avery's visible set).
    _global_pick_mini(dv)
    dv._pins[SF] = "bobs-imac"
    notes: list[str] = []
    got = bs._device_for(OWNER, "auto", task_number=TASK, notices=notes, platform=SF)
    assert got["device_id"] == "paired-mini"
    assert notes == []


def test_a_foreign_personal_record_is_never_chosen(dv):
    # A stale record for a device that is no longer visible (unshared).
    dv.remember_signin(OWNER, SF, "bobs-imac")
    got = bs._device_for(OWNER, "auto", task_number=TASK, platform=SF)
    assert got is not None and got["device_id"] in ("paired-mini", "paired-air")
    assert got["device_id"] != "bobs-imac"


def test_signin_record_is_per_requester(dv):
    dv.remember_signin("bob@example.com", SF, "paired-air")
    assert dv.signin_device(OWNER, SF) is None
    assert dv.signin_device("BOB@example.com", SF) == "paired-air"


def test_a_successful_capture_records_the_device_for_the_platform(dv, monkeypatch):
    from neo.domain import org_apps
    monkeypatch.setattr(org_apps, "get_spec", lambda slug, *a, **k: None)
    bs._pin_capture_device(SF, OWNER, dv._fleet["air"])
    importlib.reload(dv)  # nothing in memory: only the DB remembers
    assert dv.signin_device(OWNER, SF) == "paired-air"


def test_a_server_browser_capture_records_nothing(dv):
    bs._pin_capture_device(SF, OWNER, None)
    assert dv.remember_signin(OWNER, SF, "vps") is False
    assert dv.signin_device(OWNER, SF) is None


def test_app_pin_reader_only_reads_browser_session_records(monkeypatch):
    from neo.domain import org_apps
    specs = {SF: {"kind": "browser_session", "device": "paired-air"},
             "k": {"kind": "api_key", "device": "paired-air"}}
    monkeypatch.setattr(org_apps, "get_spec", lambda slug, *a, **k: specs.get(slug))
    assert bs._app_pinned_device(SF) == "paired-air"
    assert bs._app_pinned_device("k") is None
    assert bs._app_pinned_device(None) is None


def test_the_session_and_its_slot_check_ask_with_the_platform(monkeypatch):
    # The gate check and the session must agree, and both must pass the
    # platform — otherwise the rule above is dead code on the real path.
    seen: list = []
    monkeypatch.setattr(bs, "_device_for",
                        lambda r, rt="auto", **k: seen.append(k.get("platform")) or None)
    bs._needs_server_browser(OWNER, "auto", TASK, SF)
    assert seen == [SF]
    import inspect
    src = inspect.getsource(bs._run_session)
    assert "notices=device_notices, platform=platform," in src
