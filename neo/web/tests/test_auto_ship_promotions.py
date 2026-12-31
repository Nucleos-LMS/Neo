"""Auto-ship my promotions: approvals batch instead of one click per card.

A super admin can have Neo approve the waiting selfmod cards in threads THEY
OWN, in one batch, once N are waiting or the oldest has waited M minutes.

What must hold, in the order getting it wrong would hurt:
 1. Nothing ships unless the INSTANCE switch is on, allow_neo_mods is on,
    the person turned their own toggle on, and they still hold super admin.
 2. Only threads they OWN. A card in someone else's thread is never touched.
 3. Debounce: below the batch size and before the wait, nothing ships; at
    either threshold the whole queue ships as ONE batch.
 4. A running promotion holds; a loaded box holds until the queue backs up.
 5. The thread says it was auto-shipped, and a second tick ships nothing.
"""
from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from neo.web.routes import tasks as tasks_mod  # noqa: E402


@pytest.fixture
def store(tmp_path):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


class _App:
    def __init__(self, store):
        self.state = types.SimpleNamespace(store=store)


ME = "alex@example.com"


def _task(store, owner=ME) -> int:
    n, _ = store.get_or_create_task(
        thread_ts=f"t-{time.time_ns()}", session_uuid="s", conversation_id=None,
        local_task_id=None, user_message="x", now=int(time.time()),
        task_kind="dm_claude", owner_email=owner)
    return n


def _card(store, n, branch, *, age_secs=0):
    did = f"selfmod--{branch}"
    meta = {"type": "selfmod", "branch": branch, "sha": "deadbeef", "draft_id": did}
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft", body="",
        draft_id=did, draft_meta_json=json.dumps(meta),
        now=int(time.time()) - age_secs)
    return did


def _org(store, **kv):
    from neo.core import org_config as _oc
    _oc.set_many(kv, db=getattr(store, "_base", store))


@pytest.fixture
def armed(store, monkeypatch):
    """A super admin with the instance switch, allow_neo_mods and their own
    toggle on; the engine stubbed (no git, no real approval)."""
    from neo.web.routes import selfmod as sm
    store.seed_primary_user(ME)
    store.set_user_role(ME, "super_admin")
    _org(store, allow_neo_mods=True, selfmod_auto_ship_enabled=True,
         selfmod_auto_ship_batch="3", selfmod_auto_ship_wait_mins="60",
         selfmod_auto_ship_max_load="0.85")
    store.set_user_settings(ME, {"auto_ship_own_promotions": True}, now=1)
    box = {"batches": [], "running": frozenset(), "composer": []}
    monkeypatch.setattr(sm, "card_status_payload",
                        lambda meta, viewer: {"selfmod": {
                            "status": ("approved" if meta.get("approved_by")
                                       else "waiting"),
                            "can_approve": True}})
    # No test may post a real turn or touch the real ledger: the resolve
    # hand-off's composer and engine are stubbed for EVERY test here.
    monkeypatch.setattr(tasks_mod, "_run_composer_message",
                        lambda **kw: box["composer"].append(kw) or {})
    monkeypatch.setattr(sm, "_promoter", lambda: _FakeEngine())

    def _batch(items, email):
        box["batches"].append(([i["branch"] for i in items], email))
        return 200, {"ok": True, "accepted": [
            {"branch": i["branch"], "sha": i["sha"], "approval_id": k}
            for k, i in enumerate(items)], "already_shipped": [], "skipped": []}

    monkeypatch.setattr(sm, "_approve_batch", _batch)
    monkeypatch.setattr(sm, "_promoting_branches", lambda: box["running"])
    monkeypatch.setattr(tasks_mod, "_load_per_cpu", lambda: 0.1)
    return box


def _ship(store):
    return tasks_mod.poll_auto_ship_promotions(_App(store))


# 3. debounce ----------------------------------------------------------------

def test_below_batch_and_before_wait_nothing_ships(store, armed):
    _card(store, _task(store), "selfmod/a")
    _card(store, _task(store), "selfmod/b")
    assert _ship(store) == 0
    assert armed["batches"] == []


def test_batch_size_ships_the_whole_queue_as_one_batch(store, armed):
    tasks = [_task(store) for _ in range(3)]
    for i, n in enumerate(tasks):
        _card(store, n, f"selfmod/c{i}")
    assert _ship(store) == 3
    assert len(armed["batches"]) == 1
    assert sorted(armed["batches"][0][0]) == ["selfmod/c0", "selfmod/c1", "selfmod/c2"]
    assert armed["batches"][0][1] == ME
    # 5. labelled honestly, and idempotent.
    for n in tasks:
        bodies = [m["body"] for m in store.list_vulcan_messages(n, since_id=0)]
        assert any("Auto-shipped" in (b or "") and "not a tap" in (b or "") for b in bodies)
        drafts = [json.loads(m["draft_meta_json"]) for m in
                  store.list_vulcan_messages(n, since_id=0) if m["kind"] == "draft"]
        assert drafts[0]["auto_approved"] is True
        assert drafts[0]["approved_by"] == ME
    assert _ship(store) == 0
    assert len(armed["batches"]) == 1
    assert armed["composer"] == [], "a shipped card is not handed to resolve"


