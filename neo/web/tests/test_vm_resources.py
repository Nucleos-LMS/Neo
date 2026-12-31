"""Home VM resources: host-derived VM size, the
stale-window reaper, and the guest memory report.

Evidence: a 2 CPU / 3 GiB VM on Avery's MacBook Air with 18 Chromium windows
from 5 tasks hung (clicks >13 s, screenshots timing out) and crashed a tab.

What these pin:
  * vm_size: half the host's RAM in 4..8 GiB, half its cores in 2..4,
    4 CPUs / 6 GiB when the host cannot be read; homevm.sh's ``size`` verb
    computes the SAME numbers (run here under bash), and the template's
    static fallback is 4 / 6 GiB;
  * reap_plan: idle tasks lose their windows; the cap closes the oldest idle
    first; a lease holder / waiter / task active in the last 10 minutes and
    a window nobody owns are never chosen; settings move the limits;
  * reap(): closes through the VM, drops ownership, refuses while someone
    holds the whole screen, puts the front window back;
  * the "last VM step" stamp is throttled (never a write per action);
  * health: the agent's /proc/meminfo line parses into used/total, and a
    guest over 85% carries a warning.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_REPO))

from neo.domain import home_vm as hv  # noqa: E402
from neo.domain import vm_lease, vm_pool, vm_windows  # noqa: E402
from neo.domain.home_vm import HomeVMError  # noqa: E402

ASSETS = _REPO / "neo" / "domain" / "home_vm_assets"
ALEX = "alex@example.com"
DEV = "paired-air"
GiB = 1 << 30
H = 3600.0


@pytest.fixture(autouse=True)
def lease_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_VM_LEASE_DIR", str(tmp_path / "leases"))
    for k in ("NEO_VM_TAB_IDLE_HOURS", "ECHO_VM_TAB_IDLE_HOURS",
              "NEO_VM_MAX_WINDOWS", "ECHO_VM_MAX_WINDOWS"):
        monkeypatch.delenv(k, raising=False)
    vm_windows._focused.clear()
    vm_pool._healthy.clear()
    vm_pool._guest.clear()
    vm_pool._reaped.clear()
    return tmp_path / "leases"


# --- sizing -------------------------------------------------------------------

SIZES = [
    # (host RAM bytes, host cores) -> (cpus, GiB)
    (8 * GiB, 8, 4, 4),       # 8 GB MacBook Air: half = 4 GiB (the floor)
    (16 * GiB, 8, 4, 8),      # 16 GB: half = 8 GiB
    (24 * GiB, 8, 4, 8),      # 24 GB: capped at 8 GiB
    (12 * GiB, 6, 3, 6),
    (6 * GiB, 2, 2, 4),       # tiny host: floors (4 GiB, 2 CPUs)
    (64 * GiB, 16, 4, 8),     # big host: caps (8 GiB, 4 CPUs)
    (18 * GiB, 11, 4, 8),     # odd numbers round down, then cap
    (9 * GiB, 3, 2, 4),
]


@pytest.mark.parametrize("mem,cores,cpus,gib", SIZES)
def test_vm_size_is_half_the_host_clamped(mem, cores, cpus, gib):
    assert hv.vm_size(mem, cores) == (cpus, gib)


@pytest.mark.parametrize("mem,cores,want", [
    (None, None, (4, 6)), ("", "", (4, 6)), ("x", "y", (4, 6)), (0, 0, (4, 6)),
    (16 * GiB, None, (4, 8)),      # one unreadable value falls back alone
    (None, 8, (4, 6)),
    (None, 2, (2, 6)),
])
def test_vm_size_falls_back_when_the_host_cannot_be_read(mem, cores, want):
    assert hv.vm_size(mem, cores) == want


@pytest.mark.skipif(not shutil.which("bash"), reason="needs bash")
@pytest.mark.parametrize("mem,cores,cpus,gib", SIZES + [(0, 0, 4, 6)])
def test_homevm_sh_size_matches_python(mem, cores, cpus, gib, tmp_path):
    """The Mac computes the size (homevm.sh); Python mirrors it. Same table."""
    out = subprocess.run(["bash", str(ASSETS / "homevm.sh"), "size", str(mem), str(cores)],
                         capture_output=True, text=True, timeout=30,
                         env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"})
    last = json.loads(out.stdout.strip().splitlines()[-1])
    assert last["ok"] is True, out
    assert f"cpus={cpus} mem_gib={gib} " in last["msg"] + " "
    assert hv.vm_size(mem, cores) == (cpus, gib)


def test_template_fallback_is_4_cpus_6_gib():
    text = (ASSETS / "neo-vm.yaml").read_text()
    assert "\ncpus: 4\n" in text and '\nmemory: "6GiB"\n' in text
    assert "3GiB" not in text


def test_homevm_sh_sizes_existing_vm_on_start_only_two_keys():
    """An existing VM is resized when it is STOPPED and about to start
    (ensure / install / resize), editing only cpus + memory: no delete, no
    re-create, so its disk and Chromium profiles survive."""
    sh = (ASSETS / "homevm.sh").read_text()
    ensure = sh.split("\nensure)", 1)[1].split(";;", 1)[0]
    assert "apply_size; limactl start" in ensure
    apply = sh.split("apply_size() {", 1)[1].split("\n}\n", 1)[0]
    assert '[ "$(state)" = Running ] && return 0' in apply
    assert "limactl edit --tty=false --cpus" in apply
    assert "delete" not in apply and "create" not in apply and "disk" not in apply.replace(
        "the disk", "")
    assert 's/^cpus:.*/' in apply and 's/^memory:.*/' in apply


# --- the reaper's choice ----------------------------------------------------------

NOW = 1_800_000_000.0


def _st(tabs: dict, active: dict | None = None, exclusive=None, queue=()):
    return {"tabs": {w: {"task": t, "opened": o} for w, (t, o) in tabs.items()},
            "active": {str(k): v for k, v in (active or {}).items()},
            "exclusive": exclusive, "queue": list(queue)}


def _ids(plan):
    return [(c["tab"], c["why"]) for c in plan]


def test_idle_task_windows_close_recent_ones_stay():
    st = _st({"1": (4218, NOW - 9 * H), "2": (4218, NOW - 8 * H), "3": (4281, NOW - 9 * H)},
             active={4218: NOW - 3 * H, 4281: NOW - 60})
    plan = vm_lease.reap_plan(st, {"1", "2", "3"}, now=NOW, idle=2 * H, cap=8)
    assert _ids(plan) == [("1", "idle"), ("2", "idle")]
    assert {c["task"] for c in plan} == {4218}


def test_lease_holder_waiter_and_recent_task_are_never_reaped():
    old = NOW - 10 * H
    st = _st({"1": (10, old), "2": (11, old), "3": (12, old), "4": (13, old), "5": (14, old)},
             active={13: NOW - 9 * 60},                        # stepped 9 min ago
             exclusive={"key": "task:10", "task": 10, "why": "sign-in", "expires": NOW + 60},
             queue=[{"key": "task:11", "task": 11, "expires": NOW + 30}])
    plan = vm_lease.reap_plan(st, {"1", "2", "3", "4", "5"}, now=NOW, idle=2 * H, cap=1)
    assert sorted(c["tab"] for c in plan) == ["3", "5"]


def test_connection_lease_protects_the_task_it_runs_for():
    st = _st({"1": (4266, NOW - 5 * H)},
             exclusive={"key": "conn:google_photos", "kind": "connection",
                        "slug": "google_photos", "task": 4266, "expires": NOW + 60})
    assert vm_lease.reap_plan(st, {"1"}, now=NOW, idle=2 * H, cap=8) == []


def test_window_just_opened_is_protected_even_without_a_step_stamp():
    st = _st({"1": (7, NOW - 120)})
    assert vm_lease.reap_plan(st, {"1"}, now=NOW, idle=60, cap=0) == []


def test_cap_closes_oldest_idle_first_and_counts_unowned_windows():
    # 10 owned windows, none idle 2h yet, all past the 10-minute guard; plus
    # 2 windows nobody owns (the VM's first window, an app run's window).
    tabs = {str(i): (100 + i, NOW - (30 + i * 5) * 60) for i in range(10)}
    st = _st(tabs)
    live = set(tabs) | {"u1", "u2"}
    plan = vm_lease.reap_plan(st, live, now=NOW, idle=2 * H, cap=8)
    # 12 windows -> 8: the 4 OLDEST owned go (largest i = opened earliest).
    assert _ids(plan) == [("9", "over cap"), ("8", "over cap"),
                          ("7", "over cap"), ("6", "over cap")]
    assert not any(c["tab"].startswith("u") for c in plan)


def test_cap_unreachable_when_everything_is_protected():
    st = _st({str(i): (i, NOW - 60) for i in range(12)})
    assert vm_lease.reap_plan(st, {str(i) for i in range(12)}, now=NOW, idle=2 * H, cap=8) == []


def test_unowned_windows_and_gone_windows_never_chosen():
    st = _st({"gone": (1, NOW - 99 * H)})
    assert vm_lease.reap_plan(st, {"x", "y"}, now=NOW, idle=H, cap=0) == []


def test_idle_and_cap_come_from_settings(monkeypatch):
    st = _st({"1": (1, NOW - 50 * 60), "2": (2, NOW - 40 * 60), "3": (3, NOW - 30 * 60)})
    live = {"1", "2", "3"}
    assert vm_lease.reap_plan(st, live, now=NOW) == []          # default 2h / cap 8
    monkeypatch.setenv("NEO_VM_TAB_IDLE_HOURS", "0.75")         # 45 min
    assert _ids(vm_lease.reap_plan(st, live, now=NOW)) == [("1", "idle")]
    monkeypatch.setenv("NEO_VM_MAX_WINDOWS", "1")
    assert _ids(vm_lease.reap_plan(st, live, now=NOW)) == [("1", "idle"), ("2", "over cap")]
    monkeypatch.setenv("NEO_VM_MAX_WINDOWS", "junk")
    assert vm_lease.max_windows() == vm_lease.MAX_WINDOWS
    assert vm_lease.idle_secs() == 0.75 * H


def test_the_reported_incident_shape():
    """18 windows, 5 tasks (7 from 4218, 8 from 4266, 1 each 3913/4248/4281),
    nothing closing them. With 4281 working now and the rest quiet for 3h,
    only 4281's window survives."""
    tabs, n = {}, 0
    for task, count in ((4218, 7), (4266, 8), (3913, 1), (4248, 1), (4281, 1)):
        for _ in range(count):
            n += 1
            tabs[str(n)] = (task, NOW - 20 * H)
    st = _st(tabs, active={4218: NOW - 3 * H, 4266: NOW - 3 * H, 3913: NOW - 30 * H,
                           4248: NOW - 4 * H, 4281: NOW - 30})
    plan = vm_lease.reap_plan(st, set(tabs), now=NOW, idle=2 * H, cap=8)
    assert len(plan) == 17 and {c["task"] for c in plan} == {4218, 4266, 3913, 4248}


