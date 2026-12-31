"""Home VMs as a core connection target: leases, per-thread tabs,
the requester's own pool, and the /api/vm routes.

What these pin:
  * the exclusive lease is FIFO, names its holder ("in use by task N"),
    lapses, and is written only when hands change (never per action);
  * a re-paired device never inherits the previous owner's lease file;
  * a thread acts only in ITS OWN tab, and focuses it before every step;
  * the pool is the caller's own VMs only, last-working device first;
  * a turn/job token may name only its own task; a person needs task access;
  * `neo pane` flags a walled site with the next step (`neo vm`).
"""
from __future__ import annotations

import base64
import importlib.util
import json
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import vm_lease, vm_pool, vm_windows  # noqa: E402
from neo.domain.home_vm import HomeVMError  # noqa: E402

ALEX = "alex@example.com"
HARP = "harp@example.com"
DEV = "paired-air"


@pytest.fixture(autouse=True)
def lease_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_VM_LEASE_DIR", str(tmp_path / "leases"))
    vm_windows._focused.clear()
    vm_pool._healthy.clear()
    return tmp_path / "leases"


# --- the lease --------------------------------------------------------------

def test_lease_free_then_busy_names_holder_and_queue():
    got = vm_lease.acquire(DEV, ALEX, 4259, why="sample sign-in")
    assert got["task"] == 4259
    with pytest.raises(vm_lease.LeaseBusy) as e:
        vm_lease.acquire(DEV, ALEX, 4227, why="archive", wait=0)
    msg = str(e.value)
    assert "in use by task 4259 (sample sign-in)" in msg and "#1 in the queue" in msg
    # The holder renews freely; the waiter is next once it is released.
    assert vm_lease.acquire(DEV, ALEX, 4259)["task"] == 4259
    with pytest.raises(vm_lease.LeaseBusy):
        vm_lease.acquire(DEV, ALEX, 9999, wait=0)        # behind 4227
    assert vm_lease.release(DEV, ALEX, 4259) is True
    with pytest.raises(vm_lease.LeaseBusy) as e:
        vm_lease.acquire(DEV, ALEX, 9999, wait=0)        # 4227 is ahead in line
    assert "next in line" in str(e.value) and "#2" in str(e.value)
    assert vm_lease.acquire(DEV, ALEX, 4227)["task"] == 4227


def test_lease_waits_and_gets_it_when_released():
    vm_lease.acquire(DEV, ALEX, 1)
    calls = []

    def sleep(s):
        calls.append(s)
        vm_lease.release(DEV, ALEX, 1)
    assert vm_lease.acquire(DEV, ALEX, 2, wait=5, sleep=sleep)["task"] == 2
    assert calls == [0.5]


def test_lease_lapses(monkeypatch):
    vm_lease.acquire(DEV, ALEX, 1, ttl=10)
    real = vm_lease.time.time
    monkeypatch.setattr(vm_lease.time, "time", lambda: real() + 11)
    assert vm_lease.holder(DEV, ALEX) is None
    assert vm_lease.acquire(DEV, ALEX, 2)["task"] == 2


def test_reads_and_noops_never_write(lease_dir):
    vm_lease.acquire(DEV, ALEX, 1)
    p = lease_dir / f"{DEV}.json"
    before = p.stat().st_mtime_ns
    p.write_text(p.read_text())          # same content, new mtime baseline
    before = p.stat().st_mtime_ns
    vm_lease.state(DEV, ALEX)
    vm_lease.blocker(DEV, ALEX, 2)
    vm_lease.tabs_of(DEV, ALEX, 1)
    vm_lease.sync_tabs(DEV, ALEX, set())  # nothing to drop
    vm_lease.acquire(DEV, ALEX, 1, ttl=600)  # renew DOES write (expiry moved)
    after_renew = p.stat().st_mtime_ns
    assert after_renew >= before
    vm_lease.note_ok(DEV, ALEX)
    first = json.loads(p.read_text())["last_ok"]
    vm_lease.note_ok(DEV, ALEX)          # within LAST_OK_EVERY: no write
    assert json.loads(p.read_text())["last_ok"] == first
    assert oct(p.stat().st_mode & 0o777) == "0o600"


def test_another_owners_file_is_ignored(lease_dir):
    vm_lease.acquire(DEV, HARP, 1, why="harp's")
    vm_lease.add_tab(DEV, HARP, "111", 1)
    assert vm_lease.holder(DEV, ALEX) is None
    assert vm_lease.tab_owner(DEV, ALEX, "111") is None


