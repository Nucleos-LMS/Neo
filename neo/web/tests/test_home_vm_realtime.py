"""The home VM's realtime link.

The VM must always show the full screen and respond in real time to mouse and
keyboard. Steps used to be one
terminal command each (state.db row, long-poll, limactl shell): seconds per
click. Now an agent inside the VM holds one WebSocket out to Neo.

What these pin, end to end where it matters:
  * the REAL agent (home_vm_assets/vm_agent.py, its own RFC 6455 client) talks
    to the REAL server half (home_vm_link.serve under uvicorn), and HomeVM's
    verbs ride it through the loopback door with NO terminal command (so no
    device_commands write) and a round trip well under 300 ms;
  * frames are the whole display (the agent shoots the root window) and come
    back byte-exact;
  * a bad agent token gets no link; a dropped agent falls back to the
    terminal; a step that reached the agent and timed out is NOT replayed on
    the terminal unless it is harmless to repeat;
  * the agent redials when its socket goes quiet, including a wall-clock
    jump (a Mac waking from sleep);
  * install_agent fits Neo Desktop's command cap, carries the token only as
    the withheld secret, stores only its hash; homevm.sh's ``agent`` verb
    writes the token 600 inside the VM and installs the unit;
  * a display bigger than the model's limit is scaled for the model and its
    coordinates are mapped back; the VM's 1440x900 is 1:1.
"""
from __future__ import annotations

import asyncio
import base64
import gzip
import importlib.util
import io
import json
import os
import shlex
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import home_vm as hv  # noqa: E402
from neo.domain import home_vm_link as hl  # noqa: E402

ASSETS = _REPO / "neo" / "domain" / "home_vm_assets"
DEVICE = "paired-test0123456789"
OWNER = "alex@example.com"


def _load_agent():
    spec = importlib.util.spec_from_file_location("neo_vm_agent_under_test",
                                                  ASSETS / "vm_agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


agent_mod = _load_agent()


def _frame(w: int = 1440, h: int = 900) -> bytes:
    """A JPEG-shaped frame (SOI + SOF0 + padding) that needs no PIL."""
    sof = b"\xff\xc0\x00\x11\x08" + h.to_bytes(2, "big") + w.to_bytes(2, "big") + b"\x03" + b"\x00" * 9
    return b"\xff\xd8" + sof + os.urandom(200_000) + b"\xff\xd9"


def _jpeg(w: int = 1440, h: int = 900) -> bytes:
    PIL = pytest.importorskip("PIL.Image")
    out = io.BytesIO()
    PIL.new("RGB", (w, h), (20, 120, 200)).save(out, "JPEG", quality=70)
    return out.getvalue()


@pytest.fixture
def linkdir(tmp_path, monkeypatch):
    d = tmp_path / "web-data"
    monkeypatch.setenv("NEO_HOMEVM_LINK_DIR", str(d))
    return d


class NoTerminal:
    """A terminal runner that must never be reached on the fast path."""

    def __init__(self):
        self.commands: list[str] = []

    def __call__(self, command, timeout):
        self.commands.append(command)
        argv = shlex.split(command)
        verb = argv[1] if len(argv) > 1 else ""
        if verb == "shot":
            return 0, "JPEG:" + base64.b64encode(b"\xff\xd8terminal").decode() + "\n"
        return 0, '{"ok":true,"step":"%s","msg":"via terminal"}\n' % verb


# ---------------------------------------------------------------------------
# a real server + a real agent

class Server:
    def __init__(self):
        uvicorn = pytest.importorskip("uvicorn")
        from starlette.applications import Starlette
        from starlette.routing import WebSocketRoute

        async def endpoint(ws):
            await hl.serve(ws)

        app = Starlette(routes=[WebSocketRoute(hl.AGENT_PATH, endpoint)])
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.server = uvicorn.Server(uvicorn.Config(
            app, host="127.0.0.1", port=self.port, log_level="warning", lifespan="off"))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.time() + 10
        while not self.server.started and time.time() < deadline:
            time.sleep(0.02)
        assert self.server.started
        self.url = f"ws://127.0.0.1:{self.port}{hl.AGENT_PATH}"

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=10)