# --- activity stamps --------------------------------------------------------------

def test_note_step_is_throttled(lease_dir, monkeypatch):
    t = [NOW]
    monkeypatch.setattr(vm_lease.time, "time", lambda: t[0])
    vm_lease.note_step(DEV, ALEX, 7)
    p = lease_dir / f"{DEV}.json"
    assert json.loads(p.read_text())["active"]["7"] == NOW
    t[0] = NOW + 30
    vm_lease.note_step(DEV, ALEX, 7)                     # within ACTIVE_EVERY: no write
    assert json.loads(p.read_text())["active"]["7"] == NOW
    t[0] = NOW + vm_lease.ACTIVE_EVERY + 1
    vm_lease.note_step(DEV, ALEX, 7)
    assert json.loads(p.read_text())["active"]["7"] == NOW + vm_lease.ACTIVE_EVERY + 1


# --- reap() against a fake VM -------------------------------------------------------

class FakeVM:
    _real = False

    def __init__(self, windows):
        self.device_id, self.requester, self.label = DEV, ALEX, "Air"
        self.windows = dict(windows)
        self.front = next(iter(self.windows))
        self.log: list[tuple] = []

    def _call(self, cmd, timeout):
        lines = [f"WIN:{w}:{1 if w == self.front else 0}:{base64.b64encode(b't').decode()}:scratch"
                 for w in self.windows]
        return 0, "\n".join(lines + ['{"ok":true,"step":"wins","msg":"%d"}' % len(lines)])

    def _step(self, verb, *args, timeout=30):
        self.log.append((verb, *args))
        if verb == "focus":
            self.front = args[0]
        if verb == "closewin":
            self.front = args[0]
            self.windows.pop(args[0], None)
            self.front = next(iter(self.windows), None)
        return {"ok": True, "step": verb, "msg": "ok"}


