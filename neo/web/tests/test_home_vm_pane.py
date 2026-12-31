"""The home VM as a tab in the right-pane browser.

What these pin:
  * typed text is a SECRET argument: never in state.db, filled in only at
    delivery, lost (and the command failed, not run) if the server restarts
    in between, and hidden from Neo Desktop's 120-char command log;
  * screen frames are discarded once read (they would fill state.db);
  * the device poll wakes on an in-process enqueue instead of a 1s sleep;
  * only the device's OWNER, with terminal on, gets frames or input;
  * the input route maps pane events onto VM verbs and never echoes or logs
    typed text.
"""
from __future__ import annotations

import base64
import logging
import shlex
import sys
import threading
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.core import device_control as dc  # noqa: E402
from neo.core import devices as dv          # noqa: E402
from neo.domain import home_vm as hv        # noqa: E402

OWNER = "owner@example.com"
OTHER = "other@example.com"
JPEG = b"\xff\xd8\xff\xe0frame"
SECRET = "correct horse battery staple"


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    dv.upsert_device("dev1", label="Air", owner_email=OWNER)
    dv.upsert_device("dev2", label="Other box", owner_email=OTHER)
    hv._VMS.clear()
    hv._STREAMS.clear()
    dc._SECRETS.clear()
    yield
    dc._SECRETS.clear()


def _terminal_on(dev="dev1", owner=OWNER):
    dc.set_permission(dev, "terminal", True, actor=owner, actor_is_owner=True, actor_is_super=False)


def _all_db_text() -> str:
    conn = dc._conn()
    try:
        rows = conn.execute("SELECT * FROM device_commands").fetchall()
    finally:
        conn.close()
    return " ".join(str(v) for r in rows for v in tuple(r))


# --- the secret slot ----------------------------------------------------------

def test_secret_never_stored_and_filled_at_delivery():
    _terminal_on()
    c = dc.enqueue("dev1", f"echo {dc.SECRET_SLOT}", requested_by=OWNER,
                   is_owner=True, secret=SECRET)
    assert SECRET not in _all_db_text()
    assert dc.SECRET_SLOT in dc.get(c["id"])["command"]
    [got] = dc.claim("dev1")
    assert got["command"] == f"echo {SECRET}"
    assert c["id"] not in dc._SECRETS              # forgotten once delivered
    assert SECRET not in _all_db_text()


def test_secret_lost_by_restart_fails_instead_of_running_the_slot():
    _terminal_on()
    c = dc.enqueue("dev1", f"echo {dc.SECRET_SLOT}", requested_by=OWNER,
                   is_owner=True, secret=SECRET)
    dc._SECRETS.clear()                            # the server restarted
    assert dc.claim("dev1") == []
    row = dc.get(c["id"])
    assert row["status"] == "failed" and "secret" in row["error"]


def test_secret_needs_its_slot():
    _terminal_on()
    with pytest.raises(dc.PermissionRefused):
        dc.enqueue("dev1", "echo hi", requested_by=OWNER, is_owner=True, secret=SECRET)
    with pytest.raises(dc.PermissionRefused):
        dc.enqueue("dev1", f"echo {dc.SECRET_SLOT}", requested_by=OWNER, is_owner=True, secret="")


def test_withheld_line_covers_the_desktops_command_log():
    # desktop/terminal.js logs command.slice(0, 120).
    assert "\n" not in hv._WITHHELD[:120] and len(hv._WITHHELD.split("\n")[0]) > 120
    assert hv._WITHHELD.startswith("#")


def test_discard_drops_finished_rows_only():
    _terminal_on()
    c = dc.enqueue("dev1", "echo a", requested_by=OWNER, is_owner=True)
    dc.discard(c["id"])
    assert dc.get(c["id"]) is not None               # still queued: kept
    dc.claim("dev1")
    dc.report("dev1", c["id"], chunk="ok", done=True, exit_code=0)
    dc.discard(c["id"])
    assert dc.get(c["id"]) is None


