"""The home VM capability: an app drives a plain browser in a VM on
the requester's own Mac by screenshots and mouse/keyboard only.

What these pin:
  * every VM step is ONE fixed verb of homevm.sh with each argument shell-
    quoted, typed text travels base64 and is never echoed back;
  * the computer-toolset loop maps every member to a verb, echoes
    ``toolset_name`` on each result, and stops a turn at its first failure;
  * the sandbox gets a loopback door with a fixed verb list: no device id,
    no terminal, ``open`` held to the app's own domains;
  * the entitlement is declared + granted, pinned to a device the requester
    OWNS, and refused in words that name the fix otherwise.
"""
from __future__ import annotations

import base64
import importlib
import io
import json
import shlex
import subprocess
import sys
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import home_vm as hv  # noqa: E402

ALEX = "alex@example.com"
HARP = "harp@example.com"
JPEG = b"\xff\xd8\xff\xe0fakejpeg"


class FakeDevice:
    """Stands in for Neo Desktop's terminal: records commands, answers like
    homevm.sh does."""

    def __init__(self, fail_on: str | None = None):
        self.commands: list[str] = []
        self.fail_on = fail_on

    def __call__(self, command: str, timeout: int):
        self.commands.append(command)
        argv = shlex.split(command)
        verb = argv[1] if len(argv) > 1 else ""
        if verb == self.fail_on:
            return 1, '{"ok":false,"step":"%s","msg":"xdotool: boom"}\n' % verb
        if verb == "shot":
            return 0, "JPEG:" + base64.b64encode(JPEG).decode() + "\n"
        if verb == "where":
            return 0, '{"ok":true,"step":"where","msg":"X=12 Y=34 SCREEN=0"}\n'
        return 0, '{"ok":true,"step":"%s","msg":"done"}\n' % verb

    def argv(self, i: int = -1) -> list[str]:
        return shlex.split(self.commands[i])


@pytest.fixture()
def vm():
    dev = FakeDevice()
    return hv.HomeVM("paired-air", ALEX, runner=dev, label="Air"), dev


# --- the verbs ------------------------------------------------------------

def test_each_step_is_one_quoted_verb_of_the_host_script(vm):
    v, dev = vm
    v.click(100, 200)
    assert dev.argv() == ["~/.neo/homevm/homevm.sh", "click", "100", "200", "1", "1"]
    v.click(5, 6, 2, 3, "ctrl+shift")
    assert dev.argv()[-1] == "ctrl+shift"
    v.key("ctrl+l")
    v.scroll("down", 4)
    assert dev.argv() == ["~/.neo/homevm/homevm.sh", "scroll", "down", "4"]


def test_typed_text_travels_base64_so_no_character_is_shell(vm):
    v, dev = vm
    v.type("pa$$ `rm -rf ~`; 'x'")
    arg = dev.argv()[2]
    assert base64.b64decode(arg).decode() == "pa$$ `rm -rf ~`; 'x'"
    assert "rm" not in dev.commands[-1]


@pytest.mark.parametrize("bad", ["ctrl+l; rm -rf ~", "$(id)", "a b", "x" * 60])
def test_a_key_that_is_not_a_keysym_never_reaches_the_device(vm, bad):
    v, dev = vm
    with pytest.raises(ValueError):
        v.key(bad)
    assert dev.commands == []


def test_coordinates_are_clamped_to_the_screen(vm):
    v, dev = vm
    v.click(-50, 99999)
    assert dev.argv()[2:4] == ["0", str(hv.SCREEN[1] - 1)]


def test_open_takes_only_an_http_url(vm):
    v, dev = vm
    v.open("https://photos.google.com/")
    for bad in ("file:///etc/passwd", "javascript:alert(1)", "https://x.com/$(id)"):
        with pytest.raises(ValueError):
            v.open(bad)
    assert len(dev.commands) == 1


def test_screenshot_decodes_the_jpeg_line(vm):
    v, _ = vm
    assert v.screenshot() == JPEG


