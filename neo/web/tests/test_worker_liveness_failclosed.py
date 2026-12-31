"""Worker liveness must be procfs-based and FAIL CLOSED.

the super admin: one task reached reaper "attempt 4" with three workers
stacked, which slowed the whole app and left the task unanswered.

Chain: `_live_worker_ages` shelled out to `ps` and swallowed every exception
as None (observed 9x in 40min in prod, while a hand-run `ps` took 0.01s -- so
the failure was specific to running inside the async app). Both callers then
treated None as "no worker": the reaper fell back to a jsonl-mtime check that
a HUNG worker always fails (a hang stops writing), so it re-dispatched onto a
task that already had a live worker, and the spawn guard's `if ages:` is
falsy for None so it spawned too. Stacked workers clobber each other's output
jsonl and every run's reply gets thrown away.

Fixes pinned here: procfs (nothing to time out, no child to reap) + treat
None as "assume alive, do not spawn" at BOTH call sites.
"""
from __future__ import annotations

import subprocess
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.routes import tasks as vt  # noqa: E402


# --- the scan itself ----------------------------------------------------------

@pytest.fixture
def decoys():
    """Two live processes whose task numbers are prefix-colliding."""
    procs = [
        subprocess.Popen([sys.executable, "-c", "import time;time.sleep(30)",
                          "-m", "neo.web.neo_worker", tn])
        for tn in ("18840", "1884")
    ]
    time.sleep(2.0)
    yield procs
    for p in procs:
        p.kill()


def test_scan_finds_the_exact_task_and_not_a_prefix(decoys):
    """The property is "1884 does not match 18840", NOT "this machine runs
    exactly one worker for 1884".

    The scan reads the WHOLE of /proc, so an equality assertion on the pid
    list makes every other process on the box part of the test. Any second
    copy of this suite -- and the promotion gate runs two, baseline then
    candidate, on a box that also runs the real Neo -- puts another argv
    ending in "1884" in /proc and refuses the branch under test for a
    collision that has nothing to do with it.

    So: assert the decoy this task owns is FOUND and the prefix-colliding
    one is ABSENT, which is the whole invariant, and say nothing about
    strangers."""
    wide, exact = decoys
    got = vt._live_worker_ages(1884)
    assert got is not None, "a readable procfs must never report failure"
    pids = {pid for pid, _ in got}
    assert exact.pid in pids, "the exact task's worker must be seen"
    assert wide.pid not in pids, (
        "1884 must not match 18840 -- the task number is the LAST argv token"
    )

    wide_pids = {pid for pid, _ in vt._live_worker_ages(18840)}
    assert wide.pid in wide_pids
    assert exact.pid not in wide_pids


def test_scan_reports_a_plausible_age(decoys):
    # Same reason as above: pick OUR decoy out of the scan rather than
    # assuming it is the only worker for 1884 on the machine.
    _, exact = decoys
    age, = [age for pid, age in vt._live_worker_ages(1884) if pid == exact.pid]
    assert 0 <= age <= 60, f"age from /proc stat starttime looks wrong: {age}"


def test_absent_task_is_empty_list_not_none():
    """[] and None mean OPPOSITE things to the callers: [] = safe to spawn,
    None = liveness unknown, do not spawn. Conflating them is the bug."""
    assert vt._live_worker_ages(987654) == []


def test_scan_uses_no_subprocess(monkeypatch):
    """The whole point: no `ps`, so there is nothing to time out or reap."""
    def _boom(*a, **k):
        raise AssertionError("liveness scan must not shell out")

    monkeypatch.setattr(subprocess, "run", _boom)
    monkeypatch.setattr(subprocess, "Popen", _boom)
    assert vt._live_worker_ages(987654) == []


def test_unreadable_procfs_reports_none(monkeypatch):
    monkeypatch.setattr("os.listdir", lambda p: (_ for _ in ()).throw(OSError("nope")))
    assert vt._live_worker_ages(1) is None


# --- fail-closed at the spawn guard ------------------------------------------

def test_spawn_defers_when_liveness_unknown(monkeypatch):
    """None must NOT spawn. `if ages:` was falsy for None, which is how a
    duplicate landed on a task that already had a worker."""
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: None)
    spawned = []
    monkeypatch.setattr(subprocess, "Popen",
                        lambda *a, **k: spawned.append(a) or None)
    vt._spawn_neo_run(app=None, store=None,
                       task={"task_number": 4242, "workspace": "/tmp"},
                       prompt="hi")
    assert spawned == [], "liveness UNKNOWN must defer the spawn, not proceed"


def test_spawn_skips_when_a_worker_is_already_live(monkeypatch):
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: [(999, 12)])
    spawned = []
    monkeypatch.setattr(subprocess, "Popen",
                        lambda *a, **k: spawned.append(a) or None)
    vt._spawn_neo_run(app=None, store=None,
                       task={"task_number": 4242, "workspace": "/tmp"},
                       prompt="hi")
    assert spawned == []


# --- fail-closed in the reaper -----------------------------------------------

def test_reaper_source_does_not_redispatch_on_unknown():
    """The reaper's None branch must terminate the iteration, never fall
    through to the mtime guard (which a hang always fails) and re-dispatch."""
    import inspect
    src = inspect.getsource(vt.reap_unanswered_web_runs)
    i = src.index("if live is None:")
    j = src.index("live_healthy", i) if "live_healthy" in src[i:] else i + 1400
    head = src[i:min(j, i + 1400)]
    head = head[:head.index("        else:")] if "        else:" in head else head
    assert "continue" in head, "the unknown branch must skip this task"
    assert "_run_output_is_fresh" not in head, (
        "the mtime fallback is exactly what a hung worker defeats"
    )


def test_guard_reports_age_without_crashing(monkeypatch, caplog):
    """Regression for the guard that never guarded: it formatted its own log
    line with int(max(ages)) over (pid, age) TUPLES, raised TypeError, and the
    bare `except Exception: pass` turned that into a silent spawn."""
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: [(101, 5), (202, 77)])
    spawned = []
    monkeypatch.setattr(subprocess, "Popen",
                        lambda *a, **k: spawned.append(a) or None)
    with caplog.at_level("INFO"):
        vt._spawn_neo_run(app=None, store=None,
                           task={"task_number": 4242, "workspace": "/tmp"},
                           prompt="hi")
    assert spawned == []
    assert "77" in caplog.text, "should report the OLDEST worker's age"