def test_enqueue_and_report_wake_waiters():
    # The property is "enqueue WAKES a waiter", not "enqueue is fast": the old
    # version timed the waiter from before enqueue() ran, so a loaded gate box
    # (fresh SQLite schema + write > 1s) failed it at random. A wake returns the
    # NEW generation; a timeout returns ``seen`` -- that is what we assert, with
    # a timeout far above any plausible enqueue latency.
    _terminal_on()
    seen = dc.generation("dev1")
    got: list[int] = []

    def wait():
        got.append(dc.wait_change("dev1", seen, 30))

    t = threading.Thread(target=wait, daemon=True)
    t.start()
    time.sleep(0.05)
    dc.enqueue("dev1", "echo a", requested_by=OWNER, is_owner=True)
    t.join(30)
    assert not t.is_alive(), "waiter never woke"
    assert got and got[0] != seen, "waiter timed out instead of being woken"


# --- the real transport, end to end through the queue -----------------------

def _fake_desktop(stop: threading.Event, seen: list[str]):
    """Plays Neo Desktop: claims, runs homevm.sh verbs, reports."""
    while not stop.is_set():
        for c in dc.claim("dev1"):
            cmd = c["command"]
            seen.append(cmd)
            body = cmd.split("\n")[-1]
            verb = shlex.split(body)[1]
            if verb == "shot":
                out = "JPEG:" + base64.b64encode(JPEG).decode()
            else:
                out = '{"ok":true,"step":"%s","msg":"done"}' % verb
            dc.report("dev1", c["id"], chunk=out, done=True, exit_code=0)
        time.sleep(0.01)


def test_typed_text_reaches_the_device_but_not_the_db_or_its_log():
    _terminal_on()
    stop, seen = threading.Event(), []
    t = threading.Thread(target=_fake_desktop, args=(stop, seen), daemon=True)
    t.start()
    try:
        vm = hv.HomeVM("dev1", OWNER, label="Air")
        out = hv.pane_input(vm, {"kind": "type", "text": SECRET})
        assert out == {"ok": True, "step": "type", "msg": f"{len(SECRET)} chars"}
        b64 = base64.b64encode(SECRET.encode()).decode()
        assert any(b64 in c for c in seen)              # the device got it
        delivered = next(c for c in seen if b64 in c)
        assert b64 not in delivered[:120]                # its log line did not
        assert b64 not in _all_db_text() and SECRET not in _all_db_text()

        assert vm.screenshot(frame=True) == JPEG
        conn = dc._conn()
        try:
            shots = conn.execute("SELECT COUNT(*) FROM device_commands"
                                 " WHERE command LIKE '%homevm.sh shot%'").fetchone()[0]
        finally:
            conn.close()
        assert shots == 0                                 # frames are not kept
    finally:
        stop.set()
        t.join(1)


# --- ownership ---------------------------------------------------------------

def test_owned_vm_is_owner_only_and_needs_terminal():
    vm, why = hv.owned_vm(OWNER, "dev1")
    assert vm is None and "Terminal is off" in why
    _terminal_on()
    vm, why = hv.owned_vm(OWNER, "dev1")
    assert vm is not None and why is None
    assert hv.owned_vm(OWNER, "dev1")[0] is vm          # one shared lock per device
    assert hv.owned_vm(OTHER, "dev1") == (None, "no such device")
    assert hv.owned_vm(OWNER, "dev2")[0] is None
    assert hv.owned_vm("", "dev1") == (None, "no such device")


def test_vm_devices_lists_owned_devices_that_ran_the_vm():
    _terminal_on()
    assert hv.vm_devices(OWNER) == []
    c = dc.enqueue("dev1", "~/.neo/homevm/homevm.sh status", requested_by=OWNER, is_owner=True)
    dc.claim("dev1")
    dc.report("dev1", c["id"], chunk="{}", done=True, exit_code=0)
    assert [v["device_id"] for v in hv.vm_devices(OWNER)] == ["dev1"]
    assert hv.vm_devices(OTHER) == []


# --- input mapping ------------------------------------------------------------

class Rec:
    def __init__(self):
        self.commands: list[str] = []

    def __call__(self, command, timeout):
        self.commands.append(command)
        verb = shlex.split(command)[1]
        return 0, '{"ok":true,"step":"%s","msg":"done"}' % verb