def test_a_failed_step_raises_with_the_devices_words():
    v = hv.HomeVM("paired-air", ALEX, runner=FakeDevice(fail_on="click"), label="Air")
    with pytest.raises(hv.HomeVMError, match="click on Air: xdotool: boom"):
        v.click(1, 1)


def test_install_ships_both_assets_and_runs_install():
    dev = FakeDevice()
    hv.HomeVM("paired-air", ALEX, runner=dev).install()
    cmd = dev.commands[-1]
    assert cmd.endswith("./homevm.sh install") and "base64 -D | tar -xzf -" in cmd
    with tarfile.open(fileobj=io.BytesIO(hv.asset_tarball())) as tf:
        assert sorted(tf.getnames()) == ["homevm.sh", "neo-vm.yaml"]


def test_every_asset_push_fits_one_terminal_command(monkeypatch):
    """device_control.enqueue refuses a command over MAX_CMD_LEN; homevm.sh +
    neo-vm.yaml outgrew one command, so a big blob is staged in
    pieces and must reassemble to exactly the tarball."""
    import re
    import time
    from neo.core.device_control import MAX_CMD_LEN
    now = time.time()   # the tarball names the second it was made in
    monkeypatch.setattr(time, "time", lambda: now)
    dev = FakeDevice()
    hv.HomeVM("paired-air", ALEX, runner=dev).install()
    assert all(len(c) <= MAX_CMD_LEN for c in dev.commands)
    last = dev.commands[-1]
    m = re.search(r"printf %s (\S+) \|", last)
    if m:
        blob = m.group(1)
    else:
        staged = dev.commands[:-1]
        assert staged and all(hv._ASSET_STAGE in c for c in staged)
        assert " > " in staged[0] and all(" >> " in c for c in staged[1:])
        blob = "".join(re.search(r"printf %s (\S+) >", c).group(1) for c in staged)
        assert f"cat {hv._ASSET_STAGE} | base64 -D | tar -xzf -" in last
    assert base64.b64decode(blob) == hv.asset_tarball()


def test_the_host_script_parses_and_ships_no_secret():
    sh = hv.ASSETS / "homevm.sh"
    subprocess.run(["bash", "-n", str(sh)], check=True)
    text = sh.read_text() + (hv.ASSETS / "neo-vm.yaml").read_text()
    assert "remote-debugging" not in text, "the VM browser must stay unattached"
    assert "127.0.0.1" in (hv.ASSETS / "neo-vm.yaml").read_text(), "VNC stays loopback"


@pytest.mark.parametrize("genuine", [True, False])
def test_only_the_published_lima_is_unpacked(tmp_path, genuine):
    """Run for real, with stand-ins for the network and the Mac's own programs."""
    import hashlib
    import re
    import tarfile as tf
    home, bin_ = tmp_path / "home", tmp_path / "bin"
    vm = home / ".neo" / "homevm"
    vm.mkdir(parents=True)
    bin_.mkdir()
    ran = tmp_path / "ran"
    limactl = tmp_path / "limactl"
    limactl.write_text(f"#!/bin/bash\necho \"$1\" >> {ran}\n")
    limactl.chmod(0o755)
    with tf.open(tmp_path / "served.tgz", "w:gz") as t:
        t.add(limactl, "bin/limactl")
    text = (hv.ASSETS / "homevm.sh").read_text()
    pinned = re.search(r"SUM=([0-9a-f]{64})\n", text)[1]
    if genuine:     # the real file is 30 MB: stand in for it, hash and all
        text = text.replace(pinned, hashlib.sha256((tmp_path / "served.tgz").read_bytes()).hexdigest())
    (vm / "homevm.sh").write_text(text)
    (vm / "neo-vm.yaml").write_text("cpus: 4\nmemory: \"6GiB\"\n")
    for name, body in {
            "curl": f'while [ $# -gt 1 ]; do [ "$1" = -o ] && O=$2; shift; done; echo "$1" > {tmp_path}/url; cp {tmp_path}/served.tgz "$O"',
            "shasum": 'shift 2; sha256sum "$@"', "xattr": ":", "launchctl": ":", "sysctl": "echo 4"}.items():
        (bin_ / name).write_text(f"#!/bin/bash\n{body}\n")
        (bin_ / name).chmod(0o755)
    tmp = tmp_path / "tmp"
    tmp.mkdir()
    r = subprocess.run(["bash", str(vm / "homevm.sh"), "install"], capture_output=True, text=True, timeout=60,
                       env={"HOME": str(home), "PATH": f"{bin_}:/usr/bin:/bin", "TMPDIR": str(tmp)})
    said = json.loads(r.stdout.strip().splitlines()[-1])
    assert re.search(r"/releases/download/v[\d.]+/lima-[\d.]+-Darwin-arm64\.tar\.gz$",
                     (tmp_path / "url").read_text().strip()), "one named release, never the latest"
    assert said["ok"] is genuine, said
    assert not list(tmp.iterdir()), "the download is not left behind"
    if genuine:
        assert "start" in ran.read_text()
    else:
        assert r.returncode == 1 and "not the file its makers published" in said["msg"]
        assert not ran.exists() and not (vm / "lima").exists()


