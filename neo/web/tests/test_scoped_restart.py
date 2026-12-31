"""Promotions restart only the units that can be running the changed code.

Avery: "I'm iterating a lot on the UI but it's always restarting
workers and threads." The three layers are already separate services — the
SPA is a static bundle behind nginx, neo-web is the client API,
neo-sessions/neo-slack are the thread runtime — but every promotion restarted
ALL of SERVICES regardless of what changed, so a pure UI ship cut every
in-flight turn. These tests pin the scoping and, above all, its fail-closed
edges: anything unclassifiable must keep the full restart set.
"""
from __future__ import annotations



import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "tools"))

from neo.web.tests.test_selfmod_promotion import (  # noqa: E402 — shares the real-git world
    ALEX, TRAILER, _commit, _run, _selfmod_branch, world,  # noqa: F401
)



@pytest.fixture(autouse=True)
def _no_leaked_scope():
    """Several tests here stub _restart(), so the _RESTART_UNITS scope they
    set is never consumed. Left on the module, the NEXT file's real
    _restart() would restart that stale scope instead of SERVICES
    (test_sessions_drain_before_restart failed only when run after this
    file). Reset it after every test."""
    yield
    ep = sys.modules.get("neo_promote")
    if ep is not None:
        ep._RESTART_UNITS = None
        ep._RESTART_LENIENT = False

def _units(ep, monkeypatch, files):
    monkeypatch.setattr(ep, "_git", lambda *a: "\n".join(files))
    return ep._units_for_change("aaaa", "bbbb")


# --- what each change class needs ----------------------------------------------

def test_a_spa_only_change_needs_no_restart(world, monkeypatch):
    ep = world[0]
    units, note = _units(ep, monkeypatch,
                         ["web/src/App.tsx", "web/index.html"])
    assert units == []
    assert "no restarts" in note


def test_docs_and_tests_need_no_restart(world, monkeypatch):
    ep = world[0]
    units, _ = _units(ep, monkeypatch,
                      ["README.md", "docs/guide.rst",
                       "neo/web/tests/test_x.py", "neo/tests/test_y.py"])
    assert units == []


def test_a_static_asset_needs_no_restart(world, monkeypatch):
    """neo/web/static is read off disk per request (StaticFiles, /sw.js,
    legacy_static) and the merge updates the deployed tree in place — no
    unit holds it in memory, so even neo-web keeps running."""
    ep = world[0]
    units, note = _units(ep, monkeypatch,
                         ["neo/web/static/site-redesign/styles.css",
                          "neo/web/static/icons/acme.svg",
                          "web/src/App.tsx", "README.md"])
    assert units == []
    assert "no restarts" in note


def test_static_plus_runtime_code_keeps_the_full_restart_set(world, monkeypatch):
    """A static asset riding along with runtime code must not shrink the
    scope — the code half still has to be loaded by every unit."""
    ep = world[0]
    units, _ = _units(ep, monkeypatch,
                      ["neo/web/static/style.css", "neo/web/routes/tasks.py"])
    assert units == list(ep.SERVICES)


# --- the fail-closed edges (each of these being wrong cuts live turns OR
# --- leaves prod running code it never loaded) ----------------------------------

def test_runtime_code_keeps_the_full_restart_set(world, monkeypatch):
    ep = world[0]
    units, _ = _units(ep, monkeypatch, ["neo/web/routes/tasks.py"])
    assert units == list(ep.SERVICES)


def test_a_mixed_diff_keeps_the_full_restart_set(world, monkeypatch):
    ep = world[0]
    units, _ = _units(ep, monkeypatch,
                      ["web/src/App.tsx", "neo/core/runner.py"])
    assert units == list(ep.SERVICES)


def test_config_files_keep_the_full_restart_set(world, monkeypatch):
    ep = world[0]
    units, _ = _units(ep, monkeypatch, ["requirements.txt"])
    assert units == list(ep.SERVICES)


def test_an_unreadable_diff_fails_closed(world, monkeypatch):
    ep = world[0]

    def boom(*a):
        raise RuntimeError("git went away")

    monkeypatch.setattr(ep, "_git", boom)
    units, note = ep._units_for_change("aaaa", "bbbb")
    assert units == list(ep.SERVICES)
    assert "unreadable" in note


def test_an_empty_diff_fails_closed(world, monkeypatch):
    ep = world[0]
    units, _ = _units(ep, monkeypatch, [])
    assert units == list(ep.SERVICES)


# --- _restart() consumes the scope ----------------------------------------------

def _recording_run(calls):
    def fake(cmd, **kw):
        calls.append(list(cmd))
        class R:
            returncode = 0
            stdout = "active"
            stderr = ""
        return R()
    return fake


def test_an_empty_scope_touches_no_unit(world, monkeypatch):
    ep = world[0]
    calls: list[list[str]] = []
    monkeypatch.setattr(ep.subprocess, "run", _recording_run(calls))
    ep._RESTART_UNITS = []
    ep._restart()
    assert calls == []
    assert ep._RESTART_UNITS is None, "the scope must be consumed, not leak"


