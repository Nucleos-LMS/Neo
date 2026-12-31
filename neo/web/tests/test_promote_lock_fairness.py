"""The deploy lock is a FIFO, and the gate waits only on the legs it runs.

A 9-branch batch fell back to its per-branch loop,
which released and re-took the deploy lock within ~1s per branch. Four single
taps queued behind it polled LOCK_NB every QUEUE_POLL_SECS and never won once
in 7 hours — every re-take read as "queue_advanced", so they never timed out
either. The lock now hands itself to the OLDEST live ticket, and a batch
re-enters at the back between branches.

Same diag: the full gate passed no suites to _failures_at, which on GitHub
means "wait on every configured context", including neo-gate/spa for a
change that never touched web/.

Paths are relative to __file__ (the promotion gate runs this suite in a
detached worktree; a hardcoded install path would measure the deployed code).
"""
from __future__ import annotations

import importlib
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
TOOLS = ROOT / "tools"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TOOLS))

# Env a Neo turn leaks into child processes that would point them at the
# deployed tree or make every Store() raise (memory: turn env breaks
# worktree tests).
_TURN_ENV = ("PYTHONPATH", "NEO_AUTORECORD_ROOT", "ECHO_AUTORECORD_ROOT",
             "NEO_TURN_TOKEN", "ECHO_TURN_TOKEN")


@pytest.fixture()
def ep(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "promote.db"))
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(tmp_path / "promotions.jsonl"))
    import neo_promote
    importlib.reload(neo_promote)
    monkeypatch.setattr(neo_promote, "LOCK_PATH", tmp_path / "deploy.lock")
    monkeypatch.setattr(neo_promote, "QUEUE_POLL_SECS", 0.1)
    return neo_promote


def _child_env(tmp_path: Path) -> dict:
    env = {k: v for k, v in os.environ.items() if k not in _TURN_ENV}
    env["NEO_STATE_DB"] = str(tmp_path / "promote.db")
    env["ECHO_PROMOTE_LOG"] = str(tmp_path / "promotions.jsonl")
    env["VULCAN_ENV"] = "test"
    return env


# One script, two roles. The BATCH runs the real promote_many loop with only
# promote() faked (to hold the real _deploy_lock for a while, like a ship). The
# SINGLE is a queued tap: it waits until branch 1 holds the lock, then queues.
_SCRIPT = textwrap.dedent("""
    import sys, time
    from pathlib import Path
    tools, role, lock, log = sys.argv[1:5]
    sys.path.insert(0, tools)
    import neo_promote as ep
    ep.LOCK_PATH = Path(lock)

    def mark(what):
        with open(log, "a") as f:
            f.write(what + "\\n")

    if role == "batch":
        ep.QUEUE_POLL_SECS = 0.1
        def fake_promote(branch, **kw):
            with ep._deploy_lock(branch):
                mark("start " + branch)
                if branch == "b1":
                    # Hold until the single has visibly queued, so the test is
                    # about ORDER, not about who happened to arrive first.
                    q = ep._deploy_queue_dir()
                    for _ in range(300):
                        if any(q.iterdir()):
                            break
                        time.sleep(0.02)
                    time.sleep(0.3)
                else:
                    time.sleep(0.3)
                mark("end " + branch)
            return {"ok": True, "sha": "0" * 40, "pushed": True}
        ep.promote = fake_promote
        ep._content_refused = lambda b: None
        out = ep.promote_many(["b1", "b2"], skip_tests=True)
        mark("batch ok=%s" % out.get("ok"))
    else:
        # A real waiter polls every 5s in prod; a slow poller is exactly the
        # one the old scramble starved. FIFO must not depend on poll speed.
        ep.QUEUE_POLL_SECS = 0.5
        for _ in range(500):
            if "start b1" in open(log).read():
                break
            time.sleep(0.02)
        else:
            # b1 never took the lock within 10s: the batch is slow BEFORE its
            # first branch (a real `git fetch` in the prefilter on
            # CI). Say so instead of racing ahead and reading as starvation.
            mark("single gave up waiting for b1")
        with ep._deploy_lock("single"):
            mark("start single")
            time.sleep(0.2)
            mark("end single")
""")


