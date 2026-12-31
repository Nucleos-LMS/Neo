"""The home-VM browser as a core service that CONNECTIONS take turns on.

What these pin:
  * a lease holder is a task OR a connection; "in use by connection X";
  * a background connection run waits in the same queue, behind live callers;
  * a live step makes a connection yield at its next step boundary (never
    mid-step), and a connection that does not yield loses the lease after a
    bounded grace;
  * a crashed run's lease (dead pid) and a hung one (TTL) never orphan the VM;
  * a run launched by the task that holds the lease runs inside it;
  * per-connection session health: needs_signin becomes a CONNECT_CARD payload
    on the run, a clean run stamps last_good;
  * the overview lists holder + queue with kind, why, since and position.
"""
from __future__ import annotations

import importlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import home_vm as hv  # noqa: E402
from neo.domain import vm_lease, vm_pool, vm_windows  # noqa: E402

ALEX = "alex@example.com"
DEV = "paired-air"
PHOTOS = vm_lease.ident(slug="google_photos")


@pytest.fixture(autouse=True)
def lease_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_VM_LEASE_DIR", str(tmp_path / "leases"))
    vm_windows._focused.clear()
    vm_pool._healthy.clear()
    return tmp_path / "leases"


def _no_sleep(_s):
    pass


def _later(monkeypatch, secs):
    real = time.time
    monkeypatch.setattr(vm_lease.time, "time", lambda: real() + secs)


# --- holders and the queue ----------------------------------------------------

def test_a_connection_holds_the_vm_and_is_named():
    got = vm_lease.acquire(DEV, ALEX, PHOTOS, why="backfill")
    assert got["kind"] == "connection" and got["slug"] == "google_photos"
    with pytest.raises(vm_lease.LeaseBusy) as e:
        vm_lease.acquire(DEV, ALEX, 4259, why="sign-in", wait=0)
    assert "in use by connection google_photos (backfill)" in str(e.value)
    assert vm_lease.blocker(DEV, ALEX, PHOTOS) is None
    assert vm_lease.blocker(DEV, ALEX, 4259)["slug"] == "google_photos"


def test_live_waiters_line_up_ahead_of_background_ones():
    vm_lease.acquire(DEV, ALEX, 1, why="pilot")             # live, exclusive
    for who in (PHOTOS, vm_lease.ident(slug="amazon"), 2):
        with pytest.raises(vm_lease.LeaseBusy):
            vm_lease.acquire(DEV, ALEX, who, wait=0)
    q = [vm_lease.key_of(w) for w in vm_lease.state(DEV, ALEX)["queue"]]
    assert q == ["task:2", "conn:google_photos", "conn:amazon"]
    pub = vm_lease.public(vm_lease.state(DEV, ALEX))
    assert [(r["position"], r["kind"]) for r in pub["queue"]] == [
        (1, "task"), (2, "connection"), (3, "connection")]
    assert pub["queue"][1]["who"] == "connection google_photos"
    assert pub["lease"]["kind"] == "task" and pub["lease"]["since"]


def test_a_queued_connection_never_holds_up_a_live_caller():
    vm_lease.acquire(DEV, ALEX, 1)
    with pytest.raises(vm_lease.LeaseBusy):
        vm_lease.acquire(DEV, ALEX, PHOTOS, wait=0)
    vm_lease.release(DEV, ALEX, 1)
    # the VM is free, the connection is first in line, a live task still goes
    assert vm_lease.acquire(DEV, ALEX, 7)["task"] == 7


def test_lease_files_from_before_connections_still_read(lease_dir):
    lease_dir.mkdir(parents=True)
    old = {"device_id": DEV, "requester": ALEX, "queue": [],
           "tabs": {}, "last_ok": 0.0,
           "exclusive": {"task": 4227, "why": "archive", "since": time.time(),
                         "expires": time.time() + 300}}
    (lease_dir / f"{DEV}.json").write_text(json.dumps(old))
    assert vm_lease.blocker(DEV, ALEX, 4227) is None
    assert "in use by task 4227" in vm_lease.describe_holder(vm_lease.holder(DEV, ALEX))
    assert vm_lease.release(DEV, ALEX, 4227) is True


# --- priority: yield at a step boundary ----------------------------------------

