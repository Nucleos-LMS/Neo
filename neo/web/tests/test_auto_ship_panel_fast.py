"""GET /api/selfmod/auto_ship is a cheap read.

On prod it took 27-41 s and held a threadpool worker that long. The queue asks
card_status_payload about every selfmod card of the last week (153 of them),
and every call rebuilt the same facts from nothing: a whole Store for the
viewer's super-admin check, the 5 MB audit log, `git rev-parse` of the deploy
tip twice and of the branch once, and a fresh engine connection for the
ledger row and another for task_for_branch. Measured read-only against the
live database: 28.9 s, 1157 sqlite connects, 346 subprocesses. With one
StatusBatch per scan: 1.7 s, 12 connects, 39 subprocesses, the same queue.

What must hold:
 1. One scan reads each shared fact ONCE, however many cards it looks at.
 2. Batched answers are exactly the unbatched answers (no payload change).
 3. The panel's read is single-flight and briefly cached per requester;
    a scan that raised is never cached; the poller always scans live.
 4. The audit tail is the same lines a full read would give.
 5. The pending list reads names+shas and commits without per-commit git.
"""
from __future__ import annotations

import json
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
from neo.web.routes import tasks as tasks_mod  # noqa: E402

ME = "alex@example.org"
DEPLOY = "deploy-main"
DEPLOY_SHA = "d" * 40


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


def _task(store, owner=ME) -> int:
    n, _ = store.get_or_create_task(
        thread_ts=f"t-{time.time_ns()}", session_uuid="s", conversation_id=None,
        local_task_id=None, user_message="x", now=int(time.time()),
        task_kind="dm_claude", owner_email=owner)
    return n


def _card(store, n, branch, sha, **extra):
    did = f"selfmod--{branch}"
    meta = {"type": "selfmod", "branch": branch, "sha": sha, "draft_id": did, **extra}
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft", body="",
        draft_id=did, draft_meta_json=json.dumps(meta), now=int(time.time()))
    return meta


class _Counts(dict):
    def bump(self, k):
        self[k] = self.get(k, 0) + 1


@pytest.fixture
def engine(tmp_path, monkeypatch):
    """A fake promotion engine, git and staging engine that COUNT every
    expensive read. Origin has selfmod/a, selfmod/b, selfmod/c (not gone)."""
    counts = _Counts()
    db = tmp_path / "engine.db"
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE selfmod_promotions (id INTEGER PRIMARY KEY, branch TEXT,"
              " sha TEXT, approver TEXT, status TEXT, detail TEXT, created_at INT,"
              " decided_at INT)")
    c.execute("CREATE TABLE selfmod_branch_tasks (branch TEXT, task_number INT)")
    now = int(time.time())
    c.execute("INSERT INTO selfmod_promotions (branch, sha, approver, status, detail,"
              " created_at, decided_at) VALUES ('selfmod/b', ?, ?, 'refused',"
              " 'tests failed', ?, ?)", ("b" * 40, ME, now - 50, now - 40))
    c.execute("INSERT INTO selfmod_branch_tasks VALUES ('selfmod/a', 11)")
    c.commit()
    c.close()
    audit = tmp_path / "promotions.jsonl"
    audit.write_text("".join(json.dumps(r) + "\n" for r in [
        {"event": "checks_passed", "branch": "selfmod/a", "ts": now - 100},
        {"event": "noise", "branch": "selfmod/a", "ts": now - 90},
        {"event": "refused", "branch": "selfmod/c", "ts": now - 30,
         "reason": "catch-up conflict"},
    ]))
    heads = {"selfmod/a": "a" * 40, "selfmod/b": "b" * 40, "selfmod/c": "c" * 40,
             DEPLOY: DEPLOY_SHA}

    eng = types.SimpleNamespace(DEPLOY_BRANCH=DEPLOY, BRANCH_PREFIX="selfmod/",
                                AUDIT_LOG=str(audit),
                                AUDIT_FALLBACK=str(tmp_path / "none.jsonl"))

    def _conn():
        counts.bump("engine_conn")
        return sqlite3.connect(db)

    def _is_super_admin(email):
        counts.bump("is_super_admin")
        return email == ME

    def _is_ancestor(a, b):
        counts.bump("is_ancestor")
        return a == "0" * 40          # the "already landed" card sha

    def branch_signals(branch, head, deploy):
        counts.bump("branch_signals")
        return {"stale_files": [], "already_landed": False}

    def task_for_branch(branch):
        counts.bump("task_for_branch")
        return 11 if branch == "selfmod/a" else None

    eng._conn = _conn
    eng._is_super_admin = _is_super_admin
    eng._is_ancestor = _is_ancestor
    eng.branch_signals = branch_signals
    eng.task_for_branch = task_for_branch
    eng.live_resolve_ask = lambda branch: None

    def _git(*args):
        counts.bump("git " + args[0])
        if args[0] == "rev-parse":
            return heads.get(args[1].removeprefix("origin/"), "")
        if args[0] == "for-each-ref":
            return "\n".join(f"{s} refs/remotes/origin/{b}" for b, s in heads.items())
        return ""

    stage_db = tmp_path / "stage.db"
    s = sqlite3.connect(stage_db)
    s.execute("CREATE TABLE selfmod_staging (branch TEXT, status TEXT)")
    s.execute("INSERT INTO selfmod_staging VALUES ('selfmod/a', 'staged')")
    s.commit()
    s.close()

    def staging_config():
        counts.bump("staging_config")
        return types.SimpleNamespace(url="https://staging.example.org")

    def stage_conn():
        counts.bump("staging_conn")
        return sqlite3.connect(stage_db)

    def last_for_branch(branch, *, conn=None):
        own = conn is None
        conn = conn or stage_conn()
        try:
            row = conn.execute("SELECT status FROM selfmod_staging WHERE branch = ?",
                               (branch,)).fetchone()
        finally:
            if own:
                conn.close()
        return {"status": row[0]} if row else None

    stager = types.SimpleNamespace(staging_config=staging_config, _conn=stage_conn,
                                   last_for_branch=last_for_branch)
    real_tail = sm._audit_tail

    def counted_tail(*a, **kw):
        counts.bump("audit_read")
        return real_tail(*a, **kw)

    monkeypatch.setattr(sm, "_promoter", lambda: eng)
    monkeypatch.setattr(sm, "_stager", lambda: stager)
    monkeypatch.setattr(sm, "_git", _git)
    monkeypatch.setattr(sm, "_audit_tail", counted_tail)
    monkeypatch.setattr(sm, "catch_up_verdict", lambda head: "clean")
    return counts


