"""Home VM pane: the full keyboard and the two-way clipboard.

What these pin:
  * the pane's key whitelist grew (F1-F12, Insert, punctuation chords) and
    still refuses anything it does not name: no arbitrary xdotool strings;
  * clip_set stages the text as SECRET chunks (never in state.db, never in
    Neo Desktop's log), sets the VM clipboard and presses ctrl+v unless asked
    not to; only a length ever comes back;
  * clip_get presses ctrl+c first when asked, returns the VM's clipboard,
    and its command row is dropped once read;
  * a Mac running an older homevm.sh gets the new one pushed automatically
    before the first clipboard verb (the ship reaches the Air without anyone
    re-running install);
  * the input route answers clip_get with the text to the owner only and
    never logs it.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import re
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
SECRET = "p@ss \"wörd\" $(rm -rf ~) `x` ;\nline two"


@pytest.fixture(autouse=True)
def _db(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    dv.upsert_device("dev1", label="Air", owner_email=OWNER)
    dv.upsert_device("dev2", label="Other box", owner_email=OTHER)
    hv._VMS.clear()
    hv._STREAMS.clear()
    dc._SECRETS.clear()
    monkeypatch.setattr(hv, "CLIP_COPY_WAIT", 0)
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


class FakeMac:
    """Plays the Mac + the VM: homevm.sh verbs over a fake clipboard."""

    def __init__(self, script_sha: str = hv.HOST_SCRIPT_SHA):
        self.sha = script_sha
        self.part = ""
        self.clipboard = ""
        self.commands: list[str] = []
        self.refreshed = 0

    def __call__(self, command: str, timeout: int = 60) -> tuple[int, str]:
        self.commands.append(command)
        body = command.split("\n")[-1]
        if body.startswith("shasum"):
            return 0, f"{self.sha}  homevm.sh\n" if self.sha else ""
        if "base64 -D | tar -xzf -" in body:
            self.refreshed += 1
            self.sha = hv.HOST_SCRIPT_SHA
            return 0, f"{self.sha}  homevm.sh\n"
        args = shlex.split(body)
        verb = args[1]
        if self.sha != hv.HOST_SCRIPT_SHA and verb.startswith("clip"):
            return 2, '{"ok":false,"step":"usage","msg":"unknown: %s"}' % verb
        if verb == "clipput":
            if args[3:] == ["new"]:
                self.part = ""
            self.part += args[2]
            return 0, '{"ok":true,"step":"clipput","msg":"%d"}' % len(self.part)
        if verb == "clipset":
            self.clipboard, self.part = base64.b64decode(self.part).decode(), ""
            return 0, '{"ok":true,"step":"clipset","msg":"ok"}'
        if verb == "clipget":
            b = base64.b64encode(self.clipboard.encode()).decode()
            return 0, 'CLIP:%s\n{"ok":true,"step":"clipget","msg":"%d"}' % (b, len(b))
        if verb == "key" and args[2:] == ["ctrl+c"]:
            self.clipboard = "selected in the VM"
        return 0, '{"ok":true,"step":"%s","msg":"done"}' % verb

    def verbs(self) -> list[list[str]]:
        out = []
        for c in self.commands:
            body = c.split("\n")[-1]
            if "homevm.sh" in body.split(" ")[0]:
                out.append(shlex.split(body)[1:])
        return out


# --- the keyboard -----------------------------------------------------------

@pytest.mark.parametrize("key,mods,want", [
    ("F5", None, "F5"),
    ("F12", ["shift"], "shift+F12"),
    ("Insert", None, "Insert"),
    ("/", ["ctrl"], "ctrl+slash"),
    ("T", ["meta", "shift"], "ctrl+shift+T"),
    ("t", ["ctrl", "shift"], "ctrl+shift+t"),
    (".", ["alt"], "alt+period"),
    ("+", ["ctrl"], "ctrl+plus"),
    ("\\", ["ctrl"], "ctrl+backslash"),
    ("[", ["ctrl"], "ctrl+bracketleft"),
    ("-", ["ctrl"], "ctrl+minus"),
    ("ArrowLeft", ["alt"], "alt+Left"),
])
def test_wider_keys_map_to_fixed_keysyms(key, mods, want):
    mac = FakeMac()
    vm = hv.HomeVM("dev1", OWNER, runner=mac, label="Air")
    hv.pane_input(vm, {"kind": "key", "key": key, "mods": mods})
    assert mac.verbs()[-1] == ["key", want]


@pytest.mark.parametrize("key", ["F13", "F0", "é", "ctrl+alt+Delete", "Return; reboot",
                                 "$(id)", "Super_L", "XF86PowerOff", "", "ab"])
def test_unknown_keys_are_refused(key):
    mac = FakeMac()
    vm = hv.HomeVM("dev1", OWNER, runner=mac, label="Air")
    with pytest.raises(ValueError):
        hv.pane_input(vm, {"kind": "key", "key": key})
    assert mac.commands == []


def test_every_pane_key_passes_the_keysym_check():
    for k in hv.PANE_KEYS.values():
        assert hv._key(k) == k


# --- the clipboard ----------------------------------------------------------

def test_paste_to_vm_sets_the_clipboard_then_presses_ctrl_v():
    mac = FakeMac()
    vm = hv.HomeVM("dev1", OWNER, runner=mac, label="Air")
    out = hv.pane_input(vm, {"kind": "clip_set", "text": SECRET})
    assert out == {"ok": True, "step": "clip_set", "msg": f"{len(SECRET)} chars"}
    assert mac.clipboard == SECRET
    verbs = [v[0] for v in mac.verbs()]
    assert verbs == ["clipput", "clipset", "key"] and mac.verbs()[-1] == ["key", "ctrl+v"]


def test_set_only_does_not_paste():
    mac = FakeMac()
    vm = hv.HomeVM("dev1", OWNER, runner=mac, label="Air")
    hv.pane_input(vm, {"kind": "clip_set", "text": "abc", "paste": False})
    assert mac.clipboard == "abc"
    assert "key" not in [v[0] for v in mac.verbs()]


def test_long_text_goes_in_chunks_that_fit_one_secret():
    mac = FakeMac()
    vm = hv.HomeVM("dev1", OWNER, runner=mac, label="Air")
    text = "x" * 20_000 + "é"
    hv.pane_input(vm, {"kind": "clip_set", "text": text})
    puts = [v for v in mac.verbs() if v[0] == "clipput"]
    assert len(puts) > 1 and puts[0][2:] == ["new"] and all(len(p) == 2 for p in puts[1:])
    assert all(len(p[1]) <= hv.CLIP_CHUNK <= dc.MAX_CMD_LEN for p in puts)
    assert mac.clipboard == text


def test_clip_set_caps_and_refuses_empty():
    mac = FakeMac()
    vm = hv.HomeVM("dev1", OWNER, runner=mac, label="Air")
    with pytest.raises(ValueError):
        hv.pane_input(vm, {"kind": "clip_set", "text": "y" * (hv.CLIP_MAX_BYTES + 1)})
    with pytest.raises(ValueError):
        hv.pane_input(vm, {"kind": "clip_set", "text": ""})
    with pytest.raises(ValueError):
        hv.pane_input(vm, {"kind": "clip_set", "text": ["not", "text"]})
    assert not [v for v in mac.verbs() if v[0].startswith("clip")]


def test_copy_from_vm_presses_ctrl_c_then_reads():
    mac = FakeMac()
    vm = hv.HomeVM("dev1", OWNER, runner=mac, label="Air")
    mac.clipboard = "old clip"
    assert hv.pane_input(vm, {"kind": "clip_get"})["text"] == "old clip"
    out = hv.pane_input(vm, {"kind": "clip_get", "copy": True})
    assert out == {"ok": True, "step": "clip_get", "text": "selected in the VM"}
    v = mac.verbs()
    assert v[-2] == ["key", "ctrl+c"] and v[-1] == ["clipget"]
    hv.pane_input(vm, {"kind": "clip_get", "copy": True, "cut": True})
    assert mac.verbs()[-2] == ["key", "ctrl+x"]


def test_round_trip_both_ways():
    mac = FakeMac()
    vm = hv.HomeVM("dev1", OWNER, runner=mac, label="Air")
    hv.pane_input(vm, {"kind": "clip_set", "text": SECRET, "paste": False})
    assert hv.pane_input(vm, {"kind": "clip_get"})["text"] == SECRET


def test_a_stale_host_script_is_replaced_before_the_first_clip_verb():
    mac = FakeMac(script_sha="0" * 64)
    vm = hv.HomeVM("dev1", OWNER, runner=mac, label="Air")
    hv.pane_input(vm, {"kind": "clip_set", "text": "hi", "paste": False})
    assert mac.refreshed == 1 and mac.clipboard == "hi"
    # once per process: the next verb does not re-check
    n = len(mac.commands)
    hv.pane_input(vm, {"kind": "clip_get"})
    assert mac.refreshed == 1 and len(mac.commands) == n + 1
    # the pushed script is ours, and only the script
    # every command fits one terminal command; a script past that limit is
    # staged in pieces (printf ... > / >> .neo-assets.b64) and unpacked last
    end = next(i for i, c in enumerate(mac.commands) if "tar -xzf" in c)
    push = mac.commands[end]
    m = re.search(r"printf %s (\S+) \|", push)
    if m:
        blob = m.group(1)
    else:
        staged = [c for c in mac.commands[:end] if hv._ASSET_STAGE in c]
        assert staged and ">>" not in staged[0]
        blob = "".join(re.search(r"printf %s (\S+) >", c).group(1) for c in staged)
    assert all(len(c) < dc.MAX_CMD_LEN for c in mac.commands)
    import io
    import tarfile
    with tarfile.open(fileobj=io.BytesIO(base64.b64decode(blob))) as tf:
        assert tf.getnames() == ["homevm.sh"]
        data = tf.extractfile("homevm.sh").read()
    assert hashlib.sha256(data).hexdigest() == hv.HOST_SCRIPT_SHA


def test_a_current_host_script_is_left_alone():
    mac = FakeMac()
    vm = hv.HomeVM("dev1", OWNER, runner=mac, label="Air")
    hv.pane_input(vm, {"kind": "clip_get"})
    assert mac.refreshed == 0


def test_host_script_has_the_clip_verbs_and_installs_xclip_idempotently():
    sh = (hv.ASSETS / "homevm.sh").read_text()
    for verb in ("clipput)", "clipset)", "clipget)"):
        assert verb in sh
    assert "command -v xclip >/dev/null ||" in sh           # install only when missing
    assert 'g bash -c "$XCLIP"' in sh                       # ensure installs it too
    assert "xclip" in (hv.ASSETS / "neo-vm.yaml").read_text()   # and new VMs ship it


# --- the real transport: nothing of the text lands in state.db ----------------

def _fake_desktop(stop: threading.Event, mac: FakeMac, seen: list[str]):
    while not stop.is_set():
        for c in dc.claim("dev1"):
            seen.append(c["command"])
            code, out = mac(c["command"])
            dc.report("dev1", c["id"], chunk=out, done=True, exit_code=code)
        time.sleep(0.01)


def test_clipboard_text_never_lands_in_state_db_either_way():
    _terminal_on()
    mac = FakeMac()
    stop, seen = threading.Event(), []
    t = threading.Thread(target=_fake_desktop, args=(stop, mac, seen), daemon=True)
    t.start()
    try:
        vm = hv.HomeVM("dev1", OWNER, label="Air")
        hv.pane_input(vm, {"kind": "clip_set", "text": SECRET, "paste": False})
        b64 = base64.b64encode(SECRET.encode()).decode()
        assert mac.clipboard == SECRET
        put = next(c for c in seen if "clipput" in c)
        assert b64 not in put[:120]                      # Neo Desktop's log line
        assert b64 not in _all_db_text() and SECRET not in _all_db_text()

        mac.clipboard = "VM SIDE SECRET"
        assert hv.pane_input(vm, {"kind": "clip_get"})["text"] == "VM SIDE SECRET"
        got_b64 = base64.b64encode(b"VM SIDE SECRET").decode()
        assert got_b64 not in _all_db_text()            # the clipget row is gone
    finally:
        stop.set()
        t.join(1)


# --- the route ----------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.web.routes import devices as routes

    who = {"email": OWNER}
    monkeypatch.setattr(routes, "_user_from_session", lambda req: dict(who))
    monkeypatch.setattr(routes, "_is_super", lambda req, email: False)
    app = FastAPI()
    routes.register_router(app)
    c = TestClient(app)
    c.who = who
    return c


class _Stream:
    def touch(self):
        pass


def test_route_returns_clip_text_to_the_owner_and_never_logs_it(client, monkeypatch, caplog):
    _terminal_on()
    monkeypatch.setattr(hv, "frame_stream", lambda vm: _Stream())
    mac = FakeMac()
    real = hv.owned_vm

    def owned(who, dev):
        vm, why = real(who, dev)
        if vm is not None:
            vm._run, vm._real = mac, False
        return vm, why

    monkeypatch.setattr(hv, "owned_vm", owned)

    # The device lookup opens its own SQLite connection per call. In the full
    # CI suite a thread leaked by an earlier test can run DDL on whatever
    # NEO_STATE_DB points at, and a SELECT then fails with
    # "database schema has changed", which owned_vm reports as "no such
    # device" (CI run 50541447228; 1 in 23 recent runs). This test
    # is about the clipboard route, so retry ONLY that transient error. A real
    # "not found" still returns None and still fails the test.
    import sqlite3
    real_find = dv.find_device

    def find_device(who, dev):
        for attempt in range(3):
            try:
                return real_find(who, dev)
            except sqlite3.OperationalError as e:
                if "schema has changed" not in str(e) or attempt == 2:
                    raise
                time.sleep(0.05)

    monkeypatch.setattr(dv, "find_device", find_device)
    caplog.set_level(logging.DEBUG)
    r = client.post("/api/devices/dev1/vm/input", json={"kind": "clip_set", "text": SECRET})
    assert r.status_code == 200 and r.json() == {"ok": True} and mac.clipboard == SECRET
    r = client.post("/api/devices/dev1/vm/input", json={"kind": "clip_get"})
    assert r.json() == {"ok": True, "text": SECRET}
    r = client.post("/api/devices/dev1/vm/input", json={"kind": "clip_set", "text": "z" * 100_001})
    assert r.status_code == 400 and "z" * 20 not in r.text
    assert SECRET not in caplog.text and "wörd" not in caplog.text

    # not the owner: nothing either way
    client.who["email"] = OTHER
    assert client.post("/api/devices/dev1/vm/input", json={"kind": "clip_get"}).status_code == 404