def test_wait_time_ships_a_single_old_card(store, armed):
    _card(store, _task(store), "selfmod/old", age_secs=61 * 60)
    assert _ship(store) == 1


# 1. gates ------------------------------------------------------------------

@pytest.mark.parametrize("breaker", ["instance_off", "mods_off", "toggle_off",
                                     "not_super_admin"])
def test_every_gate_fails_closed(store, armed, breaker):
    if breaker == "instance_off":
        _org(store, selfmod_auto_ship_enabled=False)
    elif breaker == "mods_off":
        _org(store, allow_neo_mods=False)
    elif breaker == "toggle_off":
        store.set_user_settings(ME, {"auto_ship_own_promotions": False}, now=2)
    else:
        store.set_user_role(ME, "member")
    _card(store, _task(store), "selfmod/old", age_secs=99 * 60)
    assert _ship(store) == 0
    assert armed["batches"] == []


# 2. ownership --------------------------------------------------------------

def test_never_touches_a_thread_someone_else_owns(store, armed):
    _card(store, _task(store, owner="pat@example.com"), "selfmod/theirs",
          age_secs=99 * 60)
    assert _ship(store) == 0
    assert armed["batches"] == []


# 4. holds ------------------------------------------------------------------

def test_a_running_promotion_holds_the_batch(store, armed):
    armed["running"] = frozenset({"selfmod/other"})
    _card(store, _task(store), "selfmod/old", age_secs=99 * 60)
    assert _ship(store) == 0


def test_unreadable_procfs_counts_as_running(store, armed):
    armed["running"] = None
    _card(store, _task(store), "selfmod/old", age_secs=99 * 60)
    assert _ship(store) == 0


def test_decision_load_holds_until_the_queue_backs_up():
    cfg = {"batch": 5, "wait_mins": 60, "max_load": 0.85}
    d = tasks_mod.auto_ship_decision
    assert d(0, 0, cfg, load=0.1, promoting=False) == "idle"
    assert d(4, 59 * 60, cfg, load=0.1, promoting=False) == "debounce"
    assert d(5, 0, cfg, load=0.1, promoting=False) == "ship"
    assert d(1, 60 * 60, cfg, load=0.1, promoting=False) == "ship"
    assert d(5, 0, cfg, load=2.0, promoting=False) == "busy"
    assert d(10, 0, cfg, load=2.0, promoting=False) == "ship"        # 2x batch
    assert d(1, 180 * 60, cfg, load=2.0, promoting=False) == "ship"  # 3x wait
    assert d(10, 999 * 60, cfg, load=0.1, promoting=True) == "busy"
    assert d(5, 0, {**cfg, "max_load": None}, load=9.0, promoting=False) == "ship"


# the settings route --------------------------------------------------------

def test_settings_key_is_accepted_and_defaults_off(store):
    assert store.get_user_settings(ME)["auto_ship_own_promotions"] is False
    assert store.set_user_settings(ME, {"auto_ship_own_promotions": True},
                                   now=1)["auto_ship_own_promotions"] is True


# auto-resolve: with auto-ship on, Neo fixes these itself --------------------

class _FakeEngine:
    """The bits of tools/neo_promote.py the resolve hand-off touches, with
    the real dedupe contract: an ask stays live until cleared."""
    DEPLOY_BRANCH = "deploy"

    def __init__(self):
        self.asks: dict = {}
        self.branch_tasks: dict = {}

    def live_resolve_ask(self, branch):
        return self.asks.get(branch)

    def record_resolve_ask(self, branch, *, asked_by, task_number, sha=None):
        self.asks[branch] = {"branch": branch, "asked_by": asked_by,
                             "task_number": task_number, "sha": sha,
                             "asked_at": int(time.time())}
        return self.asks[branch]

    def clear_resolve_ask(self, branch):
        self.asks.pop(branch, None)

    def task_for_branch(self, branch):
        return self.branch_tasks.get(branch)

    def remember_branch_task(self, branch, tn):
        self.branch_tasks[branch] = tn


@pytest.fixture
def resolver(store, armed, monkeypatch):
    """``armed`` plus a stub engine, a captured composer post and a
    controllable live status per branch."""
    from neo.web.routes import selfmod as sm
    eng = _FakeEngine()
    box = {"posts": [], "live": {}, "retired": [], "verdict": {},
           "retire_rc": 0, "engine": eng}
    monkeypatch.setattr(sm, "_promoter", lambda: eng)

    def _live(meta, viewer):
        b = meta.get("branch")
        return {"selfmod": {"status": "waiting", "can_approve": True,
                            "head_sha": meta.get("sha"),
                            **box["live"].get(b, {})}}

    monkeypatch.setattr(sm, "card_status_payload", _live)
    monkeypatch.setattr(sm, "catch_up_verdict",
                        lambda head: box["verdict"].get(head, "ff"))

    def _post(*, app, store, task, body, author=None, **kw):
        box["posts"].append({"task": task["task_number"], "body": body,
                             "author": author})
        return {}

    monkeypatch.setattr(tasks_mod, "_run_composer_message", _post)

    def _engine(*args, timeout=120):
        box["retired"].append(args)
        return types.SimpleNamespace(returncode=box["retire_rc"],
                                     stdout="{}", stderr="")

    monkeypatch.setattr(sm, "_run_engine", _engine)
    return box


