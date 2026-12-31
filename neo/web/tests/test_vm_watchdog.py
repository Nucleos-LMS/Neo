"""The home VM's hang watchdog.

A VM can hang on `neo vm click`/`type` while screenshots keep working, or
hold a tab on "Aw, Snap!"; the watchdog must notice and recover. What these pin:
  * every step has a hard deadline: a stuck step answers VmStalled (a 504
    from Session.act) instead of hanging, and while it stays stuck the next
    step is refused at once (counted as a stall) rather than queued behind it;
  * stalls are counted per VM; a finished INPUT step resets the count, a
    screenshot does not (the eyes worked all through the hang);
  * at the limit (default 2), or one step blocked past the hard limit, ONE
    recovery starts, least disruptive tier first, escalating input -> display
    -> vm only while the previous recovery is recent;
  * recoveries are rate-limited per VM, so it can never loop;
  * HomeVM.recover goes over the terminal WITHOUT the display lock a wedged
    step holds, and refreshes a stale homevm.sh that lacks the verb;
  * a screenshot of a thread's tab that the model confirms is a crashed tab
    is reloaded (F5 in that window); a size alone never triggers a reload.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import home_vm as hv  # noqa: E402
from neo.domain import vm_pool, vm_sadtab, vm_watchdog, vm_windows  # noqa: E402
from neo.domain.vm_watchdog import VmStalled, Watchdog  # noqa: E402

DEV = "paired-air"


class Clock:
    def __init__(self, t: float = 1000.0):
        self.t = t

    def __call__(self) -> float:
        return self.t


class Recovery:
    def __init__(self, fail: bool = False):
        self.tiers: list[str] = []
        self.fail = fail

    def __call__(self, tier: str) -> str:
        self.tiers.append(tier)
        if self.fail:
            raise hv.HomeVMError("terminal: no answer")
        return "ok"


def _wd(clock=None, **kw) -> Watchdog:
    """Recoveries run inline (spawn = call) so the tests see their effect."""
    kw.setdefault("stall_limit", 2)
    kw.setdefault("hard_secs", 45.0)
    kw.setdefault("recover_gap_secs", 300.0)
    kw.setdefault("escalate_secs", 1800.0)
    return Watchdog(clock=clock or time.monotonic, spawn=lambda fn: fn(), **kw)


def _blocker():
    gate = threading.Event()
    return gate, (lambda: gate.wait(5) and {"ok": True})


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_VM_LEASE_DIR", str(tmp_path / "leases"))
    vm_watchdog.WATCHDOG._devs.clear()
    vm_watchdog.WATCHDOG.notifier = None
    vm_windows._focused.clear()
    vm_pool._healthy.clear()
    vm_sadtab._verdicts.clear()
    vm_sadtab._last.clear()
    yield
    vm_watchdog.WATCHDOG._devs.clear()


# --- the deadline ------------------------------------------------------------

def test_step_within_deadline_returns_its_value_and_error():
    wd = _wd()
    assert wd.run(DEV, "click", lambda: {"ok": 1}, deadline=1.0) == {"ok": 1}
    with pytest.raises(ValueError):
        wd.run(DEV, "click", lambda: (_ for _ in ()).throw(ValueError("bad x")), deadline=1.0)
    assert wd.stalls(DEV) == 0          # a refused step is not a stall


def test_stuck_step_answers_at_the_deadline_not_when_it_finishes():
    wd = _wd()
    release, stuck = _blocker()
    t0 = time.monotonic()
    with pytest.raises(VmStalled) as e:
        wd.run(DEV, "click", stuck, deadline=0.1)
    assert time.monotonic() - t0 < 1.0
    assert e.value.extra["stall"] is True and e.value.extra["action"] == "click"
    assert "click stalled" in str(e.value) and "stall 1 of 2" in str(e.value)
    release.set()


def test_next_step_is_refused_at_once_while_the_stuck_one_blocks():
    wd = _wd(stall_limit=5)
    release, stuck = _blocker()
    with pytest.raises(VmStalled):
        wd.run(DEV, "click", stuck, deadline=0.05)
    ran = []
    t0 = time.monotonic()
    with pytest.raises(VmStalled) as e:
        wd.run(DEV, "type", lambda: ran.append(1), deadline=5.0)
    assert time.monotonic() - t0 < 0.5 and not ran          # never queued
    assert e.value.extra["blocked_by"] == "click" and wd.stalls(DEV) == 2
    release.set()
    for _ in range(50):
        if wd._devs[DEV].inflight is None:
            break
        time.sleep(0.02)
    assert wd.run(DEV, "type", lambda: "typed", deadline=1.0) == "typed"
    assert wd.stalls(DEV) == 0                              # input worked: reset


def test_screenshot_success_does_not_reset_the_input_stall_count():
    wd = _wd(stall_limit=5)
    release, stuck = _blocker()
    with pytest.raises(VmStalled):
        wd.run(DEV, "click", stuck, deadline=0.05)
    release.set()
    time.sleep(0.1)
    wd.run(DEV, "screenshot", lambda: b"jpeg", deadline=1.0)
    assert wd.stalls(DEV) == 1
    wd.run(DEV, "move", lambda: {}, deadline=1.0)
    assert wd.stalls(DEV) == 0


def test_deadline_for_scales_typing_and_reads_the_setting(monkeypatch):
    monkeypatch.delenv("NEO_VM_STEP_DEADLINE_SECS", raising=False)
    monkeypatch.delenv("ECHO_VM_STEP_DEADLINE_SECS", raising=False)
    assert vm_watchdog.deadline_for("click") == 15.0
    assert vm_watchdog.deadline_for("type", {"text": "x" * 1000}) == pytest.approx(70.0)
    assert vm_watchdog.deadline_for("type", {"text": "x" * 100000}) == 300.0
    assert vm_watchdog.deadline_for("goto") == 20.0
    monkeypatch.setenv("NEO_VM_STEP_DEADLINE_SECS", "8")
    assert vm_watchdog.deadline_for("click") == 8.0


# --- stall counter -> recovery ----------------------------------------------

def test_second_stall_recovers_once_with_the_input_tier_and_notes_the_thread():
    clock = Clock()
    wd = _wd(clock)
    notes = []
    wd.notifier = lambda dev, task, who, text: notes.append((dev, task, who, text))
    rec = Recovery()
    wd._stall(DEV, 4281, "owner@x", rec, "click got no answer in 15s")
    assert rec.tiers == [] and wd.stalls(DEV) == 1
    out = wd._stall(DEV, 4281, "owner@x", rec, "click got no answer in 15s")
    assert rec.tiers == ["input"] and out["recovery_tier"] == "input"
    assert wd.stalls(DEV) == 0
    assert len(notes) == 1 and notes[0][:3] == (DEV, 4281, "owner@x")
    assert "auto-recovered" in notes[0][3] and "\n" not in notes[0][3]


def test_stall_limit_is_a_setting(monkeypatch):
    monkeypatch.setenv("NEO_VM_STALL_LIMIT", "3")
    wd = Watchdog(spawn=lambda fn: fn(), recover_gap_secs=300, escalate_secs=1800)
    rec = Recovery()
    for _ in range(2):
        wd._stall(DEV, 1, None, rec, "x")
    assert rec.tiers == []
    wd._stall(DEV, 1, None, rec, "x")
    assert rec.tiers == ["input"]


def test_recoveries_are_rate_limited_per_vm_and_escalate_only_while_recent():
    clock = Clock()
    wd = _wd(clock, stall_limit=1)
    rec = Recovery()
    wd._stall(DEV, 1, None, rec, "a")
    assert rec.tiers == ["input"]
    clock.t += 60                                        # inside the 5-min gap
    out = wd._stall(DEV, 1, None, rec, "b")
    assert rec.tiers == ["input"] and "next allowed in 240s" in out["recovery"]
    wd._stall("other-vm", 1, None, rec, "c")             # per VM, not global
    assert rec.tiers == ["input", "input"]
    clock.t += 300                                       # gap passed, still recent
    wd._stall(DEV, 1, None, rec, "d")
    assert rec.tiers[-1] == "display"
    clock.t += 301
    wd._stall(DEV, 1, None, rec, "e")
    assert rec.tiers[-1] == "vm"
    clock.t += 301
    wd._stall(DEV, 1, None, rec, "f")
    assert rec.tiers[-1] == "vm"                         # top tier stays top
    clock.t += 1801                                      # quiet for 30 min
    wd._stall(DEV, 1, None, rec, "g")
    assert rec.tiers[-1] == "input"


def test_a_loop_of_stalls_never_recovers_more_than_once_per_gap():
    clock = Clock()
    wd = _wd(clock, stall_limit=1)
    rec = Recovery()
    for _ in range(200):
        wd._stall(DEV, 1, None, rec, "x")
        clock.t += 1
    assert len(rec.tiers) == 1


def test_failed_recovery_is_noted_and_still_counts_against_the_rate_limit():
    clock = Clock()
    wd = _wd(clock, stall_limit=1)
    notes = []
    wd.notifier = lambda *a: notes.append(a[-1])
    rec = Recovery(fail=True)
    wd._stall(DEV, 1, None, rec, "x")
    wd._stall(DEV, 1, None, rec, "x")
    assert rec.tiers == ["input"] and "recovery failed" in notes[0]


def test_one_step_blocked_past_the_hard_limit_recovers_without_a_second_stall():
    clock = Clock()
    wd = _wd(clock, stall_limit=5, hard_secs=45.0)
    rec = Recovery()
    wd._devs.setdefault(DEV, vm_watchdog._Dev()).inflight = {
        "id": 7, "action": "click", "since": clock.t, "deadline": 15.0, "task": 1}
    clock.t += 20
    with pytest.raises(VmStalled):
        wd.gate(DEV, "key", recover=rec)                   # past deadline, under hard
    assert rec.tiers == []
    clock.t += 30                                          # 50s blocked
    with pytest.raises(VmStalled) as e:
        wd.gate(DEV, "key", recover=rec)
    assert rec.tiers == ["input"] and e.value.extra["recovery_tier"] == "input"
    assert wd._devs[DEV].inflight is None                 # the stuck step is abandoned


def test_hard_timer_recovers_a_step_nobody_retries():
    wd = _wd(stall_limit=5, hard_secs=0.2)
    rec = Recovery()
    release, stuck = _blocker()
    with pytest.raises(VmStalled):
        wd.run(DEV, "click", stuck, deadline=0.05, recover=rec)
    for _ in range(50):
        if rec.tiers:
            break
        time.sleep(0.02)
    assert rec.tiers == ["input"]
    release.set()


# --- HomeVM.recover ---------------------------------------------------------

class Mac:
    def __init__(self, stale=False):
        self.commands: list[str] = []
        self.sha = "0" * 64 if stale else hv.HOST_SCRIPT_SHA

    def __call__(self, command, timeout=60):
        self.commands.append(command)
        if command.startswith("shasum"):
            return 0, f"{self.sha}  homevm.sh\n"
        if "base64 -D | tar -xzf -" in command:
            self.sha = hv.HOST_SCRIPT_SHA
            return 0, f"{self.sha}  homevm.sh\n"
        if self.sha != hv.HOST_SCRIPT_SHA and ("unwedge" in command or "redisplay" in command):
            return 2, '{"ok":false,"step":"usage","msg":"unknown: unwedge"}'
        verb = command.split()[-1]
        return 0, '{"ok":true,"step":"%s","msg":"done"}' % verb


def test_recover_runs_over_the_terminal_without_the_display_lock():
    mac = Mac()
    vm = hv.HomeVM(DEV, "owner@x", runner=mac)
    old = vm._lock
    old.acquire()                                       # a wedged step holds it
    try:
        done = []
        t = threading.Thread(target=lambda: done.append(vm.recover("input")))
        t.start()
        t.join(2)
        assert done == ["done"]
    finally:
        old.release()
    assert mac.commands == [f"{hv.HOST_SCRIPT} unwedge"]
    assert vm._lock is not old                          # next step won't queue behind it


def test_recover_tiers_and_stale_script_refresh():
    mac = Mac(stale=True)
    vm = hv.HomeVM(DEV, "owner@x", runner=mac)
    vm.recover("display")
    assert mac.commands[0].endswith("redisplay") and mac.commands[-1].endswith("redisplay")
    assert any("tar -xzf" in c for c in mac.commands)
    mac.commands.clear()
    vm.recover("vm")
    assert mac.commands == [f"{hv.HOST_SCRIPT} stop; {hv.HOST_SCRIPT} ensure"]
    with pytest.raises(ValueError):
        vm.recover("rm -rf")


def test_host_script_has_the_recovery_verbs_and_maximizes_on_focus():
    sh = (Path(hv.__file__).with_name("home_vm_assets") / "homevm.sh").read_text()
    assert "\nunwedge)" in sh and "\nredisplay)" in sh
    assert "systemctl --user restart neo-agent" in sh
    focus = sh[sh.index("\nfocus)"):sh.index("\nclosewin)")]
    assert "windowsize" in focus and "windowmove" in focus


# --- through Session.act ----------------------------------------------------

class SlowVM:
    device_id, requester, label = DEV, "owner@x", "Air"

    def __init__(self):
        self.release = threading.Event()
        self.log: list = []
        self.recovered: list = []
        self._lock = threading.Lock()

    def status(self):
        return {"msg": "vm=Running services=active,active,"}

    def _step(self, verb, *a, timeout=30):
        self.log.append((verb, *a))
        return {"ok": True, "step": verb, "msg": a[0] if a else "ok"}

    def click(self, *a, **k):
        self.release.wait(5)
        return {"step": "click", "msg": "ok"}

    def key(self, *keys):
        self.log.append(("key", *keys))
        return {"step": "key", "msg": "ok"}

    def screenshot(self):
        return b"\xff\xd8" + b"\0" * 20000

    def recover(self, tier):
        self.recovered.append(tier)
        self.release.set()
        return "ok"


def test_session_act_answers_504_on_a_stall_and_recovers_on_the_second(monkeypatch):
    monkeypatch.setenv("NEO_VM_STEP_DEADLINE_SECS", "0.1")
    monkeypatch.setenv("NEO_VM_STALL_LIMIT", "2")
    monkeypatch.setattr(vm_watchdog.WATCHDOG, "_spawn", lambda fn: fn())
    vm = SlowVM()
    s = vm_pool.Session(vm, 4281)
    s.lease("test", 600, 0)
    with pytest.raises(vm_pool.VmRefused) as e:
        s.act("click", {"x": 10, "y": 10})
    assert e.value.code == 504 and e.value.extra["stall"] is True
    with pytest.raises(vm_pool.VmRefused) as e:
        s.act("click", {"x": 10, "y": 10})              # refused at once, stall 2
    assert e.value.code == 504 and vm.recovered == ["input"]
    assert "auto-recovery started" in str(e.value)
    assert s.state()["watchdog"]["last_recovery"]["tier"] == "input"


def test_crashed_tab_screenshot_is_reloaded_only_when_confirmed(monkeypatch):
    monkeypatch.setattr(vm_pool, "SADTAB_RELOAD_WAIT", 0)
    vm = SlowVM()
    s = vm_pool.Session(vm, 4281)
    vm_pool.vm_lease.add_tab(DEV, vm.requester, "500", 4281, "https://app.example.com")
    seen = []
    monkeypatch.setattr(vm_sadtab, "_model_confirm", lambda who: (lambda j: seen.append(j) or True))
    out = s.act("screenshot", {})
    assert out["tab_crashed"] is True and "reloaded" in out["recovered"]
    assert ("key", "F5") in vm.log and ("focus", "500") in vm.log
    assert len(seen) == 1

    vm.log.clear()
    vm_sadtab._verdicts.clear()
    vm_sadtab._last.clear()
    monkeypatch.setattr(vm_sadtab, "_model_confirm", lambda who: (lambda j: False))
    out = s.act("screenshot", {})
    assert "tab_crashed" not in out and ("key", "F5") not in vm.log


def test_sadtab_prefilter_and_per_tab_gap():
    big = b"\xff\xd8" + b"\0" * 200_000
    small = b"\xff\xd8" + b"\1" * 20_000
    calls = []

    def confirm(j):
        calls.append(j)
        return False
    clock = Clock()
    assert vm_sadtab.crashed(big, key=(DEV, "1"), requester=None, confirm=confirm,
                             clock=clock) is False
    assert vm_sadtab.crashed(b"\xff\xd8tiny", key=(DEV, "1"), requester=None,
                             confirm=confirm, clock=clock) is False
    assert calls == []                                   # never asked on size alone
    vm_sadtab.crashed(small, key=(DEV, "1"), requester=None, confirm=confirm, clock=clock)
    vm_sadtab.crashed(small, key=(DEV, "1"), requester=None, confirm=confirm, clock=clock)
    assert len(calls) == 1                               # cached by digest
    other = b"\xff\xd8" + b"\2" * 20_000
    vm_sadtab.crashed(other, key=(DEV, "1"), requester=None, confirm=confirm, clock=clock)
    assert len(calls) == 1                               # same tab inside the gap
    clock.t += 31
    vm_sadtab.crashed(other, key=(DEV, "1"), requester=None, confirm=confirm, clock=clock)
    assert len(calls) == 2