METAS = [
    {"type": "selfmod", "branch": "selfmod/a", "sha": "a" * 40},       # waiting
    {"type": "selfmod", "branch": "selfmod/b", "sha": "b" * 40},       # refused (ledger)
    {"type": "selfmod", "branch": "selfmod/c", "sha": "c" * 40},       # refused (audit)
    {"type": "selfmod", "branch": "selfmod/gone", "sha": "e" * 40},    # deleted on origin
    {"type": "selfmod", "branch": "selfmod/landed", "sha": "0" * 40},  # already on deploy
]


# 1. one read of each shared fact per scan ------------------------------------

def test_a_scan_reads_each_shared_fact_once(store, engine):
    for _ in range(6):                       # 30 cards over 5 branches, 6 threads
        n = _task(store)
        for m in METAS:
            _card(store, n, m["branch"], m["sha"])
    held, refused, stuck = [], [], []
    cards = tasks_mod._waiting_cards_for(store, ME, since=0, limit=40, held=held,
                                         refused=refused, stuck=stuck)
    assert "selfmod/a" in {c["branch"] for c in cards}
    assert {c["branch"] for c in refused} == {"selfmod/b", "selfmod/c"}
    # The old code paid each of these once PER CARD (30 here, 153 on prod).
    assert engine.get("is_super_admin") == 1
    assert engine.get("engine_conn") == 1
    assert engine.get("audit_read") == 1
    assert engine.get("git rev-parse", 0) == 0
    assert engine.get("git for-each-ref") == 1
    assert engine.get("staging_config") == 1
    assert engine.get("staging_conn") == 1
    assert engine.get("task_for_branch", 0) == 0     # read from the batch's conn


# 2. same answers as the per-card path ----------------------------------------

def test_batched_status_is_exactly_the_unbatched_status(engine):
    bare = [sm.card_status_payload(m, ME) for m in METAS]
    bare_other = [sm.card_status_payload(m, "else@example.org") for m in METAS]
    with sm.status_batch():
        batched = [sm.card_status_payload(m, ME) for m in METAS]
        batched_other = [sm.card_status_payload(m, "else@example.org") for m in METAS]
    assert batched == bare and batched_other == bare_other
    got = {m["branch"]: b["selfmod"] for m, b in zip(METAS, batched)}
    assert got["selfmod/a"]["status"] == "waiting" and got["selfmod/a"]["can_approve"]
    assert got["selfmod/a"]["task_number"] == 11
    assert got["selfmod/a"]["staging"] == {"status": "staged",
                                           "url": "https://staging.example.org"}
    assert got["selfmod/b"]["status"] == "refused"
    assert got["selfmod/c"]["status"] == "refused"
    assert got["selfmod/gone"]["head_sha"] == ""
    assert got["selfmod/landed"]["status"] == "promoted"
    assert not batched_other[0]["selfmod"]["can_approve"]
    # The batch is gone after the block: the per-card poll reads live again.
    assert sm._STATUS_BATCH.get() is None


# 3. the panel read: single-flight, per requester, never caches a failure -----

