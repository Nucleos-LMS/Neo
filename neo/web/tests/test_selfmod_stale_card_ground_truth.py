"""A card's status must reflect reality even when its commit reached the
deploy branch through a path this engine never recorded.

A change can be committed straight onto the deploy branch (never pushed as
its own branch on origin) while its approval card still sits in the thread. The ledger had no row for it and the
audit log no event, so `card_status_payload` fell through to its default and
the card said "waiting" forever. Tapping it anyway walked into
`--check-provenance`'s `git fetch origin <branch>`, which fails with "couldn't
find remote ref" for a branch that was never (or no longer) on origin — a
refusal for work that had ALREADY SHIPPED. A shipped card must never read as
waiting, or offer to ship again.

The fix is one fact that every path shares, checked as ground truth instead
of trusting only rows/events this engine itself wrote: a commit that is
already an ancestor of the live deploy tip has shipped, full stop, whether it
got there through the normal promote flow, a hand commit, or a sibling
branch's catch-up merge.
"""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

ALEX = "alex@example.com"
BRANCH = "selfmod/rollback-bug1-bug2-2026-11-07-2026-11-07"
OTHER_BRANCH = "selfmod/still-pending-2026-11-08"
SHA = "8ab4effc8825aaaaaaaaaaaaaaaaaaaaaaaaaaaa"
OTHER_SHA = "9fee00112233aaaaaaaaaaaaaaaaaaaaaaaaaaa"
DEPLOY_TIP = "56dd613eaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