def test_a_live_step_makes_the_connection_yield_at_its_next_step():
    turn = vm_lease.ConnectionTurn(DEV, ALEX, "google_photos", sleep=_no_sleep)
    turn.begin(wait=0)
    assert turn.yield_reason() is None

    # A live step arrives: it cannot act yet, and asks the connection to yield.
    with pytest.raises(vm_lease.LeaseBusy):
        vm_lease.claim_live(DEV, ALEX, 4259, wait=0)
    assert vm_lease.holder(DEV, ALEX)["yield_asked"]
    assert "task 4259" in turn.yield_reason()

    # The connection reaches its step boundary: it gives the VM up and waits.
    with pytest.raises(vm_lease.LeaseBusy):
        turn.step(regain=0)
    assert vm_lease.holder(DEV, ALEX) is None
    assert vm_lease.claim_live(DEV, ALEX, 4259, wait=0) is None
    assert vm_lease.holder(DEV, ALEX)["task"] == 4259

    # The live lease is short; once it goes, the connection resumes.
    vm_lease.release(DEV, ALEX, 4259)
    turn.step(regain=0)
    assert vm_lease.holder(DEV, ALEX)["slug"] == "google_photos"
    turn.end()
    assert vm_lease.holder(DEV, ALEX) is None


def test_a_waiting_live_step_gets_the_vm_as_soon_as_the_connection_yields():
    turn = vm_lease.ConnectionTurn(DEV, ALEX, "google_photos")
    turn.begin(wait=0)
    out = {}

    def live():
        out["b"] = vm_lease.claim_live(DEV, ALEX, 4259, wait=10)

    t = threading.Thread(target=live)
    t.start()
    deadline = time.time() + 5
    while not (vm_lease.holder(DEV, ALEX) or {}).get("yield_asked"):
        assert time.time() < deadline
        time.sleep(0.05)
    with pytest.raises(vm_lease.LeaseBusy):
        turn.step(regain=0)            # the step boundary
    t.join(10)
    assert out["b"] is None and vm_lease.holder(DEV, ALEX)["task"] == 4259
    turn.end()


def test_a_connection_that_never_yields_loses_the_lease_after_the_grace(monkeypatch):
    vm_lease.acquire(DEV, ALEX, PHOTOS, ttl=600)
    with pytest.raises(vm_lease.LeaseBusy):
        vm_lease.claim_live(DEV, ALEX, 4259, wait=0)
    _later(monkeypatch, vm_lease.YIELD_GRACE_SECS + 1)
    assert vm_lease.claim_live(DEV, ALEX, 4259, wait=0) is None
    assert vm_lease.holder(DEV, ALEX)["task"] == 4259


def test_another_threads_exclusive_lease_still_refuses_a_live_step():
    vm_lease.acquire(DEV, ALEX, 1, why="signing in")
    b = vm_lease.claim_live(DEV, ALEX, 2, wait=0)
    assert b and b["task"] == 1


def test_live_step_leases_do_not_lock_out_other_threads():
    turn = vm_lease.ConnectionTurn(DEV, ALEX, "google_photos", sleep=_no_sleep)
    turn.begin(wait=0)
    with pytest.raises(vm_lease.LeaseBusy):
        vm_lease.claim_live(DEV, ALEX, 1, wait=0)
    with pytest.raises(vm_lease.LeaseBusy):
        turn.step(regain=0)
    assert vm_lease.claim_live(DEV, ALEX, 1, wait=0) is None
    assert vm_lease.claim_live(DEV, ALEX, 2, wait=0) is None    # shares via tabs
    assert vm_lease.acquire(DEV, ALEX, 2, why="pilot")["task"] == 2   # may go exclusive
    turn.end()


def test_a_run_launched_by_the_lease_holder_runs_inside_its_lease():
    vm_lease.acquire(DEV, ALEX, 4227, why="photos backfill")
    turn = vm_lease.ConnectionTurn(DEV, ALEX, "google_photos", task=4227)
    turn.begin(wait=0)
    assert turn.nested and turn.yield_reason() is None
    turn.step()
    turn.end()
    assert vm_lease.holder(DEV, ALEX)["task"] == 4227


def test_the_pilot_stops_at_a_step_boundary_when_asked():
    calls = []
    out = hv.pilot(SimpleNamespace(screenshot=lambda: b""), "goal", requester=ALEX,
                   create=lambda **k: calls.append(k),
                   interrupt=lambda: "yielding the home VM to task 4259")
    assert out["yielded"] and not out["ok"] and calls == []
    assert "task 4259" in out["text"]


# --- no orphans -----------------------------------------------------------------