def _refuse(box, branch, detail="catch-up merge CONFLICTS with deploy", at=100):
    box["live"][branch] = {"status": "refused", "detail": detail, "at": at}


def test_refused_card_is_handed_to_resolve_once(store, resolver):
    n = _task(store)
    _card(store, n, "selfmod/r")
    _refuse(resolver, "selfmod/r")
    _ship(store)
    assert len(resolver["posts"]) == 1
    post = resolver["posts"][0]
    assert post["author"] == ME
    assert "auto-ship resolve" in post["body"]
    assert "selfmod/r" in post["body"] and "CONFLICTS" in post["body"]
    # The resolve prompt names the judgment-call stop.
    assert "JUDGMENT CALL" in post["body"]
    # second tick: the ask is live -> no duplicate turn
    _ship(store)
    _ship(store)
    assert len(resolver["posts"]) == 1
    # ...and an in-flight turn is not an attempt: the count stays at one, so
    # a slow resolve can never burn the cap and ring the bell on its own.
    drafts = [json.loads(m["draft_meta_json"]) for m in
              store.list_vulcan_messages(n, since_id=0) if m["kind"] == "draft"]
    assert drafts[-1]["auto_resolve"]["attempts"] == 1
    assert drafts[-1]["auto_ship_hold"]["reason"] == "resolving"


def test_auto_resolve_is_capped_at_two_per_commit_then_rings(store, resolver):
    from neo.core import notify_user as _nu
    rang = []
    orig = _nu.persist_inapp
    n = _task(store)
    _card(store, n, "selfmod/r")
    _refuse(resolver, "selfmod/r")
    _ship(store)
    resolver["engine"].asks.clear()      # the resolve turn ended, no new commit
    _ship(store)
    assert len(resolver["posts"]) == 2
    resolver["engine"].asks.clear()
    import pytest as _pt
    with _pt.MonkeyPatch.context() as mp:
        mp.setattr(_nu, "persist_inapp",
                   lambda *a, **k: rang.append(k) or orig(*a, **k))
        _ship(store)
        _ship(store)
    assert len(resolver["posts"]) == 2           # no third hand-off
    assert len(rang) == 1                        # the bell, once
    assert "needs you" in rang[0]["body"]
    # A NEW commit on the branch is a fresh pair of attempts.
    resolver["live"]["selfmod/r"]["head_sha"] = "cafef00d"
    _ship(store)
    assert len(resolver["posts"]) == 3


def test_missing_remote_ref_retires_instead_of_resolving(store, resolver):
    _card(store, _task(store), "selfmod/gone")
    _refuse(resolver, "selfmod/gone",
            detail="git fetch --quiet origin selfmod/gone deploy failed:\n"
                   "fatal: couldn't find remote ref selfmod/gone")
    _ship(store)
    assert resolver["posts"] == []
    assert len(resolver["retired"]) == 1
    assert "--retire" in resolver["retired"][0] and ME in resolver["retired"][0]


def test_missing_DEPLOY_ref_is_not_a_retire(store, resolver):
    _card(store, _task(store), "selfmod/x")
    _refuse(resolver, "selfmod/x",
            detail="fatal: couldn't find remote ref deploy")
    _ship(store)
    assert resolver["retired"] == []


def test_toggle_off_hands_off_nothing(store, resolver):
    store.set_user_settings(ME, {"auto_ship_own_promotions": False}, now=2)
    _card(store, _task(store), "selfmod/r")
    _refuse(resolver, "selfmod/r")
    _ship(store)
    assert resolver["posts"] == [] and resolver["retired"] == []


def test_someone_elses_refused_thread_is_never_resolved(store, resolver):
    _card(store, _task(store, owner="pat@example.com"), "selfmod/theirs")
    _refuse(resolver, "selfmod/theirs")
    _ship(store)
    assert resolver["posts"] == []


def test_per_tick_cap_stops_a_storm(store, resolver):
    for i in range(5):
        _card(store, _task(store), f"selfmod/r{i}")
        _refuse(resolver, f"selfmod/r{i}")
    _ship(store)
    assert len(resolver["posts"]) == tasks_mod.AUTO_RESOLVE_PER_TICK
    _ship(store)
    assert len(resolver["posts"]) == 5


