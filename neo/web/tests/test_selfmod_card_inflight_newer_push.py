"""A push DURING a promotion must not make the card offer a tap the server
refuses, and must not be lost when that promotion finishes.

Regression: a branch was approved and its batch was in flight, then a newer
commit was pushed to the branch. card_status_payload's
stale-approval decay saw the head move and fell back to "waiting" + "Approve &
ship", while _approve_branch -> _shipping_now 409'd every tap ("A promotion of
this branch is already running"). The card and the tap now ask the SAME
question (_shipping_now, incl. its _promoter_alive check).

And when that run settled, the engine's blind `push --delete` of the branch
would have thrown the newer commit away — so it now keeps a branch whose head did not
ship (_retire_shipped_branch).
"""
from __future__ import annotations

import importlib
import subprocess
import sys
import time
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(_ROOT))

ADMIN = "admin@example.com"
BRANCH = "selfmod/free-personal-account-2026-12-20"
OLD = "a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1"
NEW = "b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2b2"
DEPLOY_TIP = "56dd613eaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"


@pytest.fixture()
def ep(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("ECHO_DEPLOY_BRANCH", "deploy")
    sys.path.insert(0, str(_ROOT / "tools"))
    import neo_promote

    mod = importlib.reload(neo_promote)
    audits: list = []
    monkeypatch.setattr(mod, "_audit", lambda ev, **f: audits.append((ev, f)))
    mod._test_audits = audits
    return mod


@pytest.fixture()
def route(ep, monkeypatch):
    monkeypatch.setenv("VULCAN_MULTI_USER", "1")
    from neo.web.routes import selfmod as mod

    monkeypatch.setattr(mod, "_promoter", lambda: ep)
    monkeypatch.setattr(ep, "_is_super_admin", lambda email: email == ADMIN)
    monkeypatch.setattr(ep, "branch_signals", lambda *a, **k: {})
    monkeypatch.setattr(mod, "_staging_state", lambda b: (False, None))
    monkeypatch.setattr(mod, "_recent_events", lambda b, **k: [])
    monkeypatch.setattr(ep, "_is_ancestor", lambda a, b: False)

    def _git(*args):
        if len(args) >= 2 and args[0] == "rev-parse":
            if args[1] == "origin/deploy":
                return DEPLOY_TIP
            if args[1] == f"origin/{BRANCH}":
                return NEW
        return ""
    monkeypatch.setattr(mod, "_git", _git)
    return mod


def _row(ep, status: str, sha: str, *, age: int, decided: bool = False) -> None:
    now = int(time.time())
    conn = ep._conn()
    try:
        conn.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
            " detail, created_at, decided_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (BRANCH, sha, ADMIN, status, None, now - age,
             (now - age + 60) if decided else None))
        conn.commit()
    finally:
        conn.close()


def _card(route):
    return route.card_status_payload({"branch": BRANCH, "sha": NEW}, ADMIN)["selfmod"]


# --------------------------------------------------------------------------- #
# The card and the tap agree while an older commit is shipping
# --------------------------------------------------------------------------- #

def test_push_during_a_live_promotion_shows_in_flight_not_approve(route, ep, monkeypatch):
    # Past the launch grace, so _shipping_now has to ask _promoter_alive.
    _row(ep, "approved", OLD, age=route._INFLIGHT_GRACE_SECS + 600)
    monkeypatch.setattr(route, "_promoter_alive", lambda e, b: True)

    out = _card(route)

    assert out["status"] == "promoting", out
    assert out["shipping_sha"] == OLD
    assert out["head_sha"] == NEW
    assert "a1a1a1a" in out["detail"] and "b2b2b2b" in out["detail"], out
    assert "next round" in out["detail"]
    # ...and the tap the card no longer offers really would be refused.
    code, payload = route._approve_branch(BRANCH, NEW, ADMIN)
    assert code == 409 and payload["error"] == "already_shipping", payload


def test_in_batch_reads_use_the_same_answer(route, ep, monkeypatch):
    """The thread/list poll goes through status_batch(); same verdict."""
    _row(ep, "approved", OLD, age=route._INFLIGHT_GRACE_SECS + 600)
    monkeypatch.setattr(route, "_promoter_alive", lambda e, b: True)
    monkeypatch.setattr(route.StatusBatch, "head", lambda self, b: NEW if b == BRANCH else DEPLOY_TIP)
    monkeypatch.setattr(route.StatusBatch, "events", lambda self, b: [])

    with route.status_batch(ep):
        out = _card(route)

    assert out["status"] == "promoting", out
    assert out["shipping_sha"] == OLD