@pytest.fixture
def server(linkdir):
    s = Server()
    yield s
    s.stop()


class FakeX:
    """Stands in for xdotool/ImageMagick inside the VM."""

    def __init__(self, jpeg: bytes, slow: dict | None = None):
        self.jpeg, self.calls, self.slow = jpeg, [], slow or {}

    def __call__(self, op, args):
        self.calls.append((op, list(args or [])))
        if op in self.slow:
            time.sleep(self.slow[op])
        if op == "shot":
            return "shot", f"{len(self.jpeg)} bytes", self.jpeg
        if op == "type":
            return "type", "%d chars" % len(base64.b64decode(args[0]).decode()), None
        if op == "where":
            return "where", "X=7 Y=9 SCREEN=0 WINDOW=1", None
        if op == "key":
            agent_mod._keyname(args[0])
        return op, "done", None


class Agent:
    def __init__(self, url, token, fake, monkeypatch):
        monkeypatch.setattr(agent_mod, "run_op", fake)
        monkeypatch.setattr(agent_mod, "screen_size", lambda: [1440, 900])
        self.ws = agent_mod.WS(url, token)
        self.error = None
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _run(self):
        try:
            agent_mod.session(self.ws)
        except Exception as e:  # noqa: BLE001
            self.error = e

    def stop(self):
        try:
            self.ws.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.thread.join(timeout=5)


def _wait(pred, secs=5.0):
    deadline = time.time() + secs
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def _linked(timeout=5.0):
    return _wait(lambda: (hl.link_info(DEVICE) or {}).get("screen") == [1440, 900], timeout)


