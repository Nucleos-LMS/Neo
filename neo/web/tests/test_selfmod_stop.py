"""``POST /api/selfmod/stop/<branch>``: a super admin halts a promotion that
is going off the rails.

The contract with the engine is a MARKER FILE it checks between steps; this
route writes the marker first, then handles the running process by what the
ledger says it is doing: abort it, cancel the tests, or, when the deploy
branch is being moved or services restarted, leave it to finish that step.
Nothing here signals a process whose argv does not name that exact branch,
and nothing settles the approval: a re-tap can still ship it.

Paths are relative to this file: the gate runs the suite in a detached
worktree and must measure the candidate, not the deployed tree.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

ALEX = "alex@example.com"
HARP = "person13@example.com"
BR = "selfmod/activity-line-2026-11-02"
OTHER = "selfmod/activity-line-2026-11-02-extra"


class _Req:
    def __init__(self, email, body=None):
        self.session = {"user": {"email": email}} if email else {}
        self._body = body or {}
        self.app = type("A", (), {"state": type("S", (), {"store": None})()})()

    async def json(self):
        return self._body


@pytest.fixture()
def route(monkeypatch, tmp_path):
    from neo.web.routes import selfmod as S
    ep = S._promoter()
    monkeypatch.setattr(ep, "_is_super_admin", lambda email: email == ALEX)
    monkeypatch.setattr(ep, "AUDIT_LOG", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(ep, "AUDIT_FALLBACK", tmp_path / "ledger-fallback.jsonl")
    monkeypatch.setattr(S, "STOP_DIR", tmp_path / "promote-stop")
    monkeypatch.setattr(S, "_branch_known", lambda ep, b: b == BR)
    killed: list[dict] = []
    monkeypatch.setattr(S, "_terminate",
                        lambda proc: killed.append(proc) or f"pid {proc['pid']} SIGTERM")
    cancels: list[str] = []
    monkeypatch.setattr(S, "_cancel_github_runs",
                        lambda b: cancels.append(b) or "cancelled 1 Actions run(s)")
    S._test_killed = killed
    S._test_cancels = cancels
    return S


def _ledger(S, *events: str) -> None:
    ep = S._promoter()
    with open(ep.AUDIT_LOG, "a") as fh:
        for i, ev in enumerate(events):
            fh.write(json.dumps({"event": ev, "ts": 1000 + i, "branch": BR}) + "\n")


def _rows(S) -> list[dict]:
    ep = S._promoter()
    return [json.loads(ln) for ln in open(ep.AUDIT_LOG) if ln.strip()]


def _call(S, email, branch=BR):
    resp = S.stop(branch, _Req(email))
    if isinstance(resp, dict):
        return 200, resp
    return resp.status_code, json.loads(resp.body)


def _proc(pid, *branches, unit=None, flag="--branch"):
    return {"pid": pid, "unit": unit,
            "argv": ["python3", "/srv/codehome/tools/neo_promote.py", flag,
                     ",".join(branches), "--approver", ALEX]}


def test_non_super_admin_and_unknown_branch_are_refused(route, monkeypatch):
    S = route
    monkeypatch.setattr(S, "_engine_procs", lambda b: [])
    code, out = _call(S, HARP)
    assert code == 403 and out["error"] == "super_admin_required"
    code, out = _call(S, ALEX, branch="selfmod/nobody-ever-heard-of-this")
    assert code == 404 and out["error"] == "not_found"
    assert not S.STOP_DIR.exists() or not list(S.STOP_DIR.glob("*"))
    code, out = _call(S, None)
    assert code == 401
    code, out = _call(S, ALEX, branch="../etc/passwd")
    assert code == 400


def test_running_engine_before_promoting_is_aborted_marker_first(route, monkeypatch):
    S = route
    _ledger(S, "approved", "launched", "caught_up")
    monkeypatch.setattr(S, "_engine_procs",
                        lambda b: [_proc(4242, BR, unit="neo-promote-abc-1")])
    code, out = _call(S, ALEX)
    assert code == 200 and out["ok"] and out["stage"] == "aborted", out
    marker = S.stop_marker_path(BR)
    assert marker == S.STOP_DIR / "selfmod__activity-line-2026-11-02"
    assert marker.exists() and json.loads(marker.read_text())["by"] == ALEX
    assert [p["pid"] for p in S._test_killed] == [4242]
    assert S._test_cancels == []
    row = [r for r in _rows(S) if r["event"] == "stopped"][-1]
    assert row["branch"] == BR and row["by"] == ALEX and row["stage"] == "aborted"
    assert row["pids"] == [4242] and row["at_event"] == "caught_up"


def test_nothing_running_still_writes_the_marker_and_the_row(route, monkeypatch):
    S = route
    _ledger(S, "approved")
    monkeypatch.setattr(S, "_engine_procs", lambda b: [])
    code, out = _call(S, ALEX)
    assert code == 200 and out["stage"] == "aborted" and out["signalled"] == []
    assert S.stop_marker_path(BR).exists()
    assert [r for r in _rows(S) if r["event"] == "stopped"]


def test_waiting_on_tests_cancels_the_run_and_the_engine(route, monkeypatch):
    S = route
    _ledger(S, "approved", "launched", "gate_tiered", "github_gate_wait")
    monkeypatch.setattr(S, "_engine_procs", lambda b: [_proc(77, BR)])
    code, out = _call(S, ALEX)
    assert code == 200 and out["stage"] == "cancelling_tests"
    assert S._test_cancels == [BR]
    assert [p["pid"] for p in S._test_killed] == [77]
    assert out["note"].startswith("cancelled")
    assert S.stop_marker_path(BR).exists()


def test_mid_restart_is_left_to_finish_the_step(route, monkeypatch):
    S = route
    _ledger(S, "approved", "gates_passed", "promoting")
    monkeypatch.setattr(S, "_engine_procs", lambda b: [_proc(91, BR, unit="neo-promote-x")])
    code, out = _call(S, ALEX)
    assert code == 200 and out["stage"] == "finishing_step"
    assert S._test_killed == [] and S._test_cancels == []
    assert S.stop_marker_path(BR).exists()          # the engine stops after the step
    row = [r for r in _rows(S) if r["event"] == "stopped"][-1]
    assert row["stage"] == "finishing_step" and row["pids"] == [91]


def test_the_approval_is_never_settled_by_a_stop(route, monkeypatch):
    S = route
    ep = S._promoter()
    touched = []
    monkeypatch.setattr(ep, "_settle_open_approval",
                        lambda *a, **k: touched.append(a), raising=False)
    _ledger(S, "approved", "launched")
    monkeypatch.setattr(S, "_engine_procs", lambda b: [_proc(5, BR)])
    _call(S, ALEX)
    assert touched == []
    assert not [r for r in _rows(S) if r["event"] in ("refused", "superseded", "retired")]


def test_only_a_process_naming_that_exact_branch_is_found(monkeypatch, tmp_path):
    """The /proc walk behind _engine_procs: a batch list containing the
    branch counts; a branch that merely shares a prefix, a --check preview,
    and an unrelated python process do not."""
    from neo.web.routes import selfmod as S
    proc = tmp_path / "proc"
    def mk(pid, argv, cgroup="0::/system.slice/neo-promote-abc-1.service\n"):
        d = proc / str(pid)
        d.mkdir(parents=True)
        (d / "cmdline").write_bytes("\0".join(argv).encode() + b"\0")
        (d / "cgroup").write_text(cgroup)
    eng = "/srv/codehome/tools/neo_promote.py"
    mk(10, ["python3", eng, "--branch", BR, "--approver", ALEX])
    mk(11, ["python3", eng, "--branch", OTHER, "--approver", ALEX])
    mk(12, ["python3", eng, "--batch", f"{OTHER},{BR}", "--approver", ALEX],
       cgroup="0::/user.slice/user-0.slice/session-3.scope\n")
    mk(13, ["python3", eng, "--branch", BR, "--check", "--task", "3493"])
    mk(14, ["python3", "-m", "pytest", BR])
    (proc / "self").mkdir()
    real_path = S.Path

    class _P(type(Path())):
        pass
    monkeypatch.setattr(S, "Path", lambda *a: real_path(str(proc)) if a == ("/proc",) else real_path(*a))
    found = S._engine_procs(BR)
    assert sorted(p["pid"] for p in found) == [10, 12], found
    assert {p["pid"]: p["unit"] for p in found} == {10: "neo-promote-abc-1", 12: None}


def test_marker_path_never_leaves_the_stop_dir():
    from neo.web.routes import selfmod as S
    assert S.stop_marker_path("selfmod/a/b-2026-11-02").name == "selfmod__a__b-2026-11-02"
    assert S.stop_marker_path("selfmod/x").parent == S.STOP_DIR