def test_a_crashed_runs_lease_is_dropped_at_once():
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    dead = dict(PHOTOS, pid=p.pid, host=socket.gethostname())
    vm_lease.acquire(DEV, ALEX, dead, ttl=600)
    assert vm_lease.holder(DEV, ALEX) is None
    assert vm_lease.acquire(DEV, ALEX, 2)["task"] == 2


def test_another_hosts_pid_is_never_judged():
    gone = dict(PHOTOS, pid=999999, host="some-other-box")
    vm_lease.acquire(DEV, ALEX, gone, ttl=600)
    assert vm_lease.holder(DEV, ALEX)["slug"] == "google_photos"


def test_a_hung_connection_lapses_on_its_short_ttl(monkeypatch):
    turn = vm_lease.ConnectionTurn(DEV, ALEX, "google_photos", ttl=30)
    turn.begin(wait=0)
    turn._stop.set()                      # the heartbeat is gone (hung / killed)
    assert vm_lease.holder(DEV, ALEX)["pid"] == os.getpid()
    _later(monkeypatch, 31)
    assert vm_lease.holder(DEV, ALEX) is None


def test_the_heartbeat_renews_the_lease(monkeypatch):
    turn = vm_lease.ConnectionTurn(DEV, ALEX, "google_photos", ttl=10)
    turn.begin(wait=0)
    first = vm_lease.holder(DEV, ALEX)["expires"]
    deadline = time.time() + 8
    while vm_lease.holder(DEV, ALEX)["expires"] == first:
        assert time.time() < deadline, "no heartbeat"
        time.sleep(0.2)
    turn.end()
    assert vm_lease.holder(DEV, ALEX) is None


# --- session health ---------------------------------------------------------------

def test_session_health_is_per_connection_and_profile():
    row = vm_lease.note_session(DEV, ALEX, "google_photos", "photos", False,
                                "no Google session cookie")
    assert row["needs_signin"] and row["last_good"] is None
    card = vm_lease.connect_card(row)
    assert card["slug"] == "google_photos" and card["mode"] == "connect"
    assert "no Google session cookie" in card["reason"]
    row = vm_lease.note_session(DEV, ALEX, "google_photos", "photos", True)
    assert not row["needs_signin"] and row["last_good"]
    row = vm_lease.note_session(DEV, ALEX, "google_photos", "photos", False, "expired")
    assert vm_lease.connect_card(row)["mode"] == "reconnect"
    pub = vm_lease.public(vm_lease.state(DEV, ALEX))
    assert pub["sessions"][0]["connect_card"]["mode"] == "reconnect"


def test_the_relay_records_session_health_and_checks_the_turn_per_step(monkeypatch):
    v = hv.HomeVM(DEV, ALEX, runner=lambda c, t: (0, '{"ok":true,"step":"click"}\n'),
                  label="Air")
    steps = []
    turn = SimpleNamespace(step=lambda: steps.append(1), yield_reason=lambda: None)
    r = hv.VmRelay(v, app="google_photos", profile="photos", turn=turn)
    out = r.call("session", {"state": "needs_signin", "detail": "no cookie"})
    assert out["connect_card"]["slug"] == "google_photos"
    assert r.needs_signin and steps == []           # health is not a VM step
    monkeypatch.setattr(r, "_front", lambda open_url=None: None)
    r.call("click", {"x": 1, "y": 2})
    assert steps == [1]

    def busy():
        raise vm_lease.LeaseBusy({"kind": "task", "task": 4259, "expires": 0}, 1)
    r.turn = SimpleNamespace(step=busy, yield_reason=lambda: None)
    with pytest.raises(hv.VmBusy, match="in use by task 4259"):
        r.call("click", {"x": 1, "y": 2})


# --- the runner: background runs wait their turn --------------------------------------

@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("ECHO_APP_RUNS", str(tmp_path / "runs"))
    monkeypatch.setenv("ECHO_REPO_DIR", str(_REPO))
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
                      "device": DEV, "permissions": ["home_vm"]},
                     created_by=ALEX)
    app_automations.set_automation("gphotos", "def run(app):\n    return 1\n", actor=ALEX)
    org_apps.grant_permission("gphotos", "home_vm", actor=ALEX)
    from neo.core import connections
    monkeypatch.setattr(connections, "credentials_for",
                        lambda *a, **k: SimpleNamespace(available=False, token_path=None,
                                                        deny_reason="none"))
    monkeypatch.setattr(hv, "for_run", lambda who, spec, **k: (
        hv.HomeVM(DEV, who, runner=lambda c, t: None, label="Air"), None))
    from neo.domain import browser_rule   # the person's yes: test_browser_rule.py
    monkeypatch.setattr(browser_rule, "app_may_run", lambda *a, **k: None)
    return SimpleNamespace(runner=app_runner)


