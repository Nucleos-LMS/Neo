"""``GET /api/selfmod/branch/<name>``: the one endpoint behind the promotion
page (/settings/build/<branch>, Lane 12).

The page exists because a refusal's full reason, the gate's GitHub run, the
files a branch touches and every prior attempt lived in four different places
(the card truncates, the journal needs SSH). This suite pins the contract the
SPA renders from: the pending record with its files list, ledger events with
their reason text UNTRUNCATED, the attempts table, the GitHub statuses with
their target_url, and `running` from the live process scan.

Paths are relative to this file: the gate runs the suite in a detached
worktree and must measure the candidate, not the deployed tree.
"""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

ALEX = "alex@example.com"
HARP = "person13@example.com"
BR = "selfmod/promotion-page-2026-11-02"
DEPLOY_SHA = "d" * 40
SHA = "a" * 40
BASE = "b" * 40
C1, C2 = "1" * 40, "2" * 40

# Long enough that any truncation anywhere between the ledger and the JSON
# response would show. Refusal reasons really are this long — a new-failures
# refusal names every test.
LONG_REASON = ("1 test(s) fail on this branch that pass on the deploy branch "
               "(baseline 0 failing, candidate 1), and fail again when re-run:\n"
               + "\n".join(f"  neo/web/tests/test_thing.py::test_case_{i}"
                           for i in range(40)))


class _Req:
    def __init__(self, email):
        self.session = {"user": {"email": email}} if email else {}
        # No .app.state.store: the card-title lookup must fail soft, not 500.


GIT_CALLS: list[tuple] = []


def _fake_git(*args):
    GIT_CALLS.append(args)
    key = " ".join(args)
    outs = {
        f"rev-parse origin/unify/identity-vault-p0 origin/{BR}":
            f"{DEPLOY_SHA}\n{SHA}",
        # One `git log` carries every commit's sha, subject and body.
        f"log --no-merges --format=%x1e%H%x00%s%x00%B {DEPLOY_SHA}..{SHA}": (
            f"\x1e{C1}\x00Grow the healthz pin\x00Grow the healthz pin\n\n"
            "Authorized-By: alex@example.com\n"
            f"\x1e{C2}\x00Add the latency block\x00Add the latency block\n\n"
            "Authorized-By: jordan@example.com\n"),
        f"merge-base {DEPLOY_SHA} {SHA}": BASE,
        f"diff --name-status {BASE}..{SHA}":
            "M\tneo/web/app.py\nA\tneo/web/tests/test_new.py\nR100\told.py\tnew.py",
        f"rev-list --count {SHA}..{DEPLOY_SHA}": "0",
    }
    return outs.get(key, "")


@pytest.fixture()
def route(monkeypatch, tmp_path):
    from neo.web.routes import selfmod as S
    ep = S._promoter()
    monkeypatch.setattr(ep, "_is_super_admin", lambda email: email == ALEX)
    monkeypatch.setattr(ep, "DEPLOY_BRANCH", "unify/identity-vault-p0")
    monkeypatch.setattr(ep, "AUDIT_LOG", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(ep, "AUDIT_FALLBACK", tmp_path / "ledger-fallback.jsonl")
    monkeypatch.setattr(ep, "_is_ancestor", lambda a, b: True)
    monkeypatch.setattr(ep, "branch_signals", lambda *a, **k: {"already_landed": False})
    monkeypatch.setattr(ep, "task_for_branch", lambda b: 3051 if b == BR else None)
    monkeypatch.setattr(ep, "_github_commit_status", lambda sha: {
        "state": "failure",
        "statuses": [
            {"context": "neo-gate/web", "state": "failure",
             "target_url": "https://github.com/o/r/actions/runs/1001",
             "description": "2 failed"},
            {"context": "neo-gate/core", "state": "success",
             "target_url": "https://github.com/o/r/actions/runs/1002",
             "description": None},
        ]})
    monkeypatch.setattr(S, "_git", _fake_git)
    GIT_CALLS.clear()
    S._clear_git_memos()
    monkeypatch.setattr(S, "_shipping_now", lambda ep, b: None)
    monkeypatch.setattr(S, "_promoting_branches", lambda: frozenset())
    return S


def _ledger(S, *recs: dict) -> None:
    ep = S._promoter()
    with open(ep.AUDIT_LOG, "a") as fh:
        for rec in recs:
            fh.write(json.dumps(rec) + "\n")


def _attempt(S, branch=BR, status="refused", detail=None, sha=SHA):
    ep = S._promoter()
    conn = ep._conn()
    try:
        conn.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
            " detail, prev_deploy_sha, created_at, decided_at)"
            " VALUES (?,?,?,?,?,?,?,?)",
            (branch, sha[:12], ALEX, status, detail, DEPLOY_SHA[:12],
             int(time.time()) - 60, int(time.time())))
        conn.commit()
    finally:
        conn.close()


