"""The ship-queue pages reuse git's answers until a sha moves.

Seen in prod: while batch gates ran, GET
/api/selfmod/branch/<b> took p50 2.7s (max 4.0s), each branch was fetched 3x
in the same two minutes, and /auto_ship/queue took 6.8s — with the event loop
1-4% busy. Every read spawned ~15-20 git processes into a CPU-starved box.

Pinned here:
  * N reads of an unchanged branch run the expensive git ONCE (only the
    one `rev-parse` of both tips runs per read);
  * a moved branch tip or a moved deploy tip is never answered from the old
    entry;
  * concurrent identical reads run git once (single-flight);
  * the auto-ship helpers (catch_up_verdict, moved_only_by_catch_up,
    StatusBatch signals / ancestry) share the same content-addressed memo;
  * an answer git could not give (error, unfetched object) is never pinned.

Paths are relative to this file: the gate runs the suite in a detached
worktree and must measure the candidate, not the deployed tree.
"""
from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT), str(ROOT / "tools")):
    if p not in sys.path:
        sys.path.insert(0, p)

ALEX = "alex@example.com"
BR = "selfmod/shipqueue-cache-test-2026-12-21"
DEPLOY = "unify/identity-vault-p0"
D1, D2 = "d" * 40, "e" * 40
S1, S2 = "a" * 40, "b" * 40
BASE = "c" * 40


class _Req:
    def __init__(self, email):
        self.session = {"user": {"email": email}}


class _World:
    def __init__(self):
        self.deploy = D1
        self.head = S1
        self.calls: list[tuple] = []
        self.log_delay = 0.0
        self.merge_base_ok = True
        self.gh_asks: list[str] = []
        self.signals_calls = 0
        self.ancestor_calls = 0
        self.ancestor_answer = True

    def git(self, *args):
        self.calls.append(args)
        if args[0] == "rev-parse" and len(args) == 3:
            if args[1] == f"origin/{DEPLOY}" and args[2] == f"origin/{BR}":
                return f"{self.deploy}\n{self.head}"
            return ""
        if args[0] == "rev-parse" and args[1] == f"origin/{DEPLOY}":
            return self.deploy
        if args[0] == "log" and "--no-merges" in args:
            if self.log_delay:
                time.sleep(self.log_delay)
            rng = args[-1]
            # The subject names the range, so a stale answer is visible.
            return (f"\x1e{'1' * 40}\x00commit for {rng}\x00body\n\n"
                    f"Authorized-By: {ALEX}\n")
        if args[0] == "merge-base":
            return BASE if self.merge_base_ok else ""
        if args[0] == "diff":
            return "M\tneo/web/routes/selfmod.py"
        if args[0] == "rev-list" and "--count" in args:
            return "0"
        return ""

    def expensive(self):
        """Every git call except the per-read tip lookup."""
        return [c for c in self.calls if c[0] != "rev-parse"]


@pytest.fixture()
def world(monkeypatch, tmp_path):
    from neo.web.routes import selfmod as S
    ep = S._promoter()
    w = _World()

    def _anc(a, b):
        w.ancestor_calls += 1
        return w.ancestor_answer

    def _signals(branch, sha, deploy):
        w.signals_calls += 1
        return {"stale_files": [], "already_landed": False,
                "signals_for": f"{sha[:4]}/{deploy[:4]}"}

    monkeypatch.setattr(ep, "_is_super_admin", lambda e: e == ALEX)
    monkeypatch.setattr(ep, "DEPLOY_BRANCH", DEPLOY)
    monkeypatch.setattr(ep, "AUDIT_LOG", tmp_path / "ledger.jsonl")
    monkeypatch.setattr(ep, "AUDIT_FALLBACK", tmp_path / "ledger-fb.jsonl")
    monkeypatch.setattr(ep, "_is_ancestor", _anc)
    monkeypatch.setattr(ep, "branch_signals", _signals)
    monkeypatch.setattr(ep, "task_for_branch", lambda b: 4262)
    monkeypatch.setattr(ep, "_pending_approval", lambda b, s: None)
    monkeypatch.setattr(ep, "_github_commit_status",
                        lambda sha: w.gh_asks.append(sha) or
                        {"state": "success", "statuses": []})
    monkeypatch.setattr(S, "_git", w.git)
    monkeypatch.setattr(S, "_shipping_now", lambda ep, b: None)
    monkeypatch.setattr(S, "_promoting_branches", lambda: frozenset())
    S._clear_git_memos()
    with S._GH_STATUS_LOCK:
        S._GH_STATUS.clear()
    w.S, w.ep = S, ep
    yield w
    S._clear_git_memos()