def test_conflicting_open_card_is_resolved_not_shipped(store, resolver):
    """Stale + non-fast-forwardable + the catch-up merge conflicts: hand it
    over BEFORE the gate refuses it, and do not put it in the batch."""
    _card(store, _task(store), "selfmod/stale", age_secs=99 * 60)
    resolver["verdict"]["deadbeef"] = "conflict"
    resolver["live"]["selfmod/stale"] = {"stale_files": ["neo/x.py"]}
    assert _ship(store) == 0
    assert resolver["posts"] and "CONFLICTS" in resolver["posts"][0]["body"]
    assert "neo/x.py" in resolver["posts"][0]["body"]


def test_behind_but_clean_card_still_ships(store, resolver):
    _card(store, _task(store), "selfmod/behind", age_secs=99 * 60)
    resolver["verdict"]["deadbeef"] = "clean"
    assert _ship(store) == 1
    assert resolver["posts"] == []


def test_closed_card_still_waiting_is_counted_and_resolved(store, resolver):
    """The "Nothing of yours is waiting" root cause: an approved card whose
    branch moved on (or whose approval never landed) is closed, so it was
    invisible to auto-ship forever."""
    n = _task(store)
    did = _card(store, n, "selfmod/moved")
    meta = {"type": "selfmod", "branch": "selfmod/moved", "sha": "deadbeef",
            "draft_id": did, "approved_by": ME, "approved_at": 1}
    store.update_vulcan_draft(n, did, draft_meta_json=json.dumps(meta))
    resolver["live"]["selfmod/moved"] = {"head_sha": "0ddba11"}
    stuck: list = []
    tasks_mod._waiting_cards_for(store, ME, since=0, limit=40, stuck=stuck)
    assert [c["branch"] for c in stuck] == ["selfmod/moved"]
    assert _ship(store) == 0
    assert len(resolver["posts"]) == 1
    assert "fresh card" in resolver["posts"][0]["body"]


def test_hand_off_failure_fails_closed_and_rings(store, resolver, monkeypatch):
    def _boom(**kw):
        raise RuntimeError("composer down")
    monkeypatch.setattr(tasks_mod, "_run_composer_message", _boom)
    n = _task(store)
    _card(store, n, "selfmod/r")
    _refuse(resolver, "selfmod/r")
    _ship(store)
    assert resolver["engine"].asks == {}       # the ask was taken back
    drafts = [json.loads(m["draft_meta_json"]) for m in
              store.list_vulcan_messages(n, since_id=0) if m["kind"] == "draft"]
    assert drafts[-1].get("refusal_notified_at") == 100


# branch_moved limbo ----------------------------------
# Two cards for selfmod/detach-start-proof sat "held" with
# {"reason": "skipped", "error": "branch_moved"} at their sha: out of the
# queue, never handed to resolve, no bell. A skip at this commit must either
# re-queue against a head that moved only by a clean catch-up merge, or go to
# _auto_resolve inside its caps — never sit silently.

def _skip_batch(resolver, armed, monkeypatch, err="branch_moved"):
    """_approve_batch that skips any branch whose requested sha is not its
    live head (what approve_and_launch's _head_matches does)."""
    from neo.web.routes import selfmod as sm

    def _batch(items, email):
        armed["batches"].append([(i["branch"], i["sha"]) for i in items])
        acc, skp = [], []
        for k, i in enumerate(items):
            head = resolver["live"].get(i["branch"], {}).get("head_sha") or "deadbeef"
            if i["sha"] == head:
                acc.append({"branch": i["branch"], "sha": i["sha"], "approval_id": k})
            else:
                skp.append({"branch": i["branch"], "error": err,
                            "detail": "The branch moved since you looked."})
        if not acc:
            return 409, {"error": "nothing_to_ship", "accepted": [], "skipped": skp}
        return 200, {"ok": True, "accepted": acc, "already_shipped": [],
                     "skipped": skp}

    monkeypatch.setattr(sm, "_approve_batch", _batch)


def _drafts(store, n):
    return [json.loads(m["draft_meta_json"]) for m in
            store.list_vulcan_messages(n, since_id=0) if m["kind"] == "draft"]


def test_branch_moved_by_clean_catch_up_is_requeued_at_the_head(
        store, resolver, armed, monkeypatch):
    from neo.web.routes import selfmod as sm
    _skip_batch(resolver, armed, monkeypatch)
    moved = []
    monkeypatch.setattr(sm, "moved_only_by_catch_up",
                        lambda a, b: moved.append((a, b)) or True)
    n = _task(store)
    _card(store, n, "selfmod/m", age_secs=99 * 60)
    resolver["live"]["selfmod/m"] = {"head_sha": "c0ffee11"}
    assert _ship(store) == 0                         # tick 1: skipped at deadbeef
    assert _drafts(store, n)[-1]["auto_ship_hold"]["error"] == "branch_moved"
    assert _ship(store) == 1                         # tick 2: re-queued at head
    assert armed["batches"][-1] == [("selfmod/m", "c0ffee11")]
    assert ("deadbeef", "c0ffee11") in moved
    assert _drafts(store, n)[-1]["sha"] == "c0ffee11"
    assert resolver["posts"] == []