def test_pane_input_maps_onto_vm_verbs():
    rec = Rec()
    vm = hv.HomeVM("dev1", OWNER, runner=rec, label="Air")
    hv.pane_input(vm, {"kind": "click", "x": 10, "y": 20, "count": 2, "button": 1, "mods": ["meta", "shift"]})
    assert shlex.split(rec.commands[-1])[1:] == ["click", "10", "20", "2", "1", "ctrl+shift"]
    hv.pane_input(vm, {"kind": "key", "key": "Enter"})
    assert shlex.split(rec.commands[-1])[1:] == ["key", "Return"]
    hv.pane_input(vm, {"kind": "key", "key": "l", "mods": ["meta"]})
    assert shlex.split(rec.commands[-1])[1:] == ["key", "ctrl+l"]
    hv.pane_input(vm, {"kind": "scroll", "direction": "down", "amount": 3})
    assert shlex.split(rec.commands[-1])[1:] == ["scroll", "down", "3"]
    hv.pane_input(vm, {"kind": "drag", "x1": 1, "y1": 2, "x2": 3, "y2": 4})
    assert shlex.split(rec.commands[-1])[1] == "drag"
    with pytest.raises(ValueError):
        hv.pane_input(vm, {"kind": "key", "key": "F13; rm -rf ~"})
    with pytest.raises(ValueError):
        hv.pane_input(vm, {"kind": "shell", "command": "ls"})


# --- routes -------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.web.routes import devices as routes

    who = {"email": OWNER}
    monkeypatch.setattr(routes, "_user_from_session", lambda req: dict(who))
    monkeypatch.setattr(routes, "_is_super", lambda req, email: False)
    monkeypatch.setattr(routes, "VM_FRAME_WAIT_SECS", 0.3)
    app = FastAPI()
    routes.register_router(app)
    c = TestClient(app)
    c.who = who
    return c


class FakeStream:
    def __init__(self, seq=0, jpeg=b"", error=""):
        self.seq, self.jpeg, self.error = seq, jpeg, error
        self.touched = 0

    def touch(self):
        self.touched += 1

    def snapshot(self):
        return self.seq, self.jpeg, self.error


def test_routes_owner_only(client):
    assert client.get("/api/devices/dev1/vm/frame").status_code == 403   # terminal off
    _terminal_on()
    client.who["email"] = OTHER
    assert client.get("/api/devices/dev1/vm/frame").status_code == 404
    assert client.post("/api/devices/dev1/vm/input", json={"kind": "key", "key": "Enter"}).status_code == 404
    assert client.get("/api/devices/home-vm/list").json() == {"vms": []}


def test_frame_route(client, monkeypatch):
    _terminal_on()
    st = FakeStream(seq=3, jpeg=JPEG)
    monkeypatch.setattr(hv, "frame_stream", lambda vm: st)
    r = client.get("/api/devices/dev1/vm/frame?after=0")
    assert r.status_code == 200 and r.content == JPEG
    assert r.headers["content-type"] == "image/jpeg" and r.headers["x-frame-seq"] == "3"
    assert r.headers["cache-control"] == "no-store" and st.touched
    r = client.get("/api/devices/dev1/vm/frame?after=3")
    assert r.status_code == 204 and r.headers["x-frame-seq"] == "3"
    st.seq, st.error = 4, "Air: no answer in 150s"
    r = client.get("/api/devices/dev1/vm/frame?after=3")
    assert r.status_code == 502 and r.json() == {"error": "Air: no answer in 150s", "seq": 4}


def test_input_route_never_echoes_or_logs_typed_text(client, monkeypatch, caplog):
    _terminal_on()
    monkeypatch.setattr(hv, "frame_stream", lambda vm: FakeStream())
    calls: list[dict] = []

    def fake_input(vm, body):
        calls.append(body)
        if body.get("text") == "boom":
            raise hv.HomeVMError(f"type on Air: xdotool died near {body['text']}")
        return {"ok": True}

    monkeypatch.setattr(hv, "pane_input", fake_input)
    caplog.set_level(logging.DEBUG)
    r = client.post("/api/devices/dev1/vm/input", json={"kind": "type", "text": SECRET})
    assert r.json() == {"ok": True} and calls[-1]["text"] == SECRET
    r = client.post("/api/devices/dev1/vm/input", json={"kind": "type", "text": "boom"})
    assert r.status_code == 400 and r.json()["error"] == "typing failed on the VM"
    assert SECRET not in caplog.text and "boom" not in caplog.text
    assert client.post("/api/devices/dev1/vm/input", content=b"[]",
                       headers={"Content-Type": "application/json"}).status_code == 400