def test_panel_read_is_single_flight_cached_and_never_caches_errors(store, monkeypatch):
    calls = []
    gate = threading.Event()

    def scan(base, owner, *, since, limit, held, refused, stuck, conn=None):
        calls.append(owner)
        gate.wait(2)
        if owner == "boom@example.org":
            raise RuntimeError("git wedged")
        held.append({"branch": "h"})
        refused.append({"branch": "r"})
        stuck.append({"branch": "s"})
        return [{"branch": "w", "since": 1}]

    monkeypatch.setattr(tasks_mod, "_waiting_cards_scan", scan)
    tasks_mod._WAITING_CACHE.clear()
    out: list = []

    def panel(owner=ME):
        h, r, k = [], [], []
        cards = tasks_mod._waiting_cards_for(store, owner, since=int(time.time()),
                                             limit=40, held=h, refused=r, stuck=k,
                                             fresh_secs=15)
        out.append((cards, h, r, k))

    threads = [threading.Thread(target=panel) for _ in range(4)]
    for t in threads:
        t.start()
    time.sleep(0.2)
    gate.set()
    for t in threads:
        t.join(5)
    assert calls == [ME]                     # four concurrent panels, ONE scan
    assert all(o == ([{"branch": "w", "since": 1}], [{"branch": "h"}],
                     [{"branch": "r"}], [{"branch": "s"}]) for o in out)
    out[0][0][0]["branch"] = "edited"        # callers get copies
    panel()
    assert calls == [ME] and out[-1][0][0]["branch"] == "w"

    panel("other@example.org")               # keyed by requester
    assert calls == [ME, "other@example.org"]

    for _ in range(2):                       # a failure is not cached
        with pytest.raises(RuntimeError):
            panel("boom@example.org")
    assert calls.count("boom@example.org") == 2

    # The poller (no fresh_secs) always scans live.
    tasks_mod._waiting_cards_for(store, ME, since=0, limit=40, held=[],
                                 refused=[], stuck=[])
    tasks_mod._waiting_cards_for(store, ME, since=0, limit=40, held=[],
                                 refused=[], stuck=[])
    assert calls.count(ME) == 3
    tasks_mod._WAITING_CACHE.clear()


def test_the_panel_payload_asks_for_the_cached_read(store, monkeypatch):
    seen = {}

    def fake(base, owner, **kw):
        seen.update(kw)
        return []

    monkeypatch.setattr(tasks_mod, "_waiting_cards_for", fake)
    # The queue is its own read since the deploy branch split the panel
    # (settings first, GET /auto_ship/queue after).
    q = sm._auto_ship_queue(store, ME)
    assert q == {"waiting": 0, "oldest_since": None, "cards": []}
    assert seen.get("fresh_secs") == sm.AUTO_SHIP_PANEL_FRESH_SECS > 0


# 4. the audit tail -------------------------------------------------------------

def test_tail_lines_is_the_tail_of_a_full_read(tmp_path):
    p = tmp_path / "audit.jsonl"
    rows = [json.dumps({"i": i, "note": "é—✓" * (i % 7)}, ensure_ascii=False)
            for i in range(6000)]
    p.write_text("\n".join(rows) + "\n", encoding="utf-8")
    assert p.stat().st_size > 3 * 65536                  # crosses blocks
    for n in (1, 2, 599, 600, 601, 2999, 5999, 6000, 9000):
        assert sm._tail_lines(p, n) == p.read_text().splitlines()[-n:], n
    p.write_text("a\nb\nc", encoding="utf-8")            # no trailing newline
    assert sm._tail_lines(p, 2) == ["b", "c"]
    assert sm._tail_lines(p, 9) == ["a", "b", "c"]


# 5. the pending list -------------------------------------------------------------

def test_pending_list_reads_commits_without_per_commit_git(monkeypatch):
    calls = []
    a1, a2 = "1" * 40, "2" * 40

    def _git(*args):
        calls.append(args)
        if args[0] == "rev-parse" and args[1] == f"origin/{DEPLOY}":
            return DEPLOY_SHA
        if args[0] == "for-each-ref":
            return f"origin/selfmod/a {'a' * 40}\norigin/selfmod/batch-7-1 {'f' * 40}"
        if args[0] == "log" and "--no-merges" in args:
            return (f"\x1e{a2}\x00Second thing\x00Second thing\n\nAuthorized-By: {ME}\n"
                    f"\x1e{a1}\x00First thing\x00First thing\n")
        return ""

    eng = types.SimpleNamespace(
        DEPLOY_BRANCH=DEPLOY, BRANCH_PREFIX="selfmod/",
        _is_ancestor=lambda a, b: True,
        branch_signals=lambda b, s, d: {"stale_files": []},
        _pending_approval=lambda b, s: None, task_for_branch=lambda b: 11)
    monkeypatch.setattr(sm, "_git", _git)
    monkeypatch.setattr(sm, "_shipping_now", lambda ep, b, conn=None: None)
    sm._git_facts.clear()
    out = sm._pending_branches(eng)
    assert [b["branch"] for b in out] == ["selfmod/a"]
    assert out[0]["sha"] == "a" * 40
    assert out[0]["commits"] == [
        {"sha": a2[:12], "subject": "Second thing", "authorized_by": True},
        {"sha": a1[:12], "subject": "First thing", "authorized_by": False}]
    # No `git log -1` per commit, no rev-parse per branch, no rev-list.
    assert not [c for c in calls if c[0] == "log" and "-1" in c]
    assert not [c for c in calls if c[0] == "rev-parse" and c[1] != f"origin/{DEPLOY}"]
    assert not [c for c in calls if c[0] == "rev-list"]
