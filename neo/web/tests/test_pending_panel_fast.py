"""GET /api/selfmod/pending is a cheap read.

On prod it took 2.8-3.4 s on nearly every call. The Settings > Build panel
reloads it on a 60 s beat, so each read outlived the 15 s fetch window and
paid `git fetch origin` (~1 s) inline, then re-derived every pending branch's
git facts (log, is-ancestor, rev-list, branch_signals: ~1 s) and opened three
ledger connections per branch.

What must hold:
 1. The request thread never runs `git fetch`; the fetch is single-flight in
    a daemon thread and the request does not wait for it.
 2. A second read with unchanged shas runs no branch_signals and no per-branch
    git at all; a moved branch (new sha) is recomputed, and only that one.
 3. Ledger state (approved / shipping / task) is never cached and is read
    through ONE connection per read.
 4. The memo is bounded and never pins a failed signals read.
"""
from __future__ import annotations

import sqlite3
import sys
import threading
import time
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from neo.web.routes import selfmod as sm  # noqa: E402

ME = "alex@example.org"
DEPLOY = "deploy-main"
DEPLOY_SHA = "d" * 40


class _Counts(dict):
    def bump(self, k):
        self[k] = self.get(k, 0) + 1


@pytest.fixture
def world(tmp_path, monkeypatch):
    """Origin has selfmod/a, selfmod/b, selfmod/c with commits and
    selfmod/merged with none. Every expensive read is counted."""
    if hasattr(sm, "_git_facts"):
        sm._git_facts.clear()
    counts = _Counts()
    db = tmp_path / "engine.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE selfmod_promotions (id INTEGER PRIMARY KEY, branch TEXT,"
              " sha TEXT, approver TEXT, status TEXT, detail TEXT, created_at INT,"
              " decided_at INT)")
    c.execute("CREATE TABLE selfmod_branch_tasks (branch TEXT, task_number INT)")
    now = int(time.time())
    # selfmod/a: approved at its head, still in its launch grace -> shipping.
    c.execute("INSERT INTO selfmod_promotions (branch, sha, approver, status,"
              " created_at) VALUES ('selfmod/a', ?, ?, 'approved', ?)",
              ("a" * 40, ME, now - 10))
    c.execute("INSERT INTO selfmod_branch_tasks VALUES ('selfmod/b', 22)")
    c.commit()
    c.close()
    heads = {"selfmod/a": "a" * 40, "selfmod/b": "b" * 40, "selfmod/c": "c" * 40,
             "selfmod/merged": DEPLOY_SHA}
    state = {"heads": heads, "signals_raise": set()}

    def _conn():
        counts.bump("engine_conn")
        return sqlite3.connect(db)

    def _is_ancestor(a, b):
        counts.bump("is_ancestor")
        return b != "c" * 40          # selfmod/c is behind

    def branch_signals(branch, head, deploy):
        counts.bump("branch_signals")
        if branch in state["signals_raise"]:
            raise RuntimeError("git said no")
        return {"stale_files": [branch], "already_landed": False}

    def _pending_approval(branch, sha):
        counts.bump("engine_pending_approval")
        c2 = _conn()
        try:
            return c2.execute("SELECT id FROM selfmod_promotions WHERE branch=? AND sha=?"
                              " AND status='approved'", (branch, sha)).fetchone()
        finally:
            c2.close()

    def task_for_branch(branch):
        counts.bump("engine_task_for_branch")
        return 22 if branch == "selfmod/b" else None

    eng = types.SimpleNamespace(
        DEPLOY_BRANCH=DEPLOY, BRANCH_PREFIX="selfmod/", LOCK_PATH=str(tmp_path / "lock"),
        _conn=_conn, _is_ancestor=_is_ancestor, branch_signals=branch_signals,
        _pending_approval=_pending_approval, task_for_branch=task_for_branch)

    def _git(*args):
        counts.bump("git " + args[0])
        if args[0] == "rev-parse" and args[1] == f"origin/{DEPLOY}":
            return DEPLOY_SHA
        if args[0] == "rev-parse":
            return state["heads"].get(args[1].removeprefix("origin/"), "")
        if args[0] == "for-each-ref":
            return "\n".join(f"origin/{b} {s}" for b, s in state["heads"].items())
        if args[0] == "log" and "--no-merges" in args:
            base, _, head = args[-1].partition("..")
            if head == base:
                return ""
            return f"\x1e{head[:1] * 40}\x00Thing {head[:1]}\x00Thing\n\nAuthorized-By: {ME}\n"
        if args[0] == "rev-list":
            return "3"
        return ""

    monkeypatch.setattr(sm, "_promoter", lambda: eng)
    monkeypatch.setattr(sm, "_git", _git)
    return types.SimpleNamespace(counts=counts, eng=eng, state=state)


def _per_branch_git(counts):
    return {k: v for k, v in counts.items()
            if k in ("git log", "git rev-list", "is_ancestor", "branch_signals")}


# 2. a second read with unchanged shas re-derives nothing -----------------------

def test_second_read_with_unchanged_shas_runs_no_branch_git(world):
    first = sm._pending_branches(world.eng)
    assert [b["branch"] for b in first] == ["selfmod/a", "selfmod/b", "selfmod/c"]
    assert world.counts["branch_signals"] == 3
    world.counts.clear()
    second = sm._pending_branches(world.eng)
    assert second == first
    assert _per_branch_git(world.counts) == {}, world.counts
    # Only the two list-wide reads remain: the deploy tip and the ref list.
    assert world.counts.get("git rev-parse") == 1
    assert world.counts.get("git for-each-ref") == 1