# --- the computer-toolset loop ------------------------------------------

def _resp(content, stop="tool_use"):
    return {"content": content, "stop_reason": stop}


def _use(i, name, **inp):
    return {"type": "tool_use", "id": f"tu{i}", "name": name, "input": inp,
            "toolset_name": "computer"}


def test_the_pilot_maps_members_to_verbs_and_echoes_the_toolset(vm):
    v, dev = vm
    turns = [
        _resp([_use(1, "left_click", coordinate=[10, 20]),
               _use(2, "type", text="receipts"),
               _use(3, "key", text="Return"),
               _use(4, "double_click", coordinate=[5, 5]),
               _use(5, "scroll", scroll_direction="down", scroll_amount=2,
                    coordinate=[700, 400]),
               _use(6, "screenshot")]),
        _resp([{"type": "text", "text": "Album has 12 items."}], stop="end_turn"),
    ]
    sent = []

    def create(**kw):
        sent.append(json.loads(json.dumps(kw)))
        return turns[len(sent) - 1]

    out = hv.pilot(v, "count the album", requester=ALEX, create=create)
    assert out == {"ok": True, "text": "Album has 12 items.", "steps": 6,
                   "needs_human": False}
    first = sent[0]
    assert first["model"] == "claude-opus-5-6"
    assert first["tools"][0]["type"] == "computer_toolset_20260801"
    assert first["messages"][0]["content"][1]["type"] == "image"
    results = sent[1]["messages"][-1]["content"]
    assert all(r["toolset_name"] == "computer" for r in results)
    assert [r["tool_use_id"] for r in results] == [f"tu{i}" for i in range(1, 7)]
    assert results[-1]["content"][0]["type"] == "image"
    verbs = [shlex.split(c)[1] for c in dev.commands]
    assert verbs == ["shot", "click", "type", "key", "click", "move", "scroll", "shot"]


def test_a_failure_stops_the_rest_of_that_turn():
    dev = FakeDevice(fail_on="click")
    v = hv.HomeVM("paired-air", ALEX, runner=dev)
    sent = []
    turns = [_resp([_use(1, "left_click", coordinate=[1, 1]), _use(2, "type", text="x")]),
             _resp([{"type": "text", "text": "gave up"}], stop="end_turn")]

    def create(**kw):
        sent.append(json.loads(json.dumps(kw)))
        return turns[len(sent) - 1]

    hv.pilot(v, "g", requester=ALEX, create=create)
    res = sent[1]["messages"][-1]["content"]
    assert res[0]["is_error"] and "boom" in res[0]["content"][0]["text"]
    assert res[1]["is_error"] and res[1]["content"][0]["text"].startswith("Not executed")
    assert "type" not in [shlex.split(c)[1] for c in dev.commands]


def test_needs_human_is_reported_not_guessed(vm):
    v, _ = vm
    out = hv.pilot(v, "g", requester=ALEX, create=lambda **k: _resp(
        [{"type": "text", "text": "NEEDS_HUMAN: Google asks for a password"}],
        stop="end_turn"))
    assert out["needs_human"] and not out["ok"]


# --- the sandbox's door --------------------------------------------------