def test_requeue_survives_a_waiting_hold(store, resolver, armed, monkeypatch):
    """A "waiting" hold replacing the skip label must not send the card back
    to the queue at its stale sha (one wasted engine run per tick)."""
    from neo.web.routes import selfmod as sm
    _skip_batch(resolver, armed, monkeypatch)
    monkeypatch.setattr(sm, "moved_only_by_catch_up", lambda a, b: True)
    n = _task(store)
    _card(store, n, "selfmod/m", age_secs=99 * 60)
    resolver["live"]["selfmod/m"] = {"head_sha": "c0ffee11"}
    _ship(store)
    armed["running"] = frozenset({"selfmod/other"})   # busy -> hold replaces label
    _ship(store)
    assert _drafts(store, n)[-1]["auto_ship_hold"]["reason"] != "skipped"
    armed["running"] = frozenset()
    assert _ship(store) == 1
    assert armed["batches"][-1] == [("selfmod/m", "c0ffee11")]
    assert [b for b in armed["batches"] if b == [("selfmod/m", "deadbeef")]] \
        == [[("selfmod/m", "deadbeef")]]             # the stale sha tried ONCE


def test_branch_moved_not_by_catch_up_is_handed_to_resolve(
        store, resolver, armed, monkeypatch):
    from neo.web.routes import selfmod as sm
    _skip_batch(resolver, armed, monkeypatch)
    monkeypatch.setattr(sm, "moved_only_by_catch_up", lambda a, b: False)
    n = _task(store)
    _card(store, n, "selfmod/m", age_secs=99 * 60)
    resolver["live"]["selfmod/m"] = {"head_sha": "5aee11cd"}
    _ship(store)                                     # skipped
    assert resolver["posts"] == []
    _ship(store)                                     # -> resolve, not limbo
    assert len(resolver["posts"]) == 1
    body = resolver["posts"][0]["body"]
    assert "branch_moved" in body and "5aee11cd" in body
    assert _drafts(store, n)[-1]["auto_ship_hold"]["reason"] == "resolving"
    # ...and it is never re-tried at the stale sha while resolving
    resolver["engine"].asks.clear()
    _ship(store)
    assert armed["batches"] == [[("selfmod/m", "deadbeef")]]


def test_skipped_at_head_too_goes_to_resolve_then_rings(
        store, resolver, armed, monkeypatch):
    """Re-queued at the head and skipped AGAIN: resolve within the cap, then
    the bell — never an endless re-queue."""
    from neo.core import notify_user as _nu
    from neo.web.routes import selfmod as sm
    monkeypatch.setattr(sm, "moved_only_by_catch_up", lambda a, b: True)

    def _batch(items, email):
        armed["batches"].append([(i["branch"], i["sha"]) for i in items])
        return 409, {"error": "nothing_to_ship", "accepted": [], "skipped": [
            {"branch": i["branch"], "error": "branch_moved"} for i in items]}
    monkeypatch.setattr(sm, "_approve_batch", _batch)
    rang = []
    orig = _nu.persist_inapp
    monkeypatch.setattr(_nu, "persist_inapp",
                        lambda *a, **k: rang.append(k) or orig(*a, **k))
    n = _task(store)
    _card(store, n, "selfmod/m", age_secs=99 * 60)
    resolver["live"]["selfmod/m"] = {"head_sha": "c0ffee11"}
    for _ in range(8):
        _ship(store)
        resolver["engine"].asks.clear()
    shas = [b[0][1] for b in armed["batches"]]
    assert shas == ["deadbeef", "c0ffee11"]          # each sha tried once
    assert len(resolver["posts"]) == tasks_mod.AUTO_RESOLVE_MAX_ATTEMPTS
    assert len(rang) == 1 and "needs you" in rang[0]["body"]


def test_panel_shows_a_skipped_card_as_stuck_not_silently_held(
        store, resolver, armed, monkeypatch):
    from neo.web.routes import selfmod as sm
    _skip_batch(resolver, armed, monkeypatch)
    monkeypatch.setattr(sm, "moved_only_by_catch_up", lambda a, b: False)
    n = _task(store)
    _card(store, n, "selfmod/m", age_secs=99 * 60)
    resolver["live"]["selfmod/m"] = {"head_sha": "5aee11cd"}
    _ship(store)
    held, stuck = [], []
    q = tasks_mod._waiting_cards_for(store, ME, since=0, limit=40,
                                     held=held, stuck=stuck)
    assert q == [] and held == []
    assert [(c["branch"], c["why"]) for c in stuck] == [("selfmod/m", "skipped")]


# moved_only_by_catch_up against a real git repo -----------------------------