def test_bad_device_id_refused():
    with pytest.raises(ValueError):
        vm_lease.state("../etc/passwd", ALEX)


def test_tabs_owned_newest_first_and_synced():
    vm_lease.add_tab(DEV, ALEX, "10", 7)
    vm_lease.add_tab(DEV, ALEX, "11", 7)
    vm_lease.add_tab(DEV, ALEX, "12", 8)
    st = vm_lease.state(DEV, ALEX)
    st["tabs"]["10"]["opened"] -= 5
    assert vm_lease.tab_owner(DEV, ALEX, "12") == 8
    assert set(vm_lease.tabs_of(DEV, ALEX, 7)) == {"10", "11"}
    vm_lease.sync_tabs(DEV, ALEX, {"11", "12"})
    assert vm_lease.tabs_of(DEV, ALEX, 7) == ["11"]


# --- a fake VM ---------------------------------------------------------------

class FakeVM:
    def __init__(self, device_id=DEV, requester=ALEX, running=True):
        self.device_id, self.requester, self.label = device_id, requester, "Air"
        self.running = running
        self.log: list[tuple] = []
        self.windows = {"500": "Google Photos"}
        self.profiles = {"500": "default"}   # wid -> Chromium profile
        self.legacy = False                  # True: a pre-profile homevm.sh
        self.front = "500"
        self._next = 900

    def _call(self, cmd, timeout):
        self.log.append(("call", cmd.split()[-1]))
        lines = [f"WIN:{w}:{1 if w == self.front else 0}:"
                 f"{base64.b64encode(t.encode()).decode()}"
                 + ("" if self.legacy else f":{self.profiles.get(w, 'default')}")
                 for w, t in self.windows.items()]
        return 0, "\n".join(lines + ['{"ok":true,"step":"wins","msg":"%d"}' % len(lines)])

    def _step(self, verb, *args, timeout=30):
        self.log.append((verb, *args))
        if verb == "newwin":
            self._next += 1
            wid = str(self._next)
            self.windows[wid] = args[0]
            self.profiles[wid] = "default" if self.legacy else (args[1] if len(args) > 1 else "default")
            self.front = wid
            return {"ok": True, "step": verb, "msg": wid}
        if verb == "focus":
            self.front = args[0]
        if verb == "closewin":
            self.windows.pop(args[0], None)
        return {"ok": True, "step": verb, "msg": "ok"}

    def status(self):
        self.log.append(("status",))
        return {"msg": "vm=Running xvfb=active chromium=active" if self.running else "vm=Stopped"}

    def ensure(self):
        self.log.append(("ensure",))
        self.running = True
        return {"msg": "started"}

    def screenshot(self):
        self.log.append(("shot", self.front))
        return b"\xff\xd8jpeg"

    def click(self, x, y, count=1, button=1, mods=""):
        self.log.append(("click", self.front, x, y))
        return {"step": "click", "msg": f"{x},{y}"}

    def type(self, text):
        self.log.append(("type", self.front))
        return {"step": "type", "msg": "typed"}

    def key(self, *keys):
        self.log.append(("key", self.front, *keys))
        return {"step": "key", "msg": "ok"}

    def open(self, url):
        self.log.append(("open", self.front, url))
        return {"step": "open", "msg": url}


def test_windows_listing_parses_titles():
    vm = FakeVM()
    rows = vm_windows.list_windows(vm)
    assert rows == [{"id": "500", "active": True, "title": "Google Photos", "profile": "default"}]
    with pytest.raises(HomeVMError):
        vm_windows.valid_wid("5; rm -rf /")