def test_a_queued_single_runs_between_a_batchs_branches(tmp_path):
    script = tmp_path / "role.py"
    script.write_text(_SCRIPT)
    lock = tmp_path / "deploy.lock"
    log = tmp_path / "order.log"
    log.write_text("")
    env = _child_env(tmp_path)
    batch = subprocess.Popen([sys.executable, str(script), str(TOOLS), "batch",
                              str(lock), str(log)], env=env, cwd=str(tmp_path),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    single = subprocess.Popen([sys.executable, str(script), str(TOOLS), "single",
                               str(lock), str(log)], env=env, cwd=str(tmp_path),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        out_b, _ = batch.communicate(timeout=60)
        out_s, _ = single.communicate(timeout=60)
    finally:
        for p in (batch, single):
            if p.poll() is None:
                p.kill()
    assert batch.returncode == 0, out_b.decode()[-2000:]
    assert single.returncode == 0, out_s.decode()[-2000:]
    lines = log.read_text().splitlines()
    assert "single gave up waiting for b1" not in lines, (
        "the batch took over 10s to start its FIRST branch, so the single "
        "never saw it ship and queued first; that is setup latency in "
        "promote_many before the lock (a network call?), not a FIFO bug. "
        f"log: {lines}")
    order = [l for l in lines if l.startswith(("start", "end"))]
    assert order == ["start b1", "end b1", "start single", "end single",
                     "start b2", "end b2"], (
        f"order was {order}: the batch re-took the deploy lock for its next "
        "branch ahead of a tap that queued while branch 1 shipped — the "
        "2026-12-17 starvation (4 taps, 7h)")
    # Nobody left a ticket behind.
    assert not any((tmp_path / "deploy.lock.queue").iterdir())


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", ""])
    p.wait()
    for _ in range(300):
        if not Path(f"/proc/{p.pid}").exists():
            return p.pid
        time.sleep(0.01)
    pytest.skip("could not obtain a reaped pid")


def test_dead_and_stale_tickets_are_pruned_not_waited_on(ep, tmp_path, monkeypatch):
    # Bounded: an unpruned ticket would otherwise be waited on for the full
    # 2.5h patience ceiling. A broken prune must fail in seconds.
    monkeypatch.setattr(ep, "QUEUE_MAX_SECS", 2)
    monkeypatch.setattr(ep, "QUEUE_PATIENCE_RENEWALS", 0)
    q = ep._deploy_queue_dir()
    q.mkdir(parents=True)
    # Older than anything we will take: a waiter whose pid is gone...
    dead = q / f"{1:020d}-{_dead_pid()}"
    dead.write_text("selfmod/gone deploy")
    # ...and a PID-REUSE ghost: pid 1 is alive, but the ticket has not been
    # refreshed for longer than any live waiter would leave it.
    ghost = q / f"{2:020d}-1"
    ghost.write_text("selfmod/ghost deploy")
    old = time.time() - ep.DEPLOY_TICKET_STALE_SECS - 60
    os.utime(ghost, (old, old))
    t0 = time.time()
    with ep._deploy_lock("selfmod/me"):
        took = time.time() - t0
    assert took < 2, f"waited {took:.1f}s behind tickets nobody holds"
    assert not dead.exists() and not ghost.exists(), "dead tickets must be swept"
    assert not any(q.iterdir()), "our own ticket must leave the queue too"


def test_a_live_older_ticket_goes_first(ep, tmp_path):
    """The other half of pruning: a LIVE, fresh ticket ahead of us is a real
    waiter, so even a free lock is not ours until that ticket leaves."""
    import threading
    q = ep._deploy_queue_dir()
    q.mkdir(parents=True)
    sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        ahead = q / f"{1:020d}-{sleeper.pid}"
        ahead.write_text("selfmod/first deploy")
        threading.Timer(1.5, ahead.unlink).start()
        t0 = time.time()
        with ep._deploy_lock("selfmod/second"):
            took = time.time() - t0
    finally:
        sleeper.kill()
        sleeper.wait()
    assert took >= 1.3, (
        f"took a free lock after {took:.1f}s while an older live ticket was "
        "still queued — that is the scramble, not a FIFO")


def test_the_full_gate_waits_only_on_its_own_legs(ep, monkeypatch):
    """A full python gate (no web/ change) must not wait on
    neo-gate/spa: pass suites=legs, keep the cache write full-gate-only, and
    carry the un-run leg's baseline ids into what it caches."""
    contexts = ("neo-gate/web", "neo-gate/core",
                "neo-gate/voice", "neo-gate/spa")
    monkeypatch.setattr(ep, "SUITES_ON", "github")
    monkeypatch.setattr(ep, "GITHUB_CONTEXTS", contexts)
    asked: list = []

    def fake_github(commit, label, *, only_files=None, contexts=None):
        asked.append((label, contexts))
        return set()

    monkeypatch.setattr(ep, "_failures_from_github", fake_github)
    monkeypatch.setattr(ep, "_git", lambda *a, **k: "b" * 40)
    monkeypatch.setattr(ep, "change_class_of",
                        lambda cand, base: ("code", ep.PY_LEGS, ["neo/core/x.py"]))
    spa_id = "github:neo-gate/spa"
    monkeypatch.setattr(ep, "_baseline_failures", lambda sha: {spa_id})
    monkeypatch.setattr(ep, "_baseline_cache_read", lambda sha: None)
    monkeypatch.setattr(ep, "_cache_read_by_tree", lambda sha: None)
    writes: list = []
    monkeypatch.setattr(ep, "_baseline_cache_write",
                        lambda sha, f: writes.append((sha, set(f))))
    note = ep._check_tests("c" * 40)
    assert "no new failures" in note
    cand_calls = [c for (label, c) in asked if label == "candidate"]
    assert cand_calls, "the candidate was never measured"
    assert all(c is not None and "neo-gate/spa" not in c for c in cand_calls), (
        f"the full gate waited on {cand_calls}: every configured context, "
        "including neo-gate/spa for a change that never touched web/")
    assert set(cand_calls[0]) == set(contexts) - {"neo-gate/spa"}
    # Still cached (it IS a full python gate), with spa inherited from base.
    assert writes and writes[-1][0] == "c" * 40
    assert spa_id in writes[-1][1], (
        "the cached measurement dropped the un-run spa leg's baseline ids; "
        "seeded as the next baseline, a pre-existing spa failure reads as new")


def test_a_partial_gate_still_does_not_cache(ep, monkeypatch):
    monkeypatch.setattr(ep, "SUITES_ON", "github")
    monkeypatch.setattr(ep, "GITHUB_CONTEXTS", ("neo-gate/web", "neo-gate/spa"))
    monkeypatch.setattr(ep, "_failures_from_github",
                        lambda commit, label, *, only_files=None, contexts=None: set())
    monkeypatch.setattr(ep, "_git", lambda *a, **k: "b" * 40)
    monkeypatch.setattr(ep, "change_class_of",
                        lambda cand, base: ("tests", ("web",), ["neo/web/tests/t.py"]))
    monkeypatch.setattr(ep, "_baseline_failures", lambda sha: set())
    monkeypatch.setattr(ep, "_baseline_cache_read", lambda sha: None)
    monkeypatch.setattr(ep, "_cache_read_by_tree", lambda sha: None)
    writes: list = []
    monkeypatch.setattr(ep, "_baseline_cache_write",
                        lambda sha, f: writes.append(sha))
    ep._check_tests("c" * 40)
    assert "c" * 40 not in writes, "a partial measurement must never be cached"


def test_local_mode_runs_the_same_suites_with_or_without_py_legs(ep, monkeypatch):
    """Local-suite equivalence (diag note): the plan _failures_at builds for
    suites=PY_LEGS is exactly the unnarrowed one, since SUITES are PY_LEGS."""
    assert tuple(s for s, _t, _c in ep.SUITES) == ep.PY_LEGS
    assert all((s in ep.PY_LEGS) for s, _t, _c in ep.SUITES)