def _git_repo(tmp_path):
    import subprocess as sp
    r = tmp_path / "repo"
    r.mkdir()

    def g(*a):
        return sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                       "-c", "commit.gpgsign=false", *a], cwd=r, check=True,
                      capture_output=True, text=True).stdout.strip()
    g("init", "-q", "-b", "deploy")
    (r / "a.txt").write_text("1\n2\n3\n")
    g("add", "."); g("commit", "-qm", "base")
    g("checkout", "-qb", "feat")
    (r / "b.txt").write_text("feat\n")
    g("add", "."); g("commit", "-qm", "feat")
    card = g("rev-parse", "HEAD")
    g("checkout", "-q", "deploy")
    (r / "c.txt").write_text("deploy\n")
    g("add", "."); g("commit", "-qm", "deploy moves")
    g("update-ref", "refs/remotes/origin/deploy", "deploy")
    return r, g, card


@pytest.fixture
def real_git(tmp_path, monkeypatch):
    from neo.web.routes import selfmod as sm
    r, g, card = _git_repo(tmp_path)
    monkeypatch.setattr(sm, "_REPO", r)

    class _Eng:
        DEPLOY_BRANCH = "deploy"

        @staticmethod
        def _is_ancestor(a, b):
            import subprocess as sp
            return sp.run(["git", "merge-base", "--is-ancestor", a, b],
                          cwd=r).returncode == 0
    monkeypatch.setattr(sm, "_promoter", lambda: _Eng())
    return sm, g, card


def test_clean_catch_up_merge_counts_as_catch_up(real_git):
    sm, g, card = real_git
    g("checkout", "-q", "feat")
    g("merge", "-q", "--no-edit", "deploy")
    assert sm.moved_only_by_catch_up(card, g("rev-parse", "HEAD")) is True


def test_new_commit_or_edited_merge_is_not_catch_up(real_git):
    sm, g, card = real_git
    g("checkout", "-q", "feat")
    g("merge", "-q", "--no-edit", "--no-commit", "deploy")
    from pathlib import Path as _P
    repo = _P(g("rev-parse", "--show-toplevel"))
    (repo / "b.txt").write_text("sneaked into the merge\n")
    g("add", "."); g("commit", "-qm", "merge with an edit")
    edited = g("rev-parse", "HEAD")
    assert sm.moved_only_by_catch_up(card, edited) is False
    (repo / "d.txt").write_text("own\n")
    g("add", "."); g("commit", "-qm", "own commit")
    assert sm.moved_only_by_catch_up(card, g("rev-parse", "HEAD")) is False
    assert sm.moved_only_by_catch_up(card, card) is False   # not moved
    assert sm.moved_only_by_catch_up("", card) is False


def test_own_commit_after_a_clean_catch_up_is_not_catch_up(real_git):
    sm, g, card = real_git
    g("checkout", "-q", "feat")
    g("merge", "-q", "--no-edit", "deploy")
    from pathlib import Path as _P
    repo = _P(g("rev-parse", "--show-toplevel"))
    (repo / "e.txt").write_text("unreviewed\n")
    g("add", "."); g("commit", "-qm", "own commit, no merge after it")
    assert sm.moved_only_by_catch_up(card, g("rev-parse", "HEAD")) is False


def test_a_merge_failed_refusal_notifies_admins_and_posts_to_the_thread(store, resolver, monkeypatch):
    """A gate merge that FAILED (unwritable .git/objects) is the box's
    problem: the super admins hear about it once, as an environment problem,
    with the exact error. The owning thread gets it too, so it can fix
    itself, under
    auto-ship, with no tap — never a silent hold. The one automatic retry
    needs an open approval and a clean writability pass, which this engine
    cannot give, so it goes straight to the bell + thread."""
    from neo.core import notify_user as _nu
    assert tasks_mod.MERGE_FAILED_MARKER == __import__(
        "tools.neo_promote", fromlist=["x"]).MERGE_FAILED_MARKER
    rang = []
    monkeypatch.setattr(_nu, "persist_inapp", lambda *a, **k: rang.append(k) or True)
    resolver["engine"]._super_admins = lambda: [ME, "ops@example.com"]
    n = _task(store)
    _card(store, n, "selfmod/env")
    _refuse(resolver, "selfmod/env",
            detail=("selfmod/env is behind origin/deploy and the catch-up "
                    "merge FAILED (not a conflict): git said: error: "
                    "insufficient permission for adding an object"))
    _ship(store)
    _ship(store)
    assert len(resolver["posts"]) == 1, "posted to its thread once, not per tick"
    assert sorted(k["to_email"] for k in rang) == sorted([ME, "ops@example.com"])
    assert "environment" in rang[0]["title"] and "insufficient permission" in rang[0]["body"]
    drafts = [json.loads(m["draft_meta_json"]) for m in
              store.list_vulcan_messages(n, since_id=0) if m["kind"] == "draft"]
    assert drafts[-1]["auto_ship_hold"]["reason"] == "resolving"


# the Settings panel read is fast, independent of the queue -----