def _page(w):
    resp = w.S.branch_detail(BR, _Req(ALEX))
    assert isinstance(resp, dict), getattr(resp, "body", resp)
    return resp


# 1. cache hit -------------------------------------------------------------------

def test_unchanged_shas_run_git_once_for_many_reads(world):
    w = world
    first = _page(w)
    cold = len(w.expensive())
    assert cold >= 3                       # log + merge-base + diff at least
    for _ in range(4):
        again = _page(w)
        assert again["pending"] == first["pending"]
    assert len(w.expensive()) == cold      # no expensive git after the first
    # One rev-parse of BOTH tips per read, nothing else per read.
    tips = [c for c in w.calls if c[0] == "rev-parse"]
    assert len(tips) == 5 and all(len(c) == 3 for c in tips)
    assert w.signals_calls == 1
    # GitHub was asked once inside its short TTL.
    assert w.gh_asks == [S1]


def test_the_payload_is_a_copy_not_the_cached_object(world):
    w = world
    p = _page(w)["pending"]
    p["commits"][0]["subject"] = "scribbled"
    p["files"].append({"status": "D", "path": "x"})
    q = _page(w)["pending"]
    assert q["commits"][0]["subject"] != "scribbled"
    assert len(q["files"]) == 1


# 2. invalidation ------------------------------------------------------------------

def test_a_moved_branch_is_never_served_stale(world):
    w = world
    assert _page(w)["pending"]["commits"][0]["subject"] == f"commit for {D1}..{S1}"
    w.head = S2
    out = _page(w)["pending"]
    assert out["sha"] == S2
    assert out["commits"][0]["subject"] == f"commit for {D1}..{S2}"
    assert out["signals_for"] == f"{S2[:4]}/{D1[:4]}"


def test_a_moved_deploy_tip_is_never_served_stale(world):
    w = world
    _page(w)
    w.deploy = D2
    out = _page(w)["pending"]
    assert out["commits"][0]["subject"] == f"commit for {D2}..{S1}"
    assert out["signals_for"] == f"{S1[:4]}/{D2[:4]}"
    # And moving back is still a correct (cached) answer for that pair.
    w.deploy = D1
    assert _page(w)["pending"]["commits"][0]["subject"] == f"commit for {D1}..{S1}"


def test_a_git_failure_is_not_pinned(world):
    w = world
    w.merge_base_ok = False
    _page(w)
    n = len(w.expensive())
    w.merge_base_ok = True
    _page(w)
    assert len(w.expensive()) > n          # recomputed, not served from memo


# 3. single-flight -------------------------------------------------------------------

