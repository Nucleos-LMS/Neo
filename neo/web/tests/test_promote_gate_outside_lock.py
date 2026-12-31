"""The slow half of a promotion runs OUTSIDE the deploy lock, and a gate that
measured nothing is never a pass.

Stall (audit #7): a promotion took the deploy lock FIRST and then waited for
its GitHub CI legs (up to NEO_PROMOTE_GITHUB_WAIT, ~37 min for the slowest
leg) while holding it. Every other promotion queued behind that wait, and
auto-ship held every card "another promotion is running" the whole time:
approve -> shipped took a median of ~45 min. The candidate measurement is
cached by sha, so measuring the up-to-date branch head BEFORE taking the lock
leaves only the merge + restart inside it.

Zero-collect (systemic #6): a suite leg that collected no tests (pytest exit
5) or could not find its path (exit 4) printed no FAILED lines, so the local
gate read it as "no failures" -- green. And the gate passed the launching
turn's token, autorecord dirs and PYTHONPATH through to the suites.

Paths are relative to __file__ (the promotion gate runs this suite in a
detached worktree).
"""
from __future__ import annotations

import contextlib
import importlib
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "tools"))


@pytest.fixture()
def ep(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "promote.db"))
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(tmp_path / "promotions.jsonl"))
    import neo_promote
    importlib.reload(neo_promote)
    monkeypatch.setattr(neo_promote, "LOCK_PATH", tmp_path / "deploy.lock")
    return neo_promote


def _wire(ep, monkeypatch, *, up_to_date: bool):
    events: list[str] = []

    @contextlib.contextmanager
    def fake_lock(label):
        events.append("lock")
        yield

    def fake_git(*args, **kw):
        if args[:1] == ("fetch",):
            return ""
        if args[:1] == ("rev-parse",):
            return "c" * 40 if "selfmod/" in args[-1] else "d" * 40
        if args[:2] == ("merge-base", "--is-ancestor"):
            if not up_to_date:
                raise subprocess.CalledProcessError(1, "git")
            return ""
        raise AssertionError(f"unexpected git {args}")

    monkeypatch.setattr(ep, "_deploy_lock", fake_lock)
    monkeypatch.setattr(ep, "_git", fake_git)
    monkeypatch.setattr(ep, "_check_tests",
                        lambda sha: events.append(f"measure {sha[:4]}") or "ok")
    monkeypatch.setattr(ep, "_promote_locked",
                        lambda branch, **kw: events.append("ship") or {"ok": True})
    return events


def test_the_candidate_is_measured_before_the_deploy_lock(ep, monkeypatch):
    events = _wire(ep, monkeypatch, up_to_date=True)
    ep.promote("selfmod/x-2026-01-01", approver="owner@example.com")
    assert events == ["measure cccc", "lock", "ship"]


def test_a_branch_needing_catch_up_is_not_pre_measured(ep, monkeypatch):
    # Its candidate is the catch-up merge made under the lock; measuring the
    # stale head first would only add a wait.
    events = _wire(ep, monkeypatch, up_to_date=False)
    ep.promote("selfmod/x-2026-01-01", approver="owner@example.com")
    assert events == ["lock", "ship"]


def test_a_failed_pre_measurement_never_refuses_by_itself(ep, monkeypatch):
    events = _wire(ep, monkeypatch, up_to_date=True)

    def boom(sha):
        events.append("measure")
        raise ep.PromotionRefused("GitHub statuses unreadable", environmental=True)

    monkeypatch.setattr(ep, "_check_tests", boom)
    out = ep.promote("selfmod/x-2026-01-01", approver="owner@example.com")
    assert out == {"ok": True}
    assert events == ["measure", "lock", "ship"]


def test_skip_tests_and_check_only_do_not_pre_measure(ep, monkeypatch):
    events = _wire(ep, monkeypatch, up_to_date=True)
    ep.promote("selfmod/x-2026-01-01", approver="owner@example.com", skip_tests=True)
    ep.promote("selfmod/x-2026-01-01", approver="owner@example.com", check_only=True)
    assert "measure cccc" not in events


# --- a leg that ran nothing is not green -----------------------------------

def _leg(rc: int, out: str):
    return subprocess.CompletedProcess(["pytest"], rc, stdout=out, stderr="")


@pytest.mark.parametrize("rc,out", [
    (5, "\nno tests ran in 0.01s\n"),
    (4, "ERROR: file or directory not found: neo/web/tests/\n\nno tests ran in 0.01s\n"),
    (3, "INTERNALERROR> boom\n"),            # pytest crashed before running
])
def test_a_leg_that_collected_nothing_refuses(ep, rc, out):
    with pytest.raises(ep.PromotionRefused) as e:
        ep._leg_verdict("web", "candidate", "a" * 40, _leg(rc, out))
    assert "no tests" in str(e.value).lower()
    assert not getattr(e.value, "environmental", False)


def test_a_leg_that_ran_tests_is_judged_by_its_failures(ep):
    out = "FAILED neo/web/tests/test_x.py::test_y - boom\n1 failed, 9 passed in 1.0s\n"
    assert ep._leg_verdict("web", "candidate", "a" * 40, _leg(1, out)) == {
        "neo/web/tests/test_x.py::test_y"}
    assert ep._leg_verdict("web", "candidate", "a" * 40,
                           _leg(0, "10 passed in 1.0s\n")) == set()


# --- the turn's environment never reaches the suites ------------------------

@pytest.mark.parametrize("var", [
    "NEO_TURN_TOKEN", "ECHO_TURN_TOKEN", "PYTHONPATH",
    "NEO_AUTORECORD_ROOT", "ECHO_AUTORECORD_DIR", "SOME_NEW_AUTORECORD_FLAG",
    # a proposed change's own code runs here
    "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
])
def test_turn_env_is_dropped_from_the_suite_env(ep, var):
    env = ep._gate_suite_env({var: "leak", "HOME": "/home/x"})
    assert var not in env
    assert env["HOME"] == "/home/x"