def test_settings_read_never_waits_on_the_queue(store, armed, monkeypatch):
    """GET /auto_ship took 21.85s on prod because it built the queue (a live
    engine read + catch-up probe per card) before answering, and the panel
    rendered nothing until then. The switches now come back on their own; the
    queue is GET /auto_ship/queue, cached briefly."""
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.web.routes import selfmod as sm

    calls = []

    def slow_queue(*a, **kw):
        calls.append(1)
        time.sleep(1.5)
        return []

    monkeypatch.setattr(tasks_mod, "_waiting_cards_for", slow_queue)
    monkeypatch.setattr(sm, "_require_super_admin", lambda request: (ME, None))
    sm._auto_ship_queue_cache.clear()
    app = FastAPI()
    app.state.store = store
    app.include_router(sm.router)
    c = TestClient(app)
    base = sm.router.prefix

    t0 = time.monotonic()
    r = c.get(f"{base}/auto_ship")
    assert time.monotonic() - t0 < 1.0
    body = r.json()
    assert r.status_code == 200 and calls == []
    assert body["enabled"] is True and body["mine"] is True
    assert body["batch"] == "3" and body["wait_mins"] == "60"
    assert "queue" not in body and body["queue_pending"] is True

    q = c.get(f"{base}/auto_ship/queue").json()
    assert q["queue"] == {"waiting": 0, "oldest_since": None, "cards": []}
    assert calls == [1]

    # A recent read rides along on the settings and is not recomputed.
    t0 = time.monotonic()
    body = c.get(f"{base}/auto_ship").json()
    assert time.monotonic() - t0 < 1.0 and calls == [1]
    assert body["queue"]["waiting"] == 0 and "queue_pending" not in body
    c.get(f"{base}/auto_ship/queue")
    assert calls == [1]
    # ...until it expires, or a manual refresh asks for a fresh one.
    c.get(f"{base}/auto_ship/queue?fresh=1")
    assert calls == [1, 1]
    sm._auto_ship_queue_cache.clear()


def test_queue_read_failure_is_null_not_a_500(store, armed, monkeypatch):
    from neo.web.routes import selfmod as sm

    def boom(*a, **kw):
        raise RuntimeError("git wedged")

    monkeypatch.setattr(tasks_mod, "_waiting_cards_for", boom)
    sm._auto_ship_queue_cache.clear()
    assert sm._auto_ship_queue_cached(store, ME, fresh=True) is None
    sm._auto_ship_queue_cache.clear()


# A LOST approval is re-approved, not resolved -------------------
# Auto-ship recorded the approval of auto-continue;
# unattended-upgrades restarted the transient promotion unit, the
# engine closed that approval "killed", the restarted unit refused "no
# super-admin approval on record ... at <sha>", and the poller posted an
# [auto-ship resolve] turn for a refusal nothing in the branch could fix.

def _lost(box, branch, sha="deadbeef", at=100):
    _refuse(box, branch, at=at,
            detail=(f"no super-admin approval on record for {branch} at "
                    f"{sha[:12]}.\nAsked {ME} to approve it.\nApprove with "
                    "--record-approval <you@…> or POST /api/selfmod/promote."))


@pytest.fixture
def approvals(monkeypatch):
    """Every (branch, sha) auto-ship asked _approve_batch to approve."""
    from neo.web.routes import selfmod as sm
    seen: list = []

    def _batch(items, email):
        seen.append([(i["branch"], i["sha"]) for i in items])
        return 200, {"ok": True, "accepted": [
            {"branch": i["branch"], "sha": i["sha"], "approval_id": k}
            for k, i in enumerate(items)], "already_shipped": [], "skipped": []}

    monkeypatch.setattr(sm, "_approve_batch", _batch)
    return seen


def test_lost_approval_is_reapproved_at_the_same_sha_not_resolved(
        store, resolver, approvals):
    n = _task(store)
    _card(store, n, "selfmod/lost", age_secs=4000)
    _lost(resolver, "selfmod/lost")
    assert _ship(store) == 1
    assert approvals == [[("selfmod/lost", "deadbeef")]]
    assert resolver["posts"] == [], "no resolve turn for a lost approval"
    bodies = [m["body"] or "" for m in store.list_vulcan_messages(n, since_id=0)]
    assert any("Re-approved and relaunched" in b and "nothing needed resolving"
               in b for b in bodies)
    d = _drafts(store, n)[-1]
    assert d["approved_by"] == ME and d["auto_reapprove"]["attempts"] == 1


def test_lost_approval_is_capped_then_rings_never_resolves(
        store, resolver, approvals):
    from neo.core import notify_user as _nu
    rang = []
    orig = _nu.persist_inapp
    n = _task(store)
    _card(store, n, "selfmod/lost", age_secs=4000)
    _lost(resolver, "selfmod/lost", at=100)
    _ship(store)
    _lost(resolver, "selfmod/lost", at=200)       # lost again: a new refusal
    _ship(store)
    assert len(approvals) == 2
    _lost(resolver, "selfmod/lost", at=300)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(_nu, "persist_inapp",
                   lambda *a, **k: rang.append(k) or orig(*a, **k))
        _ship(store)
        _ship(store)
    assert len(approvals) == 2                    # no third re-approval
    assert len(rang) == 1                         # the bell, once
    assert resolver["posts"] == []                # and still no resolve turn