def _ok_launch(seen, session=None):
    def launch(argv):
        run_dir = Path([a for a in argv if a.startswith("BindPaths=")][0].split("=", 1)[1])
        seen["holder"] = vm_lease.holder(DEV, ALEX)
        if session:
            from neo.web.tests.test_home_vm import _post
            url = json.loads((run_dir / "run.json").read_text())["vm"]["url"]
            seen["session"] = _post(url, "session", session)
        (run_dir / "result.json").write_text(json.dumps(
            {"ok": True, "result": 1, "cards": [], "log": []}))
        return SimpleNamespace(returncode=0, stderr="")
    return launch


def test_a_vm_apps_yes_always_covers_what_the_run_is_given(world, monkeypatch):
    """Nobody sees which site is open in the VM, so no yes there is for any input."""
    from neo.domain import browser_rule
    seen = []
    monkeypatch.setattr(browser_rule, "app_may_run",
                        lambda *a, **k: seen.append((k["exact"], k["params"])) or "asked")
    r = world.runner.run("gphotos", requester=ALEX, task_number=4342, params={"text": "hi"},
                         launcher=lambda a: 1 / 0)
    assert r.status == "refused" and seen == [(True, {"text": "hi"})]


def test_a_background_run_holds_a_connection_turn_and_releases_it(world):
    seen = {}
    r = world.runner.run("gphotos", requester=ALEX, task_number=4342, launcher=_ok_launch(seen))
    assert r.ok and r.cards == []
    assert seen["holder"]["kind"] == "connection" and seen["holder"]["slug"] == "gphotos"
    assert vm_lease.holder(DEV, ALEX) is None
    assert vm_lease.sessions(DEV, ALEX)[0]["last_good"]


def test_a_busy_vm_queues_the_run_then_refuses_with_its_place(world, monkeypatch):
    monkeypatch.setenv("NEO_VM_CONN_WAIT_SECS", "0")
    vm_lease.acquire(DEV, ALEX, 4259, why="signing in")
    r = world.runner.run("gphotos", requester=ALEX, task_number=4342, launcher=lambda a: 1 / 0)
    assert r.status == "refused"
    assert "in use by task 4259 (signing in)" in r.error and "#1 in the queue" in r.error
    assert vm_lease.key_of(vm_lease.state(DEV, ALEX)["queue"][0]) == "conn:gphotos"


def test_a_run_that_finds_no_session_hands_back_a_connect_card(world):
    seen = {}
    r = world.runner.run("gphotos", requester=ALEX, task_number=4342, launcher=_ok_launch(
        seen, {"state": "needs_signin", "detail": "no Google session cookie"}))
    assert seen["session"][0] == 200
    assert r.cards == [{"type": "connect", "slug": "gphotos", "mode": "connect",
                        "reason": "sign in on the home VM: no Google session cookie"}]
    assert vm_lease.sessions(DEV, ALEX)[0]["needs_signin"]
    assert vm_lease.holder(DEV, ALEX) is None


def test_a_vm_run_with_no_task_is_refused_before_it_touches_the_vm(world, monkeypatch):
    # A VM browser is only driven for a task, so its tabs belong
    # to a thread. No task -> refused, the VM is never resolved, no turn is
    # taken, and the sandbox is never launched.
    reached = []
    monkeypatch.setattr(hv, "for_run", lambda *a, **k: reached.append(1) or (None, "x"))

    def launch(argv):
        reached.append("launch")
        raise AssertionError("must not launch")
    r = world.runner.run("gphotos", requester=ALEX, launcher=launch)
    assert not r.ok and r.status == "refused"
    assert "only driven for a task" in r.error and "--task <N>" in r.error
    assert reached == []
    assert vm_lease.holder(DEV, ALEX) is None


def test_a_crashing_run_still_releases_its_turn(world):
    def launch(argv):
        raise RuntimeError("systemd-run exploded")
    with pytest.raises(RuntimeError):
        world.runner.run("gphotos", requester=ALEX, task_number=4342, launcher=launch)
    assert vm_lease.holder(DEV, ALEX) is None


# App runs need the dedicated sandbox user; CI has none.
pytestmark = pytest.mark.usefixtures("sandbox_user")