@pytest.fixture()
def ep(tmp_path, monkeypatch):
    """The engine against a throwaway state.db — see
    test_selfmod_resolve_handback.py for why paths come from __file__."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("ECHO_DEPLOY_BRANCH", "deploy")
    sys.path.insert(0, str(_ROOT / "tools"))
    import neo_promote

    return importlib.reload(neo_promote)


@pytest.fixture()
def route(ep, monkeypatch):
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    from neo.web.routes import selfmod as mod

    monkeypatch.setattr(ep, "_is_super_admin", lambda email: email == ALEX)
    monkeypatch.setattr(ep, "branch_signals", lambda *a, **k: {})
    monkeypatch.setattr(mod, "_staging_state", lambda b: (False, None))
    monkeypatch.setattr(mod, "_recent_events", lambda b, **k: [])
    return mod


def _git_stub(branch_head: str = ""):
    """Answers `rev-parse origin/<deploy>` and `rev-parse origin/<branch>`
    only; everything else empty, the same shape every other selfmod test
    uses `_git` monkeypatched for."""
    def _git(*args):
        if len(args) >= 2 and args[0] == "rev-parse":
            if args[1] == "origin/deploy":
                return DEPLOY_TIP
            if args[1] == f"origin/{BRANCH}":
                return branch_head
        return ""
    return _git


# --------------------------------------------------------------------------- #
# card_status_payload: the status a reloaded/second-tab card renders
# --------------------------------------------------------------------------- #

def test_a_card_whose_commit_already_shipped_elsewhere_flips_to_promoted(route, ep, monkeypatch):
    """No ledger row, no audit event (nothing went through this engine for
    this branch), and the branch was never pushed to origin — exactly the
    rollback-bug1-bug2 shape. Ancestry against the live deploy tip must still
    recognize the commit is live."""
    monkeypatch.setattr(route, "_git", _git_stub())
    monkeypatch.setattr(ep, "_is_ancestor", lambda a, b: (a, b) == (SHA, DEPLOY_TIP))

    out = route.card_status_payload({"branch": BRANCH, "sha": SHA}, ALEX)["selfmod"]

    assert out["status"] == "promoted", out
    assert "deploy" in (out["detail"] or "")


def test_a_genuinely_pending_commit_still_waits(route, ep, monkeypatch):
    """Guard against a false positive: when the commit is NOT yet an
    ancestor of the deploy tip, the default 'waiting' status must be
    untouched."""
    monkeypatch.setattr(route, "_git", _git_stub())
    monkeypatch.setattr(ep, "_is_ancestor", lambda a, b: False)

    out = route.card_status_payload({"branch": BRANCH, "sha": SHA}, ALEX)["selfmod"]

    assert out["status"] == "waiting", out


def test_an_explicit_ledger_verdict_still_wins_over_the_fallback(route, ep, monkeypatch):
    """The ancestry check is a FALLBACK for when nothing else has an
    opinion — it must never override a real, more specific ledger verdict
    (e.g. a refusal recorded for a branch whose old head happens to also be
    reachable from deploy some other way)."""
    import time

    now = int(time.time())
    conn = ep._conn()
    try:
        conn.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
            " detail, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (BRANCH, SHA, ALEX, "refused", "1 test(s) fail", now))
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setattr(route, "_git", _git_stub())
    # Even though ancestry says "already shipped", a real refused verdict for
    # this exact sha, newer than anything else, must still be reported.
    monkeypatch.setattr(ep, "_is_ancestor", lambda a, b: True)

    out = route.card_status_payload({"branch": BRANCH, "sha": SHA}, ALEX)["selfmod"]

    assert out["status"] == "refused", out


# --------------------------------------------------------------------------- #
# The tap: must short-circuit to success, never crash on a missing branch ref
# --------------------------------------------------------------------------- #

def test_tapping_an_already_shipped_card_short_circuits_without_touching_the_engine(
        route, ep, monkeypatch):
    """THE LIVE BUG. Tapping the stale card used to reach --check-provenance's
    `git fetch origin <branch>` and come back with a raw 'couldn't find
    remote ref' refusal. The tap must recognize the commit already shipped
    and never call the engine at all."""
    monkeypatch.setattr(route, "_as_owner", lambda argv, env, **k: (["true"], {}))
    monkeypatch.setattr(route, "_git", _git_stub())
    monkeypatch.setattr(ep, "_is_ancestor", lambda a, b: (a, b) == (SHA, DEPLOY_TIP))
    engine_calls = []
    monkeypatch.setattr(route, "_run_engine",
                        lambda *a, **k: engine_calls.append(a) or (_ for _ in ()).throw(
                            AssertionError("the engine must not be invoked for already-shipped work")))

    status, payload = route._approve_branch(BRANCH, SHA, ALEX)

    assert status == 200, payload
    assert payload["already_shipped"] is True
    assert payload["sha"] == SHA
    assert engine_calls == []


def test_a_branch_still_genuinely_pending_reaches_the_engine_as_before(route, ep, monkeypatch):
    """Guard: the short-circuit must not swallow normal approvals."""
    monkeypatch.setattr(route, "_as_owner", lambda argv, env, **k: (["true"], {}))
    monkeypatch.setattr(route, "_git", _git_stub())
    monkeypatch.setattr(ep, "_is_ancestor", lambda a, b: False)
    import subprocess as _sp
    fake = _sp.CompletedProcess(args=[], returncode=0, stdout='{"sha": "%s"}\n' % OTHER_SHA, stderr="")
    engine_calls = []

    def _fake_run_engine(*a, **k):
        engine_calls.append(a)
        if "--record-approval" in a:
            return _sp.CompletedProcess(args=[], returncode=0,
                                        stdout='{"approval_id": 7}\n', stderr="")
        return fake

    monkeypatch.setattr(route, "_run_engine", _fake_run_engine)

    status, payload = route._approve_branch(OTHER_BRANCH, "", ALEX)

    assert status == 200, payload
    assert payload["sha"] == OTHER_SHA
    assert "already_shipped" not in payload
    assert len(engine_calls) == 2   # --check-provenance, then --record-approval


# --------------------------------------------------------------------------- #
# approve_and_launch / _approve_batch: never launch a promotion for a commit
# that is already on the deploy branch
# --------------------------------------------------------------------------- #

def test_approve_and_launch_never_launches_for_an_already_shipped_branch(route, monkeypatch):
    monkeypatch.setattr(route, "_approve_branch", lambda b, w, e: (
        200, {"ok": True, "already_shipped": True, "branch": b, "sha": SHA,
              "detail": "already on deploy"}))
    monkeypatch.setattr(route, "_launch_promotion", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not launch a promotion for already-shipped work")))

    status, payload = route.approve_and_launch(BRANCH, SHA, ALEX)

    assert status == 200
    assert payload["already_shipped"] is True


def test_approve_batch_skips_the_launcher_when_every_branch_already_shipped(route, monkeypatch):
    monkeypatch.setattr(route, "_approve_branch", lambda b, w, e: (
        200, {"ok": True, "already_shipped": True, "branch": b, "sha": SHA,
              "detail": "already on deploy"}))
    monkeypatch.setattr(route, "_launch_batch", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not launch a batch with nothing to ship")))

    status, payload = route._approve_batch([{"branch": BRANCH, "sha": SHA}], ALEX)

    assert status == 200, payload
    assert payload["accepted"] == []
    assert payload["already_shipped"] == [
        {"branch": BRANCH, "sha": SHA, "detail": "already on deploy"}]


def test_approve_batch_only_launches_the_branches_with_something_to_ship(route, monkeypatch):
    """Mixed batch: one card's commit already shipped, one is genuinely
    new. Only the new one may reach the launcher."""
    def _fake_approve(branch, want, email):
        if branch == BRANCH:
            return 200, {"ok": True, "already_shipped": True, "branch": branch,
                        "sha": SHA, "detail": "already on deploy"}
        return 200, {"ok": True, "branch": branch, "sha": OTHER_SHA, "approval_id": 9}

    launched_with = {}

    def _fake_launch_batch(names, approver):
        launched_with["names"] = names
        return {"runner": "systemd-run", "unit": "neo-promote-batch-test"}

    monkeypatch.setattr(route, "_approve_branch", _fake_approve)
    monkeypatch.setattr(route, "_launch_batch", _fake_launch_batch)

    status, payload = route._approve_batch(
        [{"branch": BRANCH, "sha": SHA}, {"branch": OTHER_BRANCH, "sha": OTHER_SHA}], ALEX)

    assert status == 200, payload
    assert launched_with["names"] == [OTHER_BRANCH]
    assert [a["branch"] for a in payload["accepted"]] == [OTHER_BRANCH]
    assert [a["branch"] for a in payload["already_shipped"]] == [BRANCH]