def test_lost_approval_held_by_thresholds_counts_once(
        store, resolver, armed, approvals):
    n = _task(store)
    _card(store, n, "selfmod/lost", age_secs=4000)
    _lost(resolver, "selfmod/lost")
    armed["running"] = frozenset({"selfmod/other"})   # a promotion is running
    _ship(store)
    _ship(store)
    _ship(store)
    assert approvals == []
    assert _drafts(store, n)[-1]["auto_reapprove"]["attempts"] == 1
    armed["running"] = frozenset()
    assert _ship(store) == 1
    assert approvals == [[("selfmod/lost", "deadbeef")]]
    assert resolver["posts"] == []


def test_no_approval_at_a_different_sha_is_still_resolved(
        store, resolver, approvals):
    """The branch moved past what was approved: new content needs a fresh
    card, so that one IS a resolve job — never a silent re-approval."""
    n = _task(store)
    _card(store, n, "selfmod/moved", age_secs=4000)
    _lost(resolver, "selfmod/moved", sha="cafef00dcafe")
    _ship(store)
    assert approvals == []
    assert len(resolver["posts"]) == 1


def test_lost_approval_already_skipped_at_this_sha_goes_to_resolve(
        store, resolver, approvals):
    n = _task(store)
    did = _card(store, n, "selfmod/lost", age_secs=4000)
    meta = _drafts(store, n)[-1]
    store.update_vulcan_draft(n, did, draft_meta_json=json.dumps(
        {**meta, "auto_ship_skipped": {"sha": "deadbeef", "error": "branch_moved"}}))
    _lost(resolver, "selfmod/lost")
    _ship(store)
    assert approvals == []
    assert len(resolver["posts"]) == 1


def test_lost_approval_also_quiets_an_older_card_of_the_same_branch(
        store, resolver, approvals):
    """The same branch carded in two threads: the older card (an earlier
    sha) shows the same refusal. Re-approving the current card is the whole
    job; the old one must not post a resolve turn beside it."""
    old_n, new_n = _task(store), _task(store)
    did = _card(store, old_n, "selfmod/lost", age_secs=8000)
    meta = _drafts(store, old_n)[-1]
    store.update_vulcan_draft(old_n, did, draft_meta_json=json.dumps(
        {**meta, "sha": "0bad0bad0bad"}))
    _card(store, new_n, "selfmod/lost", age_secs=4000)
    _lost(resolver, "selfmod/lost")               # names deadbeef
    _ship(store)
    assert approvals == [[("selfmod/lost", "deadbeef")]]
    assert resolver["posts"] == []


def _hand_resolved_merge_on_deploy(g):
    """Deploy gains a merge from ANOTHER branch whose conflict was resolved
    by hand (its tree is not what a clean merge-tree writes)."""
    from pathlib import Path as _P
    repo = _P(g("rev-parse", "--show-toplevel"))
    g("checkout", "-q", "deploy")
    g("checkout", "-qb", "other")
    (repo / "a.txt").write_text("1\nother\n3\n")
    g("add", "."); g("commit", "-qm", "other edits a")
    g("checkout", "-q", "deploy")
    (repo / "a.txt").write_text("1\ndeploy\n3\n")
    g("add", "."); g("commit", "-qm", "deploy edits a")
    import subprocess as sp
    c = sp.run(["git", "-c", "user.name=t", "-c", "user.email=t@t",
                "merge", "-q", "--no-edit", "other"], cwd=repo,
               capture_output=True, text=True)
    assert c.returncode != 0 and "CONFLICT" in c.stdout + c.stderr
    (repo / "a.txt").write_text("1\nresolved by hand\n3\n")
    g("add", "."); g("commit", "-qm", "merge other (hand-resolved)")
    g("update-ref", "refs/remotes/origin/deploy", "deploy")
    return repo


def test_catch_up_past_a_hand_resolved_merge_on_deploy_is_catch_up(real_git):
    """The merge scan walked merges ALREADY ON DEPLOY (from other
    branches); a hand-resolved one made every later catch-up read False, so
    auto-ship never re-offered the moved head."""
    sm, g, card = real_git
    _hand_resolved_merge_on_deploy(g)
    g("checkout", "-q", "feat")
    g("merge", "-q", "--no-edit", "deploy")
    assert sm.moved_only_by_catch_up(card, g("rev-parse", "HEAD")) is True


def test_own_edited_merge_still_not_catch_up_with_hand_merge_on_deploy(real_git):
    sm, g, card = real_git
    repo = _hand_resolved_merge_on_deploy(g)
    g("checkout", "-q", "feat")
    g("merge", "-q", "--no-edit", "--no-commit", "deploy")
    (repo / "b.txt").write_text("sneaked into the merge\n")
    g("add", "."); g("commit", "-qm", "merge with an edit")
    assert sm.moved_only_by_catch_up(card, g("rev-parse", "HEAD")) is False