def test_a_scoped_restart_touches_only_its_units(world, monkeypatch):
    ep = world[0]
    calls: list[list[str]] = []
    monkeypatch.setattr(ep.subprocess, "run", _recording_run(calls))
    monkeypatch.setattr(ep, "_my_host_unit", lambda: None)
    ep._RESTART_UNITS = [ep.SERVICE]
    ep._restart()
    restarted = {c[-1] for c in calls if c[:3] == ["sudo", "-n", "systemctl"]}
    assert restarted == {ep.SERVICE}


def test_no_scope_still_restarts_everything(world, monkeypatch):
    """A caller that sets nothing gets the pre-scoping behavior — the safe
    default for every path this change did not touch."""
    ep = world[0]
    calls: list[list[str]] = []
    monkeypatch.setattr(ep.subprocess, "run", _recording_run(calls))
    monkeypatch.setattr(ep, "_my_host_unit", lambda: None)
    ep._RESTART_UNITS = None
    ep._restart()
    restarted = [c[-1] for c in calls if c[:3] == ["sudo", "-n", "systemctl"]]
    assert restarted == list(ep.SERVICES)


# --- through promote() itself ----------------------------------------------------

def test_a_spa_only_promotion_restarts_nothing(world, monkeypatch):
    ep, origin, seed, deployed, _tmp = world
    branch = "selfmod/ui-2026-11-14"
    _run("git", "checkout", "-q", "-b", branch, "deploy", cwd=seed)
    (seed / "web").mkdir()
    sha = _commit(seed, "web/App.tsx", "ui v2\n", "fix: ui polish")
    _run("git", "push", "-q", "origin", branch, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)
    ep.record_approval(branch, sha, ALEX)

    scopes: list = []
    plans: list[dict] = []
    monkeypatch.setattr(ep, "_restart",
                        lambda: scopes.append(ep._RESTART_UNITS))
    monkeypatch.setattr(ep, "_finish_plan_write",
                        lambda p: plans.append(dict(p)))

    out = ep.promote(branch, approver=ALEX, skip_tests=True)
    assert out["ok"] and out["sha"] == sha
    assert scopes == [[]], "a UI-only ship must not touch the thread runtime"
    assert out["restarted"] is False and out["units"] == []
    assert plans and plans[0]["units_remaining"] == []


def test_a_static_only_promotion_restarts_nothing(world, monkeypatch):
    ep, origin, seed, deployed, _tmp = world
    branch = "selfmod/static-2026-11-15"
    _run("git", "checkout", "-q", "-b", branch, "deploy", cwd=seed)
    (seed / "neo" / "web" / "static").mkdir(parents=True, exist_ok=True)
    sha = _commit(seed, "neo/web/static/style.css", "body{}\n",
                  "fix: css polish")
    _run("git", "push", "-q", "origin", branch, cwd=seed)
    _run("git", "checkout", "-q", "deploy", cwd=seed)
    ep.record_approval(branch, sha, ALEX)

    scopes: list = []
    monkeypatch.setattr(ep, "_restart",
                        lambda: scopes.append(ep._RESTART_UNITS))

    out = ep.promote(branch, approver=ALEX, skip_tests=True)
    assert out["ok"] and out["sha"] == sha
    assert scopes == [[]], "a static-only ship must not restart any unit"
    assert out["restarted"] is False and out["units"] == []


def test_a_code_promotion_still_restarts_everything(world, monkeypatch):
    ep, origin, seed, _deployed, _tmp = world
    branch, sha = _selfmod_branch(seed, origin,
                                  name="selfmod/code-2026-11-14")
    ep.record_approval(branch, sha, ALEX)

    scopes: list = []
    monkeypatch.setattr(ep, "_restart",
                        lambda: scopes.append(ep._RESTART_UNITS))

    out = ep.promote(branch, approver=ALEX, skip_tests=True)
    assert out["ok"]
    assert scopes == [list(ep.SERVICES)]
    assert out["restarted"] is True and out["units"] == list(ep.SERVICES)


def test_a_rollback_restarts_the_same_scope(world, monkeypatch):
    ep, origin, seed, _deployed, _tmp = world
    branch, sha = _selfmod_branch(seed, origin,
                                  name="selfmod/bad-2026-11-14")
    ep.record_approval(branch, sha, ALEX)

    scopes: list = []
    monkeypatch.setattr(ep, "_restart",
                        lambda: scopes.append(ep._RESTART_UNITS))
    # Healthy on the pre-flight, unhealthy after the promote restart,
    # healthy again after the rollback.
    healths = iter([(True, '{"ok":true}'),
                    (False, "loop_stalled_secs=999"),
                    (True, '{"ok":true}')])
    monkeypatch.setattr(ep, "_healthy", lambda timeout=None: next(healths))

    with pytest.raises(ep.PromotionRefused, match="ROLLED BACK"):
        ep.promote(branch, approver=ALEX, skip_tests=True)
    assert scopes == [list(ep.SERVICES), list(ep.SERVICES)]