def _own(wid, task, age_secs):
    vm_lease.add_tab(DEV, ALEX, wid, task)
    with vm_lease._locked(DEV, ALEX) as st:
        st["tabs"][wid]["opened"] = vm_lease.time.time() - age_secs


def test_reap_closes_idle_windows_and_restores_the_front_window():
    vm = FakeVM({"500": "first", "601": "a", "602": "b", "700": "mine"})
    _own("601", 4218, 5 * H)
    _own("602", 4218, 5 * H)
    _own("700", 4281, 30)
    vm.front = "700"
    out = vm_pool.reap(vm)
    assert out["closed"] == ["601", "602"]
    assert [e for e in vm.log if e[0] == "closewin"] == [("closewin", "601"), ("closewin", "602")]
    assert vm.log[-1] == ("focus", "700")                 # the user's front window is back
    assert set(vm.windows) == {"500", "700"}
    assert vm_lease.tabs_of(DEV, ALEX, 4218) == []
    assert vm_lease.tabs_of(DEV, ALEX, 4281) == ["700"]


def test_reap_dry_run_closes_nothing():
    vm = FakeVM({"601": "a"})
    _own("601", 1, 5 * H)
    out = vm_pool.reap(vm, dry_run=True)
    assert _ids(out["plan"]) == [("601", "idle")] and out["closed"] == []
    assert not [e for e in vm.log if e[0] == "closewin"]