def test_dead_promoter_offers_the_fresh_yes(route, ep, monkeypatch):
    """An open approval with no live promoter is not in flight: same as
    _shipping_now, the card goes back to waiting for the new head."""
    _row(ep, "approved", OLD, age=route._INFLIGHT_GRACE_SECS + 600)
    monkeypatch.setattr(route, "_promoter_alive", lambda e, b: False)

    out = _card(route)

    assert out["status"] == "waiting", out
    assert not out["shipping_sha"]
    assert route._shipping_now(ep, BRANCH) is None


# --------------------------------------------------------------------------- #
# After the run settles: the newer commit is waiting, not "promoted"
# --------------------------------------------------------------------------- #

def test_after_the_older_commit_ships_the_newer_head_waits(route, ep, monkeypatch):
    _row(ep, "promoted", OLD, age=600, decided=True)
    monkeypatch.setattr(ep, "_is_ancestor", lambda a, b: a == OLD and b == DEPLOY_TIP)

    out = _card(route)

    assert out["status"] == "waiting", out
    assert not out["shipping_sha"]


def test_a_card_stamped_with_the_shipped_sha_still_waits_for_the_newer_head(
        route, ep, monkeypatch):
    """The card approved at OLD keeps that sha in its meta. Ground truth
    must ask about the branch HEAD, or the card reads "already on deploy"
    while NEW sits unshipped on the branch."""
    _row(ep, "promoted", OLD, age=600, decided=True)
    monkeypatch.setattr(ep, "_is_ancestor", lambda a, b: a == OLD and b == DEPLOY_TIP)

    out = route.card_status_payload({"branch": BRANCH, "sha": OLD}, ADMIN)["selfmod"]

    assert out["status"] == "waiting", out


def test_promoted_row_still_wins_when_the_head_is_live(route, ep, monkeypatch):
    _row(ep, "promoted", OLD, age=600, decided=True)
    monkeypatch.setattr(ep, "_is_ancestor", lambda a, b: b == DEPLOY_TIP)

    assert _card(route)["status"] == "promoted"


# --------------------------------------------------------------------------- #
# The engine keeps a branch whose head did not ship
# --------------------------------------------------------------------------- #

def _sh(cwd, *args):
    return subprocess.run(["git", *args], cwd=str(cwd), check=True,
                          capture_output=True, text=True).stdout.strip()


@pytest.fixture()
def repos(tmp_path, ep, monkeypatch):
    origin = tmp_path / "origin.git"
    _sh(tmp_path, "init", "-q", "--bare", str(origin))
    work = tmp_path / "work"
    _sh(tmp_path, "init", "-q", "-b", "deploy", str(work))
    for k, v in (("user.email", "t@example.com"), ("user.name", "t"),
                 ("commit.gpgsign", "false")):
        _sh(work, "config", k, v)
    _sh(work, "commit", "-q", "--allow-empty", "-m", "base")
    _sh(work, "remote", "add", "origin", str(origin))
    _sh(work, "checkout", "-q", "-b", BRANCH)
    _sh(work, "commit", "-q", "--allow-empty", "-m", "approved")
    _sh(work, "push", "-q", "origin", "deploy", BRANCH)
    _sh(work, "checkout", "-q", "deploy")
    _sh(work, "merge", "-q", "--ff-only", BRANCH)      # the promotion landed
    monkeypatch.setattr(ep, "REPO", work)
    return origin, work


def _on_origin(origin) -> bool:
    return bool(_sh(origin, "for-each-ref", f"refs/heads/{BRANCH}"))


def test_a_fully_shipped_branch_is_deleted(ep, repos):
    origin, _ = repos
    assert ep._retire_shipped_branch(BRANCH) is True
    assert not _on_origin(origin)


def test_a_commit_pushed_mid_promotion_is_kept(ep, repos, tmp_path):
    origin, _ = repos
    other = tmp_path / "other"
    _sh(tmp_path, "clone", "-q", "-b", BRANCH, str(origin), str(other))
    for k, v in (("user.email", "t@example.com"), ("user.name", "t"),
                 ("commit.gpgsign", "false")):
        _sh(other, "config", k, v)
    _sh(other, "commit", "-q", "--allow-empty", "-m", "newer push")
    _sh(other, "push", "-q", "origin", BRANCH)
    newer = _sh(other, "rev-parse", "HEAD")

    assert ep._retire_shipped_branch(BRANCH) is False
    assert _on_origin(origin)
    assert _sh(origin, "rev-parse", f"refs/heads/{BRANCH}") == newer
    assert ("branch_kept_unshipped", {"branch": BRANCH, "sha": newer[:12]}) \
        in ep._test_audits