def test_a_moved_branch_is_recomputed_and_only_that_one(world):
    sm._pending_branches(world.eng)
    world.counts.clear()
    world.state["heads"]["selfmod/b"] = "e" * 40
    out = sm._pending_branches(world.eng)
    assert world.counts["branch_signals"] == 1
    assert world.counts["git log"] == 1
    b = next(x for x in out if x["branch"] == "selfmod/b")
    assert b["sha"] == "e" * 40 and b["commits"][0]["sha"] == "e" * 12


def test_payload_facts_are_right(world):
    out = {b["branch"]: b for b in sm._pending_branches(world.eng)}
    a, b, c = out["selfmod/a"], out["selfmod/b"], out["selfmod/c"]
    assert a["approved"] is True and a["shipping"]["sha"] == "a" * 40
    assert b["approved"] is False and b["shipping"] is None
    assert b["task_number"] == 22 and a["task_number"] is None
    assert a["fast_forward"] is True and a["behind"] == 0
    assert c["fast_forward"] is False and c["behind"] == 3
    assert c["stale_files"] == ["selfmod/c"]
    assert a["commits"] == [{"sha": "a" * 12, "subject": "Thing a",
                             "authorized_by": True}]


# 3. ledger state: uncached, one connection --------------------------------------

def test_ledger_state_is_read_live_through_one_connection(world, tmp_path):
    sm._pending_branches(world.eng)
    world.counts.clear()
    out = {b["branch"]: b for b in sm._pending_branches(world.eng)}
    assert world.counts.get("engine_conn") == 1, world.counts
    assert out["selfmod/b"]["approved"] is False
    # A new approval shows on the very next read, with no sha moving.
    c = sqlite3.connect(tmp_path / "engine.db")
    c.execute("INSERT INTO selfmod_promotions (branch, sha, approver, status, created_at)"
              " VALUES ('selfmod/b', ?, ?, 'approved', ?)", ("b" * 40, ME, int(time.time())))
    c.execute("INSERT INTO selfmod_branch_tasks VALUES ('selfmod/c', 33)")
    c.commit()
    c.close()
    out = {b["branch"]: b for b in sm._pending_branches(world.eng)}
    assert out["selfmod/b"]["approved"] is True
    assert out["selfmod/b"]["shipping"]["sha"] == "b" * 40
    assert out["selfmod/c"]["task_number"] == 33


# 4. the memo ----------------------------------------------------------------------

def test_a_failed_signals_read_is_retried_not_pinned(world):
    world.state["signals_raise"].add("selfmod/c")
    out = {b["branch"]: b for b in sm._pending_branches(world.eng)}
    assert "stale_files" not in out["selfmod/c"]
    world.state["signals_raise"].clear()
    world.counts.clear()
    out = {b["branch"]: b for b in sm._pending_branches(world.eng)}
    assert world.counts["branch_signals"] == 1
    assert out["selfmod/c"]["stale_files"] == ["selfmod/c"]


def test_the_memo_is_bounded(world, monkeypatch):
    monkeypatch.setattr(sm, "_GIT_FACTS_MAX", 5)
    for i in range(12):
        world.state["heads"]["selfmod/b"] = f"{i:x}" * 40
        sm._pending_branches(world.eng)
    assert len(sm._git_facts) <= 5


# 1. the fetch never runs on the request thread ----------------------------------

def test_pending_never_fetches_on_the_request_thread(world, monkeypatch):
    release = threading.Event()
    fetches: list[str] = []
    real_run = sm.subprocess.run

    def fake_run(argv, **kw):
        if argv[:2] == ["git", "fetch"]:
            fetches.append(threading.current_thread().name)
            release.wait(10)
            return types.SimpleNamespace(returncode=0, stdout="", stderr="")
        return real_run(argv, **kw)

    monkeypatch.setattr(sm, "_as_owner", lambda argv, env: (argv, env))
    monkeypatch.setattr(sm.subprocess, "run", fake_run)
    monkeypatch.setattr(sm, "_require_super_admin", lambda request: (ME, None))
    monkeypatch.setattr(sm, "_stager", lambda: types.SimpleNamespace(
        staging_config=lambda: None))
    monkeypatch.setattr(sm, "_FETCH_MEMO_SECS", 0.0)
    sm._last_fetch["t"] = 0.0
    main = threading.current_thread().name
    try:
        t0 = time.monotonic()
        out = sm.pending(object())          # returns while the fetch is blocked
        assert time.monotonic() - t0 < 5
        assert [b["branch"] for b in out["branches"]] == [
            "selfmod/a", "selfmod/b", "selfmod/c"]
        # Single-flight: a second read while the fetch runs starts no other.
        world.counts.clear()
        out2 = sm.pending(object())
        assert out2 == out
        assert _per_branch_git(world.counts) == {}
        deadline = time.monotonic() + 5
        while not fetches and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(fetches) == 1 and fetches[0] != main
    finally:
        release.set()
        t = getattr(sm, "_fetch_thread", None)
        if t is not None:
            t.join(5)
    # Done -> the next stale read starts the next fetch.
    assert sm._fetch_origin_if_stale() is True
    sm._fetch_thread.join(5)
    assert len(fetches) == 2 and main not in fetches