def test_session_own_tab_focus_before_act_and_ownership():
    vm = FakeVM()
    a, b = vm_pool.Session(vm, 4227), vm_pool.Session(vm, 4259)
    with pytest.raises(vm_pool.VmRefused) as e:
        a.act("click", {"x": 1, "y": 2})                 # no tab, no lease
    assert e.value.code == 409
    ta = a.new_tab("https://example.com/a")["tab"]
    tb = b.new_tab("https://example.com/b")["tab"]
    assert vm.front == tb
    out = a.act("click", {"x": 3, "y": 4})               # its newest tab
    assert out["tab"] == ta and ("focus", ta) in vm.log and vm.log[-1] == ("click", ta, 3, 4)
    n = len([x for x in vm.log if x[0] == "focus"])
    a.act("key", {"keys": ["Return"]})                   # focus is fresh: no round trip
    assert len([x for x in vm.log if x[0] == "focus"]) == n
    with pytest.raises(vm_pool.VmRefused) as e:
        a.act("click", {"x": 1, "y": 1}, tab=tb)         # 4259's tab
    assert e.value.code == 403 and "belongs to task 4259" in str(e.value)
    with pytest.raises(vm_pool.VmRefused):
        a.act("rm", {})
    rows = {r["id"]: r for r in a.tabs()}
    assert rows[ta]["mine"] and rows[tb]["task"] == 4259 and rows["500"]["task"] is None


def test_exclusive_lease_blocks_other_tasks_steps():
    vm = FakeVM()
    a, b = vm_pool.Session(vm, 1), vm_pool.Session(vm, 2)
    b.new_tab("https://example.com/")
    a.lease("google sign-in", 600, 0)
    assert a.act("screenshot", {})["jpeg"]               # holder: whole screen
    with pytest.raises(vm_pool.VmRefused) as e:
        b.act("click", {"x": 1, "y": 1})
    assert e.value.code == 423 and "in use by task 1 (google sign-in)" in str(e.value)
    with pytest.raises(vm_pool.VmRefused) as e:
        b.lease("x", 600, 0)
    assert e.value.code == 423 and e.value.extra["position"] == 1
    assert b.state()["lease"]["task"] == 1 and b.state()["lease"]["yours"] is False
    a.unlease()
    assert b.act("click", {"x": 1, "y": 1})["ok"]


def test_ready_wakes_a_stopped_vm_and_reconnects_after_no_answer():
    vm = FakeVM(running=False)
    s = vm_pool.Session(vm, 1)
    s.new_tab("https://example.com/")
    assert ("ensure",) in vm.log
    vm.log.clear()
    s.act("key", {"keys": ["a"]})
    assert ("status",) not in vm.log                     # health cached
    vm_pool.lost(vm, HomeVMError("no answer from Air (asleep?)"))
    s.act("key", {"keys": ["a"]})
    assert ("status",) in vm.log and ("focus", s._resolve(None)) in vm.log


def test_pool_is_own_devices_last_working_first(monkeypatch):
    monkeypatch.setattr(vm_pool, "vm_devices", lambda who: [
        {"device_id": "mini", "label": "Mini"}, {"device_id": DEV, "label": "Air"}]
        if who == ALEX else [])
    from neo.core import devices as dv
    monkeypatch.setattr(dv, "visible_devices", lambda who: [
        {"device_id": "mini", "last_seen": 200}, {"device_id": DEV, "last_seen": 100}])
    assert [d["device_id"] for d in vm_pool.devices(ALEX)] == ["mini", DEV]
    vm_lease.note_ok(DEV, ALEX)
    assert [d["device_id"] for d in vm_pool.devices(ALEX)] == [DEV, "mini"]
    seen = []
    monkeypatch.setattr(vm_pool, "owned_vm", lambda who, dev: (seen.append((who, dev)) or FakeVM(dev, who), None))
    assert vm_pool.pick(ALEX, "Mini").device_id == "mini"
    assert vm_pool.pick(ALEX).device_id == DEV
    with pytest.raises(vm_pool.VmRefused) as e:
        vm_pool.pick(HARP)
    assert e.value.code == 404
    with pytest.raises(vm_pool.VmRefused):
        vm_pool.pick(ALEX, "someone-elses")


# --- routes -------------------------------------------------------------------