def test_reap_never_closes_while_someone_holds_the_whole_screen():
    vm = FakeVM({"601": "a", "700": "b"})
    _own("601", 1, 5 * H)
    _own("700", 2, 5 * H)
    vm_lease.acquire(DEV, ALEX, 2, why="google sign-in")
    out = vm_pool.reap(vm)
    assert out["closed"] == [] and "task 2 holds the whole screen" in out["skipped"]
    assert [c["tab"] for c in out["plan"]] == ["601"]     # the holder's own is protected
    assert not [e for e in vm.log if e[0] == "closewin"]


def test_new_tab_at_cap_reaps_first(monkeypatch):
    monkeypatch.setenv("NEO_VM_MAX_WINDOWS", "3")
    vm = FakeVM({"601": "a", "602": "b", "603": "c"})
    for i, w in enumerate(("601", "602", "603")):
        _own(w, 10 + i, 30 * 60 + i)                       # past the guard, not 2h idle
    out = vm_pool.maybe_reap(vm, opening=True)
    assert out["cap"] == 2 and out["closed"] == ["603"]    # the oldest one
    assert vm_pool.maybe_reap(vm, opening=False) is None   # fake VM: no background sweep


def test_new_tab_under_cap_does_not_touch_the_vm():
    vm = FakeVM({"601": "a"})
    _own("601", 1, 5 * H)
    assert vm_pool.maybe_reap(vm, opening=True) is None
    assert vm.log == []


# --- guest health -----------------------------------------------------------------