def _post(url, verb, body):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(f"{url}/{verb}", data=json.dumps(body).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_the_relay_is_a_fixed_door(vm):
    v, dev = vm
    with hv.VmRelay(v, domains={"google.com"}, requester=ALEX) as relay:
        assert relay.url.startswith("http://127.0.0.1:")
        assert _post(relay.url, "click", {"x": 3, "y": 4})[0] == 200
        assert _post(relay.url, "open", {"url": "https://photos.google.com/"})[0] == 200
        code, out = _post(relay.url, "open", {"url": "https://evil.example/"})
        assert code == 400 and "outside this app's domains" in out["error"]
        assert _post(relay.url, "terminal", {"cmd": "id"})[0] == 400
        assert _post(relay.url, "key", {"keys": ["ctrl+l; id"]})[0] == 400
    assert [shlex.split(c)[1] for c in dev.commands] == ["click", "open"]


def test_no_vm_means_no_door():
    with hv.VmRelay(None) as relay:
        assert relay.url == ""


def test_the_harness_client_speaks_to_the_relay(vm):
    v, dev = vm
    from neo.domain import app_harness as h
    with hv.VmRelay(v, domains={"google.com"}, requester=ALEX,
                    pilot_fn=lambda vm, goal, **k: {"ok": True, "text": goal}) as relay:
        c = h.VM(relay.url, "Air")
        assert c.screenshot() == JPEG
        c.double_click(9, 9)
        c.key("Return")
        assert c.pilot("hello")["text"] == "hello"
        with pytest.raises(RuntimeError, match="outside"):
            c.open("https://evil.example/")
    assert shlex.split(dev.commands[1])[1:5] == ["click", "9", "9", "2"]


# --- which device ---------------------------------------------------------

AIR = {"device_id": "paired-air", "label": "Alex's MacBook Air", "owner_email": ALEX}


def test_for_run_needs_a_pin_and_an_owned_device(monkeypatch):
    from neo.core import devices as dv
    monkeypatch.setattr(dv, "find_device",
                        lambda who, ref: dict(AIR) if ref in ("paired-air", "Air") else None)
    from neo.domain import vm_pool
    monkeypatch.setattr(vm_pool, "devices", lambda who: [])
    vm, why = hv.for_run(ALEX, {})
    assert vm is None and "none of your devices runs one" in why
    vm, why = hv.for_run(ALEX, {"device": "nope"})
    assert vm is None and "no device 'nope'" in why
    vm, why = hv.for_run(HARP, {"device": "paired-air"})
    assert vm is None and "not yours" in why
    vm, why = hv.for_run(ALEX, {"device": "paired-air"}, task_number=7)
    assert why is None and vm.device_id == "paired-air" and vm.task_number == 7


# --- the entitlement, end to end through the runner ------------------------

@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("NEO_VM_LEASE_DIR", str(tmp_path / "leases"))
    monkeypatch.setenv("ECHO_APP_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("NEO_HOME", str(_REPO))
    from neo.domain import app_automations, app_egress_proxy, app_runner
    from neo.domain import org_apps
    from neo.core import org_config
    org_config.ensure_table()           # as on every install: no script starts without Neo's settings
    for m in (org_apps, app_automations, app_egress_proxy, app_runner):
        importlib.reload(m)
    monkeypatch.setattr(org_apps, "_is_super", lambda e: e == ALEX)
    monkeypatch.setattr(org_apps, "_is_org_member", lambda e: e == ALEX)
    monkeypatch.setattr(org_apps, "_role_of", lambda e: "member")
    org_apps.add_app({"slug": "gphotos", "display_name": "Google Photos",
                      "kind": "browser_session", "identity_mode": "personal",
                      "login_url": "https://photos.google.com/",
                      "device": "paired-air", "permissions": ["home_vm"]},
                     created_by=ALEX)
    from neo.domain import browser_rule   # the person's yes: test_browser_rule.py
    monkeypatch.setattr(browser_rule, "app_may_run", lambda *a, **k: None)
    app_automations.set_automation("gphotos", "def run(app):\n    return 1\n", actor=ALEX)
    from neo.core import connections
    monkeypatch.setattr(connections, "credentials_for",
                        lambda *a, **k: SimpleNamespace(available=False, token_path=None,
                                                        deny_reason="none"))
    return SimpleNamespace(org_apps=org_apps, runner=app_runner, tmp=tmp_path)


def test_home_vm_is_in_the_closed_vocabulary():
    from neo.domain import org_apps
    assert "home_vm" in org_apps.PERMISSIONS
    assert "your own Mac" in org_apps.PERMISSIONS["home_vm"]


def test_an_ungranted_home_vm_is_refused_with_the_fix(world):
    r = world.runner.run("gphotos", requester=ALEX, launcher=lambda a: None)
    assert not r.ok and r.status == "refused"
    assert "grant_permission('gphotos', 'home_vm'" in r.error


def test_a_granted_run_gets_the_door_and_nothing_else(world, monkeypatch):
    world.org_apps.grant_permission("gphotos", "home_vm", actor=ALEX)
    dev = FakeDevice()
    monkeypatch.setattr(hv, "for_run", lambda who, spec, **k: (
        hv.HomeVM("paired-air", who, runner=dev, label="Alex's MacBook Air"), None))
    seen = {}

    def launch(argv):
        run_dir = Path([a for a in argv if a.startswith("BindPaths=")][0].split("=", 1)[1])
        seen["run"] = json.loads((run_dir / "run.json").read_text())
        # what a script would do: one step through the door it was handed
        code, _ = _post(seen["run"]["vm"]["url"], "click", {"x": 1, "y": 2})
        seen["code"] = code
        (run_dir / "result.json").write_text(json.dumps(
            {"ok": True, "result": 1, "cards": [], "log": []}))
        return SimpleNamespace(returncode=0, stderr="")

    assert world.runner.run("gphotos", requester=ALEX, task_number=4342, launcher=launch).ok
    vm = seen["run"]["vm"]
    assert set(vm) == {"url", "label"} and vm["label"] == "Alex's MacBook Air"
    assert "paired-air" not in json.dumps(seen["run"]["vm"])
    assert seen["code"] == 200 and shlex.split(dev.commands[0])[1] == "click"


def test_a_granted_run_with_no_reachable_vm_is_refused(world, monkeypatch):
    world.org_apps.grant_permission("gphotos", "home_vm", actor=ALEX)
    monkeypatch.setattr(hv, "for_run", lambda *a, **k: (None, "no device 'x'"))
    r = world.runner.run("gphotos", requester=ALEX, task_number=4342, launcher=lambda a: None)
    assert not r.ok and "cannot reach its home VM: no device 'x'" in r.error


# --- the door never hangs up -----------------------------------


def test_an_unexpected_error_answers_502_with_its_class(vm):
    """A pilot error the relay did not anticipate (the seat's 429 was one)
    used to drop the socket, and the app saw only RemoteDisconnected."""
    v, _ = vm

    def boom(vm, goal, **k):
        raise RuntimeError("model said no")
    with hv.VmRelay(v, domains={"google.com"}, requester=ALEX, pilot_fn=boom) as relay:
        code, out = _post(relay.url, "pilot", {"goal": "look"})
    assert code == 502 and out["ok"] is False
    assert out["error"] == "RuntimeError: model said no"


def test_a_refused_pilot_model_call_reads_as_a_home_vm_error(vm, monkeypatch):
    v, _ = vm
    from neo.core import intelligence as intel

    class _Refused(Exception):
        status_code = 429
        body = {"type": "error", "error": {"type": "rate_limit_error", "message": "Error"}}

    def _create(*a, **k):
        raise _Refused("Error code: 429")
    monkeypatch.setattr(intel, "_cached", lambda *a, **k: (object(), SimpleNamespace(reason="ok")))
    monkeypatch.setattr(intel, "_create", _create)
    with pytest.raises(hv.HomeVMError, match="pilot model call refused: 429 rate_limit_error"):
        hv.pilot(v, "look", requester=ALEX)


# App runs need the dedicated sandbox user; CI has none.
pytestmark = pytest.mark.usefixtures("sandbox_user")