def test_pane_polls_are_not_counted_as_slow_requests():
    # A held frame poll is ~2.5s by design; the slow-request sentry must not
    # read a watched VM as a sick server.
    from neo.web import app as web_app
    assert web_app._long_hold_key("GET", "/api/devices/paired-x/vm/frame") in web_app.LONG_HOLD_ENDPOINTS
    assert web_app._long_hold_key("POST", "/api/devices/paired-x/vm/input") in web_app.LONG_HOLD_ENDPOINTS
    assert web_app._long_hold_key("GET", "/api/devices/paired-x/vm/other") is None


# --- long press: down / up ---------------------------------------

@pytest.fixture(autouse=True)
def _no_stray_holds():
    yield
    with hv._HOLDS_LOCK:
        timers = list(hv._HOLDS.values())
        hv._HOLDS.clear()
    for t in timers:
        t.cancel()


def test_down_moves_then_holds_and_up_moves_then_releases(monkeypatch):
    rec = Rec()
    vm = hv.HomeVM("dev1", OWNER, runner=rec, label="Air")
    hv.pane_input(vm, {"kind": "down", "x": 100, "y": 200})
    # ONE round trip: the host's mdown presses at the CURRENT cursor, so the
    # move must come first in the same command.
    parts = [shlex.split(p)[1:] for p in rec.commands[-1].split(" && ")]
    assert parts == [["move", "100", "200"], ["mdown"]]
    assert "dev1" in hv._HOLDS
    hv.pane_input(vm, {"kind": "move", "x": 150, "y": 250})
    assert shlex.split(rec.commands[-1])[1:] == ["move", "150", "250"]
    hv.pane_input(vm, {"kind": "up", "x": 150, "y": 250})
    parts = [shlex.split(p)[1:] for p in rec.commands[-1].split(" && ")]
    assert parts == [["move", "150", "250"], ["mup"]]
    assert "dev1" not in hv._HOLDS


def test_down_refuses_other_buttons():
    vm = hv.HomeVM("dev1", OWNER, runner=Rec(), label="Air")
    with pytest.raises(ValueError):
        hv.pane_input(vm, {"kind": "down", "x": 1, "y": 1, "button": 3})


def test_server_lets_go_when_no_up_arrives(monkeypatch):
    monkeypatch.setattr(hv, "HOLD_MAX_SECS", 0.05)
    rec = Rec()
    vm = hv.HomeVM("dev1", OWNER, runner=rec, label="Air")
    hv.pane_input(vm, {"kind": "down", "x": 5, "y": 6})
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and not any(
            shlex.split(c)[1:] == ["mup"] for c in rec.commands):
        time.sleep(0.02)
    assert any(shlex.split(c)[1:] == ["mup"] for c in rec.commands), rec.commands
    assert "dev1" not in hv._HOLDS


def test_an_up_disarms_the_auto_release(monkeypatch):
    monkeypatch.setattr(hv, "HOLD_MAX_SECS", 0.1)
    rec = Rec()
    vm = hv.HomeVM("dev1", OWNER, runner=rec, label="Air")
    hv.pane_input(vm, {"kind": "down", "x": 5, "y": 6})
    hv.pane_input(vm, {"kind": "up", "x": 5, "y": 6})
    n = len(rec.commands)
    time.sleep(0.3)
    assert len(rec.commands) == n   # no stray mup after the hold ended


def test_failed_up_keeps_the_guard_armed(monkeypatch):
    monkeypatch.setattr(hv, "HOLD_MAX_SECS", 30)
    rec = Rec()
    vm = hv.HomeVM("dev1", OWNER, runner=rec, label="Air")
    hv.pane_input(vm, {"kind": "down", "x": 5, "y": 6})

    def broken(command, timeout):
        return 1, '{"ok":false,"step":"mup","msg":"no display"}'
    vm._run = broken
    with pytest.raises(hv.HomeVMError):
        hv.pane_input(vm, {"kind": "up", "x": 5, "y": 6})
    assert "dev1" in hv._HOLDS
    hv._hold_disarm(vm)