def test_parse_health_reports_used_total_and_warns_over_85():
    ok = hv.parse_health("total_kb=6000000 avail_kb=3000000 swap_used_kb=0 windows=4 "
                         "cpus=4 load=0.50")
    assert ok["mem_total_mb"] == 5859 and ok["mem_used_mb"] == 2929
    assert ok["mem_pct"] == 50.0 and ok["windows"] == 4 and ok["warning"] is None
    hot = hv.parse_health("total_kb=3000000 avail_kb=300000 swap_used_kb=204800 windows=18 "
                          "cpus=2 load=7.1")
    assert hot["mem_pct"] == 90.0 and hot["swap_used_mb"] == 200
    assert "90% used" in hot["warning"] and "18 windows" in hot["warning"]
    edge = hv.parse_health("total_kb=1000 avail_kb=150")
    assert edge["mem_pct"] == 85.0 and edge["warning"] is None     # over 85, not at it
    with pytest.raises(HomeVMError):
        hv.parse_health("vm is Stopped")


def _load_agent():
    spec = importlib.util.spec_from_file_location("neo_vm_agent_res", ASSETS / "vm_agent.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_agent_health_line_reads_proc_meminfo(tmp_path, monkeypatch):
    agent = _load_agent()
    mi = tmp_path / "meminfo"
    mi.write_text("MemTotal:        3000000 kB\nMemFree:          100000 kB\n"
                  "MemAvailable:     300000 kB\nSwapTotal:        500000 kB\n"
                  "SwapFree:         295200 kB\n")
    la = tmp_path / "loadavg"
    la.write_text("7.10 5.00 3.00 2/300 1234\n")
    monkeypatch.setattr(agent, "_x", lambda *a, **k: b"111\n222\n333\n")
    line = agent.health_line(str(mi), str(la))
    h = hv.parse_health(line)
    assert h["mem_pct"] == 90.0 and h["windows"] == 3 and h["swap_used_mb"] == 200
    assert h["load"] == 7.1 and h["warning"]
    assert agent.run_op.__doc__ and "health" in agent.OPS


def test_health_falls_back_to_terminal_for_an_old_agent():
    """An older agent answers "unknown op": the terminal's
    homevm.sh answers instead."""
    calls = []

    def link(device_id, op, args, timeout):
        calls.append(("agent", op))
        return {"ok": False, "msg": "ValueError: unknown op 'health'"}, b""

    def runner(cmd, timeout):
        calls.append(("terminal", cmd.split()[-1]))
        return 0, ('{"ok":true,"step":"health","msg":"total_kb=4000000 avail_kb=2000000 '
                   'swap_used_kb=0 windows=2 cpus=4 load=0.1"}')
    vm = hv.HomeVM(DEV, ALEX, runner=runner, link=link)
    h = vm.health()
    assert calls == [("agent", "health"), ("terminal", "health")]
    assert h["mem_pct"] == 50.0 and h["windows"] == 2


def test_guest_health_never_raises_and_caches():
    class VM:
        device_id, n = DEV, 0

        def health(self, timeout=20):
            VM.n += 1
            return hv.parse_health("total_kb=1000 avail_kb=100 windows=9")
    a = vm_pool.guest_health(VM())
    b = vm_pool.guest_health(VM())
    assert a["mem_pct"] == 90.0 and a["warning"] and b["mem_pct"] == 90.0 and VM.n == 1
    assert vm_pool.cached_guest_health(DEV)["windows"] == 9

    class Dead:
        device_id = "paired-dead"

        def health(self, timeout=20):
            raise HomeVMError("no answer in 110s (the Mac may be asleep)")
    assert "asleep" in vm_pool.guest_health(Dead())["error"]


def test_neo_vm_prints_guest_memory_and_warning():
    spec = importlib.util.spec_from_file_location("neo_vm_cli_res", _REPO / "tools" / "neo_vm.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    guest = hv.parse_health("total_kb=3000000 avail_kb=300000 windows=18 cpus=2 load=7")
    lines = cli.vm_lines({"label": "Air", "device_id": DEV, "lease": None, "queue": [],
                          "resources": {"guest": guest, "owned_windows": 18, "max_windows": 8,
                                        "warning": guest["warning"]}})
    text = "\n".join(lines)
    assert "memory 2636/2929 MB (90.0%)" in text and "18 windows" in text
    assert "WARNING: guest memory 90% used" in text
    assert cli.parser().parse_args(["reap", "--dry-run"]).dry_run is True
    assert cli.parser().parse_args(["resize"]).op == "resize"
