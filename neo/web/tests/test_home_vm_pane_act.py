"""`neo pane <step> --tab homevm` drives the requester's own home VM.

The pane's Home VM tab is not a page-browser tab, so the act route must hand
the step to the VM before its tab lookup (which would 404 tab_unknown), and
never to anyone else's device. Typed / clipboard text is never logged."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.domain import home_vm as hv  # noqa: E402
from neo.web.tests.test_home_vm_clip import (  # noqa: E402
    OTHER, OWNER, SECRET, FakeMac, _db, _terminal_on)

__all__ = ["_db"]  # the autouse fixture, re-used


def _vm(mac):
    _terminal_on()
    vm, why = hv.owned_vm(OWNER, "dev1")
    assert vm is not None, why
    vm._run, vm._real = mac, False
    return vm


@pytest.mark.parametrize("tab,want", [("homevm", True), ("homevm:dev1", True),
                                      ("t3", False), ("", False), (None, False),
                                      ("homevmx", False)])
def test_vm_tab_names(tab, want):
    assert hv.is_vm_tab(tab) is want


@pytest.mark.parametrize("body,verb", [
    ({"action": "click", "x": 10, "y": 20}, ["click", "10", "20"]),
    ({"action": "click", "nx": 0.5, "ny": 0.5}, ["click", "720", "450"]),
    ({"action": "key", "key": "Enter"}, ["key", "Return"]),
    ({"action": "key", "key": "Control+l"}, ["key", "ctrl+l"]),
    ({"action": "back"}, ["key", "alt+Left"]),
    ({"action": "forward"}, ["key", "alt+Right"]),
    ({"action": "reload"}, ["key", "F5"]),
    ({"action": "scroll", "dy": 800}, ["scroll", "down", "8"]),
    ({"action": "scroll", "dy": -300}, ["scroll", "up", "3"]),
    ({"action": "goto", "url": "https://example.com"}, ["open", "https://example.com"]),
])
def test_steps_map_to_vm_verbs(body, verb):
    mac = FakeMac()
    out = hv.pane_act(_vm(mac), body)
    assert out.get("ok") is not False
    assert any(v[:len(verb)] == verb for v in mac.verbs()), mac.verbs()


def test_type_paste_copy_and_text_never_echoed():
    mac = FakeMac()
    vm = _vm(mac)
    out = hv.pane_act(vm, {"action": "paste", "text": SECRET})
    assert mac.clipboard == SECRET and SECRET not in json.dumps(out)
    assert ["key", "ctrl+v"] in mac.verbs()
    out = hv.pane_act(vm, {"action": "copy"})
    assert out["text"] == "selected in the VM"


def test_paste_set_only_does_not_press_ctrl_v():
    mac = FakeMac()
    hv.pane_act(_vm(mac), {"action": "paste", "text": "abc", "set_only": True})
    assert mac.clipboard == "abc" and ["key", "ctrl+v"] not in mac.verbs()


def test_selector_clicks_and_unknown_actions_are_refused():
    vm = _vm(FakeMac())
    with pytest.raises(ValueError, match="x,y"):
        hv.pane_act(vm, {"action": "click", "selector": "#go"})
    with pytest.raises(ValueError, match="not a home VM step"):
        hv.pane_act(vm, {"action": "vault_fill", "entry_id": 3})


# --- the act route --------------------------------------------------------

class _Req:
    def __init__(self, body):
        self._b = body
        self.app = None

    async def json(self):
        return self._b


def _act(monkeypatch, who, body):
    from neo.web.routes import browser_session as bs
    monkeypatch.setattr(bs, "_session_email", lambda req: who)
    r = asyncio.run(bs.browser_pane_act(_Req(body), 4227))
    return r.status_code, json.loads(r.body)


def test_route_sends_homevm_steps_to_the_owners_vm(monkeypatch, caplog):
    mac = FakeMac()
    _vm(mac)
    monkeypatch.setattr(hv, "vm_devices", lambda who: [{"device_id": "dev1"}] if who == OWNER else [])
    caplog.set_level(logging.DEBUG)
    code, out = _act(monkeypatch, OWNER, {"action": "type", "text": SECRET, "tab": "homevm"})
    assert code == 200 and out["ok"] and out["tab"] == "homevm"
    assert any(v[0] == "type" for v in mac.verbs())
    code, out = _act(monkeypatch, OWNER, {"action": "paste", "text": SECRET, "tab": "homevm:dev1"})
    assert code == 200 and mac.clipboard == SECRET
    assert SECRET not in caplog.text and "wörd" not in caplog.text
    code, out = _act(monkeypatch, OWNER, {"action": "click", "selector": "#x", "tab": "homevm"})
    assert code == 400 and out["error"] == "bad_step"


def test_route_never_reaches_another_persons_vm(monkeypatch):
    mac = FakeMac()
    _vm(mac)
    monkeypatch.setattr(hv, "vm_devices", lambda who: [])
    n = len(mac.commands)
    code, out = _act(monkeypatch, OTHER, {"action": "key", "key": "Enter", "tab": "homevm:dev1"})
    assert code == 404 and out["error"] == "home_vm_unavailable"
    code, out = _act(monkeypatch, OTHER, {"action": "key", "key": "Enter", "tab": "homevm"})
    assert code == 404
    assert len(mac.commands) == n


def test_route_respects_another_threads_vm_lease(monkeypatch, tmp_path):
    """home-vm-core's exclusive lease binds pane steps too: while another
    thread holds the VM, only a screenshot gets through (423 otherwise)."""
    from neo.domain import vm_lease
    monkeypatch.setenv("NEO_VM_LEASE_DIR", str(tmp_path / "leases"))
    mac = FakeMac()
    _vm(mac)
    monkeypatch.setattr(hv, "vm_devices", lambda who: [{"device_id": "dev1"}] if who == OWNER else [])
    vm_lease.acquire("dev1", OWNER, 9999, why="signing in")
    n = len(mac.commands)
    code, out = _act(monkeypatch, OWNER, {"action": "key", "key": "Enter", "tab": "homevm"})
    assert code == 423 and out["error"] == "vm_leased"
    assert "in use by task 9999" in out["message"] and out["holder"]["task"] == 9999
    code, out = _act(monkeypatch, OWNER, {"action": "paste", "text": SECRET, "tab": "homevm:dev1"})
    assert code == 423 and SECRET not in json.dumps(out)
    assert len(mac.commands) == n and mac.clipboard != SECRET
    # this thread's own lease never blocks it
    vm_lease.release("dev1", OWNER, 9999)
    vm_lease.acquire("dev1", OWNER, 4227, why="mine")
    code, out = _act(monkeypatch, OWNER, {"action": "key", "key": "Enter", "tab": "homevm"})
    assert code == 200


def test_route_maps_a_failed_device_lookup_to_503(monkeypatch):
    """A lookup that raised is not an absent device."""
    import sqlite3

    from neo.core import devices as dv
    mac = FakeMac()
    _vm(mac)

    def boom(who, ref):
        raise sqlite3.OperationalError("database schema has changed")

    monkeypatch.setattr(dv, "find_device", boom)
    monkeypatch.setattr(hv, "LOOKUP_RETRY_DELAYS", (0, 0, 0))
    n = len(mac.commands)
    code, out = _act(monkeypatch, OWNER, {"action": "key", "key": "Enter", "tab": "homevm:dev1"})
    assert code == 503 and out["error"] == "home_vm_unavailable"
    assert out["message"] == hv.LOOKUP_FAILED
    assert len(mac.commands) == n