def test_steps_ride_the_agent_not_the_terminal(server, monkeypatch, linkdir):
    token = hl.mint(DEVICE, OWNER)
    frame = _frame()
    fake = FakeX(frame)
    agent = Agent(server.url, token, fake, monkeypatch)
    try:
        assert _linked(), "the agent never registered its link"
        term = NoTerminal()
        vm = hv.HomeVM(DEVICE, OWNER, runner=term, link=hl.call)

        shot = vm.screenshot()
        assert shot == frame, "the frame must come back byte-exact"
        assert hv.jpeg_size(shot) == (1440, 900), "the WHOLE display, native size"
        assert vm.click(100, 200)["step"] == "click"
        assert vm.move(5, 6)["msg"] == "done"
        out = vm.type("hunter2 is not logged")
        assert out["msg"] == "21 chars" and "hunter2" not in json.dumps(out)
        assert vm.key("ctrl+l")["ok"]
        assert vm.scroll("down", 4)["ok"]
        assert vm.cursor() == (7, 9)
        vm.press(10, 10)
        vm.release(20, 20)
        assert vm.last_via == "agent"
        assert term.commands == [], "no terminal command = no device_commands row"
        ops = [c[0] for c in fake.calls]
        assert ops == ["shot", "click", "move", "type", "key", "scroll", "where",
                       "move", "mdown", "move", "mup"]
        # the typed text reached the VM base64, as the host script takes it
        assert base64.b64decode(fake.calls[3][1][0]).decode() == "hunter2 is not logged"

        # the latency the brief asks for, here on loopback (server + agent real)
        def ms(fn, n=15):
            ts = []
            for _ in range(n):
                t0 = time.perf_counter()
                fn()
                ts.append((time.perf_counter() - t0) * 1000)
            return sorted(ts)[n // 2]
        assert ms(lambda: vm.move(1, 1)) < 300
        assert ms(lambda: vm.screenshot()) < 300
    finally:
        agent.stop()


def test_link_file_is_private_and_goes_away_with_the_agent(server, monkeypatch, linkdir):
    token = hl.mint(DEVICE, OWNER)
    agent = Agent(server.url, token, FakeX(_frame()), monkeypatch)
    assert _linked()
    path = hl._link_file(DEVICE)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    tok_mode = stat.S_IMODE(hl._tokens_file().stat().st_mode)
    assert tok_mode == 0o600
    assert token not in hl._tokens_file().read_text(), "only the hash is stored"
    agent.stop()
    assert _wait(lambda: not path.exists()), "a gone agent must stop being advertised"
    # ...and HomeVM falls back to the terminal on its own
    term = NoTerminal()
    vm = hv.HomeVM(DEVICE, OWNER, runner=term, link=hl.call)
    assert vm.screenshot() == b"\xff\xd8terminal"
    assert vm.click(1, 1)["msg"] == "via terminal"
    assert vm.last_via == "terminal" and len(term.commands) == 2


def test_bad_token_gets_no_link(server, monkeypatch, linkdir):
    hl.mint(DEVICE, OWNER)
    with pytest.raises(ConnectionError):
        agent_mod.WS(server.url, "not-the-token")
    assert hl.link_info(DEVICE) is None


def test_a_reminted_token_locks_out_the_old_one(server, linkdir):
    old = hl.mint(DEVICE, OWNER)
    hl.mint(DEVICE, OWNER)
    with pytest.raises(ConnectionError):
        agent_mod.WS(server.url, old)


def test_the_door_refuses_a_wrong_door_token(server, monkeypatch, linkdir):
    token = hl.mint(DEVICE, OWNER)
    fake = FakeX(_frame())
    agent = Agent(server.url, token, fake, monkeypatch)
    try:
        assert _linked()
        info = hl.link_info(DEVICE)
        s = socket.create_connection(("127.0.0.1", info["port"]), timeout=3)
        s.sendall(json.dumps({"t": "guess", "op": "click", "args": ["1", "1"]}).encode() + b"\n")
        reply = json.loads(s.makefile("rb").readline())
        s.close()
        assert reply["err"] == "bad_token" and fake.calls == []
    finally:
        agent.stop()


def test_a_timed_out_click_is_never_replayed_on_the_terminal(server, monkeypatch, linkdir):
    token = hl.mint(DEVICE, OWNER)
    fake = FakeX(_frame(), slow={"click": 2.5, "shot": 2.5})
    agent = Agent(server.url, token, fake, monkeypatch)
    try:
        assert _linked()
        term = NoTerminal()

        def short(device_id, op, args, timeout):
            return hl.call(device_id, op, args, 1.0)

        vm = hv.HomeVM(DEVICE, OWNER, runner=term, link=short)
        with pytest.raises(hv.HomeVMError, match="did not answer"):
            vm.click(3, 3)
        assert term.commands == [], "a click that may have landed is not clicked twice"
        # a shot is harmless to repeat: it falls back
        assert vm.screenshot() == b"\xff\xd8terminal"
        assert len(term.commands) == 1
    finally:
        agent.stop()


def test_agent_errors_come_back_as_step_errors(server, monkeypatch, linkdir):
    token = hl.mint(DEVICE, OWNER)
    agent = Agent(server.url, token, FakeX(_frame()), monkeypatch)
    try:
        assert _linked()
        vm = hv.HomeVM(DEVICE, OWNER, runner=NoTerminal(), link=hl.call)
        with pytest.raises(hv.HomeVMError):
            # a keysym the agent itself refuses (HomeVM's own check is bypassed)
            vm._step("key", "bad key;rm")
    finally:
        agent.stop()


# ---------------------------------------------------------------------------
# the agent on its own

def test_ws_frame_roundtrip_and_masking():
    for n in (0, 5, 125, 126, 65535, 65536, 300_000):
        payload = os.urandom(n)
        f = agent_mod.frame(2, payload, key=b"\x01\x02\x03\x04")
        fin, op, got, used = agent_mod.parse(bytearray(f))
        assert (fin, op, got, used) == (True, 2, payload, len(f))
    assert agent_mod.parse(bytearray(b"\x82")) is None


def test_a_300k_frame_masks_fast():
    payload = os.urandom(300_000)
    t0 = time.perf_counter()
    agent_mod.frame(2, payload)
    assert time.perf_counter() - t0 < 0.1


class QuietWS:
    """A socket that never hears anything back."""

    def __init__(self):
        self.sent, self.closed = [], False
        self.sock = type("S", (), {"settimeout": lambda self, t: None})()

    def send_json(self, obj):
        self.sent.append(obj)

    def send(self, op, payload):
        pass

    def recv(self):
        time.sleep(0.01)
        return None

    def close(self):
        self.closed = True


def test_agent_redials_when_the_wall_clock_jumps(monkeypatch):
    """A Mac waking from sleep: the monotonic clock barely moved, the wall
    clock jumped. The session must end so main() redials."""
    monkeypatch.setattr(agent_mod, "screen_size", lambda: [1440, 900])
    walls = iter([1000.0, 1000.0, 1000.0] + [5000.0] * 1000)
    ws = QuietWS()
    with pytest.raises(ConnectionError, match="no traffic"):
        agent_mod.session(ws, clock=lambda: 1.0, wall=lambda: next(walls))
    assert ws.closed and ws.sent[0]["hello"] == 1


def test_agent_redials_when_quiet(monkeypatch):
    monkeypatch.setattr(agent_mod, "screen_size", lambda: None)
    t = iter(range(0, 10_000, 5))
    ws = QuietWS()
    with pytest.raises(ConnectionError):
        agent_mod.session(ws, clock=lambda: float(next(t)), wall=lambda: 0.0)
    assert any("ping" in m for m in ws.sent), "it pings while waiting"


def test_agent_refuses_shell_shaped_keys_and_urls():
    with pytest.raises(ValueError):
        agent_mod._keyname("ctrl+l; rm -rf ~")
    with pytest.raises(ValueError):
        agent_mod.run_op("open", ["file:///etc/passwd"])
    with pytest.raises(ValueError):
        agent_mod.run_op("rm", [])


def test_the_agent_shoots_the_root_window(monkeypatch):
    seen = []
    monkeypatch.setattr(agent_mod, "_x", lambda *a, **k: seen.append(a) or b"\xff\xd8x")
    agent_mod.run_op("shot", [])
    assert seen[0][:4] == ("import", "-silent", "-window", "root")


def test_agent_ops_match_the_server_and_homevm():
    assert set(agent_mod.OPS) == set(hl.OPS) == set(hv.FAST_OPS)


# ---------------------------------------------------------------------------
# install

def test_install_agent_fits_the_command_cap_and_withholds_the_token(linkdir):
    from neo.core.device_control import MAX_CMD_LEN, SECRET_SLOT
    seen: list[str] = []

    class Dev:
        def __call__(self, command, timeout):
            seen.append(command)
            if "./homevm.sh agent" in command:
                return 0, '{"ok":true,"step":"agent","msg":"neo-agent active"}\n'
            return 0, '{"ok":true,"step":"assets","msg":"ok"}\n'

    vm = hv.HomeVM(DEVICE, OWNER, runner=Dev())
    out = vm.install_agent(url="wss://neo.example.com/ws/homevm/agent")
    assert out["ok"]
    # the assets ride one command, or (past MAX_CMD_LEN) staged pieces plus
    # an unpack; the agent + token always ride the last command
    assets, agent_cmd = seen[:-1], seen[-1]
    assert all(len(c) <= MAX_CMD_LEN for c in assets)
    if len(assets) == 1:
        tar_b64 = shlex.split(assets[0].split("printf %s ", 1)[1])[0]
    else:
        assert "| base64 -D | tar -xzf -" in assets[-1]
        tar_b64 = "".join(shlex.split(c.split("printf %s ", 1)[1])[0] for c in assets[:-1])
    seen = [assets[-1], agent_cmd]
    names = tarfile.open(fileobj=io.BytesIO(base64.b64decode(tar_b64))).getnames()
    assert "homevm.sh" in names
    # the second command, as the device receives it, carries the agent + token
    assert "./homevm.sh agent wss://neo.example.com/ws/homevm/agent " in seen[1]
    agent_b64 = shlex.split(seen[1].split("printf %s ", 1)[1])[0]
    assert gzip.decompress(base64.b64decode(agent_b64)) == (ASSETS / "vm_agent.py").read_bytes()
    token = shlex.split(seen[1])[-1]
    assert hl.identify(token) == {"device_id": DEVICE, "owner": OWNER}
    # the stored command (what device_commands would hold) is under the cap
    stored = hv._WITHHELD + seen[1].replace(shlex.quote(token), SECRET_SLOT)
    assert SECRET_SLOT in stored and token not in stored
    assert len(stored) <= MAX_CMD_LEN


def test_install_agent_refuses_a_shell_shaped_url(linkdir):
    vm = hv.HomeVM(DEVICE, OWNER, runner=NoTerminal())
    with pytest.raises(ValueError):
        vm.install_agent(url="wss://x.example.com/ws;reboot")


def test_homevm_sh_agent_verb_installs_inside_the_vm(tmp_path):
    """The host script's plumbing, with limactl and systemctl stubbed: the
    token lands 600 in the VM, the agent is copied, the unit is written."""
    home = tmp_path / "home"
    h = home / ".neo" / "homevm"
    (h / "lima" / "bin").mkdir(parents=True)
    bindir = tmp_path / "bin"
    bindir.mkdir()
    (h / "lima" / "bin" / "limactl").write_text(
        "#!/bin/bash\ncase \"$1\" in\n list) echo Running ;;\n"
        " shell) while [ \"$1\" != -- ]; do shift; done; shift; exec \"$@\" ;;\n"
        " --version) echo limactl stub ;;\nesac\n")
    (bindir / "systemctl").write_text(
        "#!/bin/bash\necho \"$@\" >> \"$HOME/systemctl.log\"\n"
        "[ \"$2\" = is-active ] && echo active\nexit 0\n")
    for p in (h / "lima" / "bin" / "limactl", bindir / "systemctl"):
        p.chmod(0o755)
    (h / "vm_agent.py").write_bytes((ASSETS / "vm_agent.py").read_bytes())
    env = {"HOME": str(home), "PATH": f"{bindir}:/usr/bin:/bin"}
    p = subprocess.run(["bash", str(ASSETS / "homevm.sh"), "agent",
                        "wss://neo.example.com/ws/homevm/agent", "tok-123"],
                       capture_output=True, text=True, env=env, timeout=60)
    last = hv._last_json(p.stdout)
    assert p.returncode == 0 and last and last["ok"], p.stdout + p.stderr
    envf = home / ".neo-vm" / "agent.env"
    assert stat.S_IMODE(envf.stat().st_mode) == 0o600
    assert agent_mod.load_env(str(envf)) == {
        "NEO_AGENT_URL": "wss://neo.example.com/ws/homevm/agent",
        "NEO_AGENT_TOKEN": "tok-123"}
    assert (home / ".neo-vm" / "agent.py").read_bytes() == (ASSETS / "vm_agent.py").read_bytes()
    unit = (home / ".config" / "systemd" / "user" / "neo-agent.service").read_text()
    assert "Restart=always" in unit and "agent.py" in unit
    assert "restart neo-agent" in (home / "systemctl.log").read_text()
    assert "tok-123" not in p.stdout


# ---------------------------------------------------------------------------
# the model's view of the screen

def test_the_vm_screen_is_one_to_one_for_the_model():
    v = hv.ModelView(hv.SCREEN)
    assert v.scale == 1.0 and v.to_screen(1439, 899) == (1439, 899)
    jpeg = _jpeg()
    assert v.image(jpeg) is jpeg


def test_a_big_screen_is_scaled_and_coordinates_map_back():
    v = hv.ModelView((3840, 2160))
    small = v.image(_jpeg(3840, 2160))
    w, h = hv.jpeg_size(small)
    assert max(w, h) <= hv.MODEL_MAX_EDGE
    assert v.to_screen(w - 1, h - 1)[0] in range(3830, 3841)
    assert v.to_model(*v.to_screen(1000, 500)) == (1000, 500)


def test_pilot_maps_model_coordinates_back(monkeypatch):
    clicks = []

    class VM:
        def click(self, x, y, n, b, m):
            clicks.append((x, y))

    v = hv.ModelView((3840, 2160))
    hv._act(VM(), "left_click", {"coordinate": [1288, 724]}, v)
    assert clicks == [v.to_screen(1288, 724)] and clicks[0][0] > 1288