def _call(S, email, branch=BR):
    resp = S.branch_detail(branch, _Req(email))
    if isinstance(resp, dict):
        return 200, resp
    return resp.status_code, json.loads(resp.body)


def test_role_gate_and_branch_validation(route):
    S = route
    code, out = _call(S, HARP)
    assert code == 403 and out["error"] == "super_admin_required"
    code, out = _call(S, None)
    assert code == 401
    for bad in ("../etc/passwd", "-rf", "a b", "x;y", ""):
        code, out = _call(S, ALEX, branch=bad)
        assert code == 400, bad


def test_unknown_branch_is_404(route):
    code, out = _call(route, ALEX, branch="selfmod/nobody-ever-heard-of-this")
    assert code == 404 and out["error"] == "not_found"


def test_page_payload_carries_everything_the_page_shows(route):
    S = route
    _ledger(
        S,
        {"event": "approved", "ts": 100, "branch": BR, "sha": SHA[:12],
         "approver": ALEX},
        {"event": "github_gate_wait", "ts": 110, "branch": BR,
         "contexts": ["neo-gate/web"]},
        {"event": "refused", "ts": 120, "branch": BR, "reason": LONG_REASON},
        {"event": "promoted", "ts": 90, "branch": "selfmod/someone-else",
         "sha": "ffff"},
    )
    _attempt(S, status="refused", detail=LONG_REASON)
    code, out = _call(S, ALEX)
    assert code == 200

    # The pending record: same derivation as /pending, plus files + emails.
    p = out["pending"]
    assert p["sha"] == SHA and p["fast_forward"] is True and p["behind"] == 0
    assert [c["subject"] for c in p["commits"]] == [
        "Grow the healthz pin", "Add the latency block"]
    assert all(c["authorized_by"] for c in p["commits"])
    assert p["authorized_by_emails"] == [ALEX, "jordan@example.com"]
    assert p["files"] == [
        {"status": "M", "path": "neo/web/app.py"},
        {"status": "A", "path": "neo/web/tests/test_new.py"},
        {"status": "R100", "path": "new.py", "from": "old.py"},
    ]
    assert p["task_number"] == 3051 and out["task_number"] == 3051

    # Events: this branch only, oldest first, reason NEVER truncated.
    assert [e["event"] for e in out["events"]] == [
        "approved", "github_gate_wait", "refused"]
    assert out["events"][-1]["reason"] == LONG_REASON

    # Attempts: the real table rows, full detail.
    assert len(out["attempts"]) == 1
    a = out["attempts"][0]
    assert a["status"] == "refused" and a["detail"] == LONG_REASON
    assert a["approver"] == ALEX

    # GitHub: context + state + the run link, the engine's own read.
    gh = out["github"]
    assert gh["sha"] == SHA and gh["state"] == "failure"
    red = [s for s in gh["statuses"] if s["state"] == "failure"]
    assert red[0]["context"] == "neo-gate/web"
    assert red[0]["target_url"].endswith("/runs/1001")

    # Nothing is promoting it, so the page must not offer Stop.
    assert out["running"] is False
    # No card anywhere: the title falls back to the branch as a sentence.
    assert out["title"] == "Promotion page"


def test_running_reflects_the_live_process_scan(route, monkeypatch):
    S = route
    monkeypatch.setattr(S, "_promoting_branches", lambda: frozenset({BR}))
    code, out = _call(S, ALEX)
    assert code == 200 and out["running"] is True
    # procfs unreadable: fall back to the open-approval signal, not a crash.
    monkeypatch.setattr(S, "_promoting_branches", lambda: None)
    monkeypatch.setattr(S, "_shipping_now",
                        lambda ep, b: {"sha": SHA, "approver": ALEX, "since": 1})
    code, out = _call(S, ALEX)
    assert code == 200 and out["running"] is True


def test_branch_gone_from_origin_still_renders_history(route, monkeypatch):
    """A refused-then-retired branch has no origin ref; the page is where its
    reasons are read, so the endpoint answers from the ledger + attempts and
    points GitHub at the last attempt's sha."""
    S = route
    gone = "selfmod/retired-long-ago"
    _ledger(S, {"event": "refused", "ts": 50, "branch": gone,
                "reason": LONG_REASON})
    _attempt(S, branch=gone, status="retired", detail="dead end", sha=SHA)
    asked = []
    ep = S._promoter()
    monkeypatch.setattr(ep, "_github_commit_status",
                        lambda sha: asked.append(sha) or {"state": "success",
                                                          "statuses": []})
    code, out = _call(S, ALEX, branch=gone)
    assert code == 200
    assert out["pending"] is None
    assert out["events"][0]["reason"] == LONG_REASON
    assert out["attempts"][0]["status"] == "retired"
    assert asked == [SHA[:12]]