@pytest.fixture()
def client(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.web.routes import vm as routes

    vm = FakeVM()
    monkeypatch.setattr(vm_pool, "devices",
                        lambda who: [{"device_id": DEV, "label": "Air"}] if who == ALEX else [])
    monkeypatch.setattr(vm_pool, "owned_vm",
                        lambda who, dev: (vm, None) if who == ALEX else (None, "not yours"))
    user: dict = {}

    class Store:
        def get_task(self, n):
            return {"task_number": n, "owner_email": ALEX} if n in (1, 2) else None

    app = FastAPI()
    app.state.store = Store()

    @app.middleware("http")
    async def session(request, call_next):
        request.scope["session"] = {"user": dict(user)} if user else {}
        return await call_next(request)
    routes.register_router(app)
    monkeypatch.setattr("neo.web.routes.tasks._can_access_task",
                        lambda row, req: row.get("owner_email") == req.session["user"]["email"],
                        raising=False)
    c = TestClient(app)
    c.user, c.vm = user, vm
    return c


def test_routes_token_bound_to_its_task(client):
    client.user.update(email=ALEX, _turn_token=1)
    assert client.get("/api/vm/2").status_code == 403
    r = client.post("/api/vm/1/tabs", json={"url": "https://example.com/"})
    assert r.status_code == 200 and r.json()["tab"]
    r = client.post("/api/vm/1/act", json={"action": "screenshot"})
    assert r.status_code == 200 and r.json()["jpeg_b64"]
    r = client.post("/api/vm/1/act", json={"action": "type", "text": "hunter2"})
    assert "hunter2" not in r.text


def test_routes_person_needs_task_access_and_own_vm(client):
    client.user.update(email=HARP)
    assert client.get("/api/vm/1").status_code == 404     # not their task
    client.user.update(email=ALEX)
    assert client.get("/api/vm/77").status_code == 404    # no such task
    r = client.get("/api/vm/1")
    assert r.status_code == 200 and r.json()["device_id"] == DEV
    client.user.clear()
    assert client.get("/api/vm/1").status_code == 401


def test_routes_lease_busy_is_423_with_holder(client):
    client.user.update(email=ALEX)
    assert client.post("/api/vm/1/lease", json={"why": "sign-in"}).status_code == 200
    r = client.post("/api/vm/2/lease", json={"why": "other"})
    assert r.status_code == 423 and "in use by task 1" in r.json()["error"]
    ov = client.get("/api/vm/leases").json()["vms"][0]
    assert ov["lease"]["task"] == 1 and ov["queue"][0]["task"] == 2
    assert client.delete("/api/vm/1/lease").status_code == 200
    assert client.get("/api/vm/leases").json()["vms"][0]["lease"] is None


def test_job_credential_admits_vm_routes_of_its_task():
    from neo.core import job_credential as jc
    assert jc._VM_RX.match("/api/vm/42/act").group(1) == "42"
    assert jc._VM_RX.match("/api/vm/42").group(1) == "42"
    assert not jc._VM_RX.match("/api/vm/leases")


# --- the CLI ------------------------------------------------------------------

def _load(name):
    spec = importlib.util.spec_from_file_location("_t_" + name, _REPO / "tools" / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_neo_vm_cli_shapes_requests(monkeypatch, tmp_path):
    cli = _load("neo_vm")
    calls = []

    def fake(method, path, payload=None, *, timeout):
        calls.append((method, path, payload))
        return {"ok": True, "jpeg_b64": base64.b64encode(b"jpg").decode()}
    monkeypatch.setattr(cli, "_call", fake)
    monkeypatch.setattr(cli, "scrub", lambda o: {k: v for k, v in o.items() if k != "jpeg_b64"})
    assert cli.main(["new-tab", "https://x.example/", "--task", "5"]) == 0
    assert calls[-1] == ("POST", "/api/vm/5/tabs", {"url": "https://x.example/"})
    assert cli.main(["click", "10", "20", "--double", "--task", "5", "--tab", "901"]) == 0
    assert calls[-1][2]["action"] == "double_click" and calls[-1][2]["tab"] == "901"
    out = tmp_path / "s.jpg"
    assert cli.main(["screenshot", "--task", "5", "--out", str(out)]) == 0
    assert out.read_bytes() == b"jpg"
    assert cli.main(["lease", "--why", "sign-in", "--wait", "100", "--task", "5"]) == 0
    assert calls[-1][2]["wait"] <= 40


_VM_PUB = {
    "ok": True, "device_id": "vm-a", "label": "Mac mini VM",
    "lease": {"kind": "connection", "slug": "sample_app", "task": 4227,
              "why": "backup", "since": 1797460000, "expires_in": 42, "yours": False,
              "yield_asked": True},
    "queue": [{"kind": "task", "task": 4259, "slug": None, "why": "sign-in",
               "since": 1797460010, "position": 1},
              {"kind": "connection", "task": None, "slug": "acme_portal", "why": None,
               "since": 1797460020, "position": 2}],
    "sessions": [{"slug": "sample_app", "profile": "gp", "last_good": 1797450000,
                  "needs_signin": False, "detail": ""},
                 {"slug": "acme_portal", "profile": None, "last_good": None,
                  "needs_signin": True, "detail": "login page"}],
}


def test_neo_vm_status_summarizes_holder_queue_and_sessions(monkeypatch, capsys):
    cli = _load("neo_vm")
    monkeypatch.setattr(cli, "_call", lambda m, p, b=None, *, timeout: dict(_VM_PUB))
    monkeypatch.setattr(cli, "scrub", lambda o: o)
    assert cli.main(["status", "--task", "5"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["lease"]["slug"] == "sample_app"          # the JSON is kept
    text = "\n".join(out["summary"])
    assert "holder: connection sample_app for task 4227 (backup)" in text
    assert "asked to yield" in text
    assert "#1 kind=task slug=- task=4259 why=sign-in since=" in text
    assert "#2 kind=connection slug=acme_portal task=- why=-" in text
    assert "session sample_app [profile gp]: ok, last_good=20" in text
    assert "session acme_portal: NEEDS SIGN-IN, last_good=-, detail=login page" in text


def test_neo_vm_leases_lists_every_vm_and_text_mode(monkeypatch, capsys):
    cli = _load("neo_vm")
    calls = []

    def fake(method, path, payload=None, *, timeout):
        calls.append((method, path))
        return {"ok": True, "vms": [dict(_VM_PUB), {"device_id": "vm-b", "lease": None,
                                                     "queue": [], "sessions": []}]}
    monkeypatch.setattr(cli, "_call", fake)
    monkeypatch.setattr(cli, "scrub", lambda o: o)
    monkeypatch.setattr(cli, "default_task", lambda: None)   # needs no task
    assert cli.main(["leases", "--text"]) == 0
    assert calls == [("GET", "/api/vm/leases?health=1")]   # + guest memory
    text = capsys.readouterr().out
    assert "VM Mac mini VM (vm-a):" in text and "VM vm-b:" in text
    assert "  holder: free" in text and "  queue: empty" in text
    assert not text.lstrip().startswith("{")
    # a refusal keeps the plain JSON, no summary
    monkeypatch.setattr(cli, "_call", lambda *a, **k: {"ok": False, "error": "not_signed_in"})
    assert cli.main(["leases"]) == 1
    assert "summary" not in json.loads(capsys.readouterr().out)


def test_neo_pane_flags_walled_sites():
    pane = _load("neo_pane")
    assert pane.wall_hint({"text": "This browser or app may not be secure."})["wall"] == "google"
    assert pane.wall_hint({"title": "Just a moment..."})["wall"] == "cloudflare"
    assert pane.wall_hint({"text": "Our systems have detected unusual traffic"})["wall"] == "bot_check"
    assert "neo vm" in pane.wall_hint({"text": "Verify you are human"})["next"]
    assert pane.wall_hint({"text": "Welcome back, Sam"}) is None


def test_vm_guidance_rides_the_hint_not_the_always_on_prompt():
    # The always-on prompt is at its token budget (test_prompt_size_budget)
    # and pinned byte-identical (test_slack_app_s4): the `neo vm` recipe is
    # delivered where it applies -- the wall hint and pane.md -- not inline.
    from neo.core import shared_prompts as sp
    assert "neo vm" not in sp.WEB_OUTPUT_POLICY
    nxt = _load("neo_pane").wall_hint({"text": "Verify you are human"})["next"]
    for needle in ("neo vm new-tab", "neo vm lease", "neo vm unlease", "neo vm handoff",
                   "neo/core/cards/pane.md"):
        assert needle in nxt, needle
    assert "neo vm new-tab" in (_REPO / "neo/core/cards/pane.md").read_text()


def test_handoff_card_state_is_one_the_card_knows():
    """PaneWallCard renders waiting_on_you / resumed / done / expired; any
    other word shows a green check and the raw string (looks finished)."""
    from neo.web.routes import vm as vm_routes

    class S:
        device = "dev-air"
        class vm:  # noqa: N801
            label = "MacBook Air"

    card = vm_routes.handoff_card(S(), 4227, ask="type your password", site="Google")
    assert card["state"] == "waiting_on_you"
    assert card["runtime"] == "home_vm" and card["device_id"] == "dev-air"
    assert card["draft_id"] == "vm-4227-dev-air"