def test_concurrent_identical_reads_run_git_once(world):
    w = world
    w.log_delay = 0.3
    outs, errs = [], []
    start = threading.Barrier(3)

    def read():
        try:
            start.wait()
            outs.append(_page(w)["pending"])
        except Exception as e:  # noqa: BLE001
            errs.append(e)

    ts = [threading.Thread(target=read) for _ in range(3)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(10)
    assert not errs and len(outs) == 3
    logs = [c for c in w.calls if c[0] == "log"]
    assert len(logs) == 1, logs
    assert outs[0] == outs[1] == outs[2]


def test_a_raise_reaches_every_waiter_and_is_not_kept(world):
    S = world.S
    memo = S._ShaMemo(maxsize=4)
    gate = threading.Event()
    runs = []

    def boom():
        runs.append(1)
        gate.wait(2)
        raise RuntimeError("git died")

    errs = []

    def call():
        try:
            memo.get("k", boom)
        except RuntimeError as e:
            errs.append(str(e))

    ts = [threading.Thread(target=call) for _ in range(3)]
    for t in ts:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in ts:
        t.join(5)
    assert errs == ["git died"] * 3 and runs == [1]
    assert memo.get("k", lambda: ("ok", True)) == "ok"


def test_memo_is_lru_bounded(world):
    S = world.S
    memo = S._ShaMemo(maxsize=3)
    for i in range(3):
        memo.get(i, lambda i=i: (i, True))
    memo.get(0, lambda: ("recomputed", True))   # touch 0: most recent
    memo.get(3, lambda: (3, True))              # evicts 1, the oldest
    assert list(memo.data) == [2, 0, 3]


# 4. the auto-ship queue's helpers -------------------------------------------------

def test_catch_up_verdict_is_memoised_and_follows_the_deploy_tip(world, monkeypatch):
    w, S = world, world.S
    w.ancestor_answer = False
    runs = []

    def _git_run(args, **kw):
        runs.append(tuple(args))
        return subprocess.CompletedProcess(args, 1, "", "")   # conflict

    monkeypatch.setattr(S, "_git_run", _git_run)
    S._clear_git_memos()
    assert [S.catch_up_verdict(S1) for _ in range(4)] == ["conflict"] * 4
    assert len(runs) == 1
    w.deploy = D2
    assert S.catch_up_verdict(S1) == "conflict"
    assert len(runs) == 2 and runs[-1][-2:] == (D2, S1)


def test_catch_up_unknown_is_not_pinned(world, monkeypatch):
    w, S = world, world.S
    w.ancestor_answer = False
    rc = {"v": 128}
    monkeypatch.setattr(S, "_git_run", lambda args, **kw:
                        subprocess.CompletedProcess(args, rc["v"], "", ""))
    S._clear_git_memos()
    assert S.catch_up_verdict(S1) == "unknown"
    rc["v"] = 0
    assert S.catch_up_verdict(S1) == "clean"


def test_is_ancestor_keeps_only_a_yes(world):
    w, S = world, world.S
    w.ancestor_answer = False
    assert S._ancestor_memo(w.ep, S1, S2) is False
    assert S._ancestor_memo(w.ep, S1, S2) is False
    assert w.ancestor_calls == 2            # a "no" may be an unfetched object
    w.ancestor_answer = True
    assert S._ancestor_memo(w.ep, S1, S2) is True
    assert S._ancestor_memo(w.ep, S1, S2) is True
    assert w.ancestor_calls == 3


def test_status_batch_signals_survive_across_batches(world):
    w, S = world, world.S
    for _ in range(3):
        b = S.StatusBatch(w.ep)
        try:
            assert b.signals(BR, S1, D1)["signals_for"] == f"{S1[:4]}/{D1[:4]}"
        finally:
            b.close()
    assert w.signals_calls == 1
    b = S.StatusBatch(w.ep)
    try:
        assert b.signals(BR, S2, D1)["signals_for"] == f"{S2[:4]}/{D1[:4]}"
    finally:
        b.close()
    assert w.signals_calls == 2


def test_moved_only_by_catch_up_is_memoised_per_sha_triple(world, monkeypatch):
    w, S = world, world.S
    runs = []
    p1, p2, m = "3" * 40, "4" * 40, "5" * 40
    tree = "6" * 40

    def _git_run(args, **kw):
        runs.append(tuple(args))
        if "--no-merges" in args:
            return subprocess.CompletedProcess(args, 0, "", "")
        if "--merges" in args:
            return subprocess.CompletedProcess(args, 0, f"{m} {p1} {p2}\n", "")
        return subprocess.CompletedProcess(args, 0, f"{tree}\n", "")   # merge-tree

    base_git = w.git

    def _git(*args):
        if args[:1] == ("rev-parse",) and args[1] == f"{m}^{{tree}}":
            return tree
        return base_git(*args)

    monkeypatch.setattr(S, "_git_run", _git_run)
    monkeypatch.setattr(S, "_git", _git)
    S._clear_git_memos()
    assert all(S.moved_only_by_catch_up(S1, S2) for _ in range(3))
    n = len(runs)
    assert n == 3
    w.deploy = D2                                    # deploy moved: ask again
    assert S.moved_only_by_catch_up(S1, S2) is True
    assert len(runs) == 2 * n