# --- transient device-lookup errors --------------------------------
# A sqlite "schema has changed" / "database is locked" inside find_device used
# to come back as "no such device" (a 404 on a pane click, seen on GitHub CI).

def _flaky_find(monkeypatch, failures: int, msg="database schema has changed", exc=None):
    import sqlite3
    real = dv.find_device
    calls = {"n": 0}

    def find(who, ref):
        calls["n"] += 1
        if calls["n"] <= failures:
            raise exc if exc is not None else sqlite3.OperationalError(msg)
        return real(who, ref)

    monkeypatch.setattr(dv, "find_device", find)
    monkeypatch.setattr(hv, "LOOKUP_RETRY_DELAYS", (0, 0, 0))
    return calls


@pytest.mark.parametrize("msg", ["database schema has changed", "database is locked"])
def test_owned_vm_retries_a_transient_lookup_error(monkeypatch, msg):
    _terminal_on()
    calls = _flaky_find(monkeypatch, 2, msg)
    vm, why = hv.owned_vm(OWNER, "dev1")
    assert why is None and vm is not None and vm.device_id == "dev1"
    assert calls["n"] == 3


def test_owned_vm_lookup_that_keeps_failing_is_not_no_such_device(monkeypatch):
    _terminal_on()
    calls = _flaky_find(monkeypatch, 99)
    assert hv.owned_vm(OWNER, "dev1") == (None, hv.LOOKUP_FAILED)
    assert hv.LOOKUP_FAILED != hv.NO_SUCH_DEVICE
    assert calls["n"] == len(hv.LOOKUP_RETRY_DELAYS) + 1      # bounded


def test_owned_vm_does_not_retry_a_non_transient_error(monkeypatch):
    import sqlite3
    _terminal_on()
    calls = _flaky_find(monkeypatch, 99, exc=sqlite3.OperationalError("no such table: devices"))
    assert hv.owned_vm(OWNER, "dev1") == (None, hv.LOOKUP_FAILED)
    assert calls["n"] == 1
    calls = _flaky_find(monkeypatch, 99, exc=ValueError("boom"))
    assert hv.owned_vm(OWNER, "dev1") == (None, hv.LOOKUP_FAILED)
    assert calls["n"] == 1


def test_owned_vm_absent_device_is_still_no_such_device(monkeypatch):
    _flaky_find(monkeypatch, 0)
    assert hv.owned_vm(OWNER, "nope") == (None, hv.NO_SUCH_DEVICE)
    assert hv.owned_vm(OTHER, "dev1") == (None, hv.NO_SUCH_DEVICE)


def test_route_maps_a_failed_lookup_to_503_not_404(client, monkeypatch):
    _terminal_on()
    _flaky_find(monkeypatch, 99)
    r = client.get("/api/devices/dev1/vm/frame")
    assert r.status_code == 503 and r.json()["error"] == hv.LOOKUP_FAILED
    r = client.post("/api/devices/dev1/vm/input", json={"kind": "key", "key": "Enter"})
    assert r.status_code == 503


def test_route_survives_one_schema_change(client, monkeypatch):
    _terminal_on()
    _flaky_find(monkeypatch, 1)
    monkeypatch.setattr(hv, "frame_stream", lambda vm: FakeStream(seq=1, jpeg=JPEG))
    r = client.get("/api/devices/dev1/vm/frame")
    assert r.status_code == 200 and r.content == JPEG


def test_vm_pool_pick_maps_a_failed_lookup_to_503(monkeypatch):
    from neo.domain import vm_pool
    _terminal_on()
    monkeypatch.setattr(vm_pool, "devices", lambda who: [{"device_id": "dev1", "label": "Air"}])
    _flaky_find(monkeypatch, 99)
    with pytest.raises(vm_pool.VmRefused) as e:
        vm_pool.pick(OWNER)
    assert e.value.code == 503 and str(e.value) == hv.LOOKUP_FAILED
