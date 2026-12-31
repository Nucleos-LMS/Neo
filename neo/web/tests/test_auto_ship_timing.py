"""Auto-ship keeps its 15-minute promise.

Avery had auto-ship ON at batch 5 / wait 15 / max load 0.85, and cards still
sat for hours. What prod's journal and state.db showed:

 A. ZOMBIE ROWS. A revised card APPENDS a new row ("a revised card
    moves to the bottom"), the old row stays, unapproved. The poller counted
    that stale row as a waiting card: 153 "nothing_to_ship" refusals,
    and its age made every fresh card look hours old (shipped in 2-4 min).
 B. INHERITED APPROVAL. A card re-emitted at a NEW commit merged the old
    row's meta, approved_by included, so the new commit looked approved and
    auto-ship never offered it (email-card-rich-edit, 19h+).
 C. SILENT REFUSALS. A refused card (catch-up merge conflict) rang nothing.
 D. A RE-EMIT RESET THE TIMER; E. ONLY ONE CARD PER THREAD COUNTED.

Every test here runs on a FAKE CLOCK.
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

ME = "alex@example.com"
T0 = 1_800_000_000


class _App:
    def __init__(self, store):
        self.state = types.SimpleNamespace(store=store)


@pytest.fixture
def clock(monkeypatch):
    box = {"now": float(T0)}
    monkeypatch.setattr(time, "time", lambda: box["now"])
    return box


@pytest.fixture
def store(tmp_path, clock):
    from neo.core.storage import Store
    return Store(tmp_path / "state.db")


def _org(store, **kv):
    from neo.core import org_config as _oc
    _oc.set_many(kv, db=getattr(store, "_base", store))


def _task(store, owner=ME) -> int:
    n, _ = store.get_or_create_task(
        thread_ts=f"t-{time.time_ns()}", session_uuid="s", conversation_id=None,
        local_task_id=None, user_message="x", now=int(time.time()),
        task_kind="dm_claude", owner_email=owner)
    return n


def _row(store, n, branch, *, at, sha="deadbeef", **extra):
    did = f"selfmod--{branch}"
    meta = {"type": "selfmod", "branch": branch, "sha": sha, "draft_id": did,
            **extra}
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="draft", body="",
        draft_id=did, draft_meta_json=json.dumps(meta), now=int(at))
    return did


def _newest_meta(store, n, branch):
    rows = [m for m in store.list_vulcan_messages(n, since_id=0)
            if m.get("kind") == "draft"
            and json.loads(m.get("draft_meta_json") or "{}").get("branch") == branch]
    meta = json.loads(rows[-1]["draft_meta_json"])
    meta["_draft_id"] = rows[-1]["draft_id"]
    return meta


@pytest.fixture
def armed(store, monkeypatch):
    """Avery's settings: batch 5, wait 15, max load 0.85. Engine stubbed."""
    from neo.web.routes import selfmod as sm
    store.seed_primary_user(ME)
    store.set_user_role(ME, "super_admin")
    _org(store, allow_neo_mods=True, selfmod_auto_ship_enabled=True,
         selfmod_auto_ship_batch="5", selfmod_auto_ship_wait_mins="15",
         selfmod_auto_ship_max_load="0.85")
    store.set_user_settings(ME, {"auto_ship_own_promotions": True}, now=1)
    box = {"batches": [], "running": frozenset(), "load": 0.1,
           "status": {}, "skip": {}}

    def _status(meta, viewer):
        if meta.get("approved_by"):
            st = {"status": "approved", "can_approve": True}
        else:
            st = {"status": "waiting", "can_approve": True}
        st.update(box["status"].get(meta.get("branch"), {}))
        return {"selfmod": st}

    monkeypatch.setattr(sm, "card_status_payload", _status)

    def _batch(items, email):
        box["batches"].append([i["branch"] for i in items])
        acc = [i for i in items if i["branch"] not in box["skip"]]
        skipped = [{"branch": i["branch"], **box["skip"][i["branch"]]}
                   for i in items if i["branch"] in box["skip"]]
        if not acc:
            return 409, {"error": "nothing_to_ship", "accepted": [],
                         "skipped": skipped}
        return 200, {"ok": True, "accepted": [
            {"branch": i["branch"], "sha": i["sha"], "approval_id": k}
            for k, i in enumerate(acc)], "already_shipped": [],
            "skipped": skipped}

    monkeypatch.setattr(sm, "_approve_batch", _batch)
    monkeypatch.setattr(sm, "_promoting_branches", lambda: box["running"])
    monkeypatch.setattr(tasks_mod, "_load_per_cpu", lambda: box["load"])
    # Auto-resolve's hand-off: recorded, never a real turn.
    box["resolves"] = []

    def _hand(app, branch, reason, *, author, note=None, sha=None):
        box["resolves"].append({"branch": branch, "reason": reason,
                                "author": author, "sha": sha})
        return {"ok": True, "task_number": None, "branch": branch}

    monkeypatch.setattr(sm, "hand_to_resolve", _hand)
    return box


def _tick(store):
    return tasks_mod.poll_auto_ship_promotions(_App(store))


# --- the promise itself ------------------------------------------------------

def test_card_older_than_wait_ships(store, armed, clock):
    n = _task(store)
    _row(store, n, "selfmod/one", at=T0)
    clock["now"] = T0 + 14 * 60
    assert _tick(store) == 0
    hold = _newest_meta(store, n, "selfmod/one")["auto_ship_hold"]
    assert hold == {"reason": "window", "until": T0 + 15 * 60,
                    "batch": 5, "waiting": 1}
    clock["now"] = T0 + 15 * 60 + 1
    assert _tick(store) == 1
    assert armed["batches"] == [["selfmod/one"]]
    meta = _newest_meta(store, n, "selfmod/one")
    assert meta["approved_by"] == ME and "auto_ship_hold" not in meta


# --- A. a stale row of a revised card ----------------------------------------

def test_stale_row_of_a_revised_card_is_not_a_waiting_card(store, armed, clock):
    """Row 75351: the old row (old sha, never approved) sat under
    the newer approved row and was counted as waiting for 17 hours."""
    old = _task(store)
    _row(store, old, "selfmod/rich", at=T0 - 17 * 3600, sha="5a6d1385")
    _row(store, old, "selfmod/rich", at=T0 - 16 * 3600, sha="5a1c3fae",
         approved_by=ME, approved_at=T0 - 16 * 3600)
    fresh = _task(store)
    _row(store, fresh, "selfmod/new", at=T0 - 60)
    assert _tick(store) == 0, "a fresh card must wait its window"
    assert armed["batches"] == [], "the stale row must never be offered"
    clock["now"] = T0 + 15 * 60
    assert _tick(store) == 1
    assert armed["batches"] == [["selfmod/new"]]


# --- B. a re-emit at a new commit is a new ask --------------------------------

def test_reemit_at_new_sha_does_not_inherit_the_old_approval():
    prev = {"type": "selfmod", "branch": "selfmod/x", "sha": "5a80ec7d",
            "approved_by": ME, "approved_at": 1, "approval_id": 7,
            "auto_approved": True, "auto_approved_via": "auto_ship_setting",
            "title": "t"}
    new = tasks_mod._carry_card_meta(prev, {"type": "selfmod",
                                            "branch": "selfmod/x",
                                            "sha": "5a1c3fae"})
    for k in ("approved_by", "approved_at", "approval_id", "auto_approved",
              "auto_approved_via"):
        assert k not in new, k
    assert new["title"] == "t" and new["sha"] == "5a1c3fae"
    same = tasks_mod._carry_card_meta(prev, {"type": "selfmod",
                                             "branch": "selfmod/x",
                                             "sha": "5a80ec7d"})
    assert same["approved_by"] == ME, "same commit keeps its approval"


def test_reemitted_card_at_new_sha_ships_end_to_end(store, armed, clock,
                                                     monkeypatch):
    """Through _deliver_neo_reply: approved at sha A, re-emitted at sha B,
    the poller must see B as waiting and ship it once B waited 15 min."""
    from neo.web.routes import selfmod as sm

    class _Ep:
        def card_meta_for(self, branch, sha):
            return {"type": "selfmod", "branch": branch, "sha": sha,
                    "draft_id": "selfmod--" + branch.removeprefix("selfmod/"),
                    "commits": [{"sha": sha, "subject": "s"}]}

        def remember_branch_task(self, branch, tn):
            return None

    monkeypatch.setattr(sm, "_promoter", lambda: _Ep())
    monkeypatch.setattr(tasks_mod, "mirror_to_channels",
                        lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(tasks_mod, "_hold_group_posts",
                        lambda *a, **kw: set(), raising=False)
    n = _task(store)
    task = store.get_task(n)

    def _emit(sha):
        text = ("Shipping.\n\n[DRAFT_CARD: " + json.dumps(
            {"type": "selfmod", "branch": "selfmod/rich", "sha": sha,
             "title": "Rich edit", "draft_id": "selfmod--rich"}) + "]\n")
        assert tasks_mod._deliver_neo_reply(store, dict(task), text) is True

    _emit("5a80ec7d")
    meta = _newest_meta(store, n, "selfmod/rich")
    did = meta.pop("_draft_id")
    store.update_vulcan_draft(n, did, draft_meta_json=json.dumps(
        {**meta, "approved_by": ME, "approved_at": T0, "approval_id": 1,
         "auto_approved": True, "auto_approved_via": "auto_ship_setting"}))
    clock["now"] = T0 + 600
    _emit("5a1c3fae")
    newest = _newest_meta(store, n, "selfmod/rich")
    assert newest["sha"] == "5a1c3fae"
    assert "approved_by" not in newest
    clock["now"] = T0 + 600 + 15 * 60 + 1
    assert _tick(store) == 1
    assert armed["batches"] == [["selfmod/rich"]]


# --- D. a re-emit at the same commit keeps its place in the queue ----------

def test_reemit_at_same_sha_keeps_the_timer(store, armed, clock):
    n = _task(store)
    _row(store, n, "selfmod/s", at=T0 - 16 * 60, title="first")
    _row(store, n, "selfmod/s", at=T0 - 60, title="reworded")
    assert _tick(store) == 1, "timed from the commit's first offer"


# --- E. every card in a thread, each branch once -----------------------------

def test_two_cards_in_one_thread_both_count(store, armed, clock):
    n = _task(store)
    _row(store, n, "selfmod/a", at=T0 - 20 * 60)
    _row(store, n, "selfmod/b", at=T0 - 20 * 60)
    assert _tick(store) == 2
    assert sorted(armed["batches"][0]) == ["selfmod/a", "selfmod/b"]


def test_same_branch_in_two_threads_ships_once(store, armed, clock):
    _row(store, _task(store), "selfmod/dup", at=T0 - 20 * 60)
    _row(store, _task(store), "selfmod/dup", at=T0 - 18 * 60)
    _tick(store)
    assert armed["batches"] == [["selfmod/dup"]]


# --- the load hold is bounded -----------------------------------------------

def test_load_hold_is_bounded_at_three_times_the_wait(store, armed, clock):
    armed["load"] = 0.95
    n = _task(store)
    _row(store, n, "selfmod/l", at=T0)
    clock["now"] = T0 + 16 * 60
    assert _tick(store) == 0
    hold = _newest_meta(store, n, "selfmod/l")["auto_ship_hold"]
    assert hold["reason"] == "load"
    assert hold["load"] == 0.95 and hold["max_load"] == 0.85
    assert hold["until"] == T0 + 45 * 60
    clock["now"] = T0 + 44 * 60
    assert _tick(store) == 0
    clock["now"] = T0 + 45 * 60
    assert _tick(store) == 1, "a loaded box never holds past 3x the wait"


def test_running_promotion_is_named_as_the_hold(store, armed, clock):
    armed["running"] = frozenset({"selfmod/other"})
    n = _task(store)
    _row(store, n, "selfmod/p", at=T0 - 20 * 60)
    assert _tick(store) == 0
    assert _newest_meta(store, n, "selfmod/p")["auto_ship_hold"] == {
        "reason": "promoting"}


# --- a skipped card says why and is not retried every tick ------------------

def test_skipped_card_records_why_and_is_not_retried(store, armed, clock):
    armed["skip"]["selfmod/moved"] = {"error": "branch_moved",
                                      "detail": "the branch moved past this card"}
    n = _task(store)
    _row(store, n, "selfmod/moved", at=T0 - 20 * 60)
    assert _tick(store) == 0
    hold = _newest_meta(store, n, "selfmod/moved")["auto_ship_hold"]
    assert hold["reason"] == "skipped" and hold["error"] == "branch_moved"
    assert hold["sha"] == "deadbeef"
    for _ in range(3):
        clock["now"] += 95
        _tick(store)
    assert armed["batches"] == [["selfmod/moved"]], "tried once, not every tick"


# --- C. a refusal is handed to Neo; the bell rings once, after the cap -------
#
# Previously, a refusal rang the bell and waited for a human tap on "Ask
# Neo to resolve"; refusals sat red for days. With auto-ship on, auto-ship
# makes that tap itself, and the human hears about it only when two hand-offs
# at the same commit did not move it.

def test_refusal_is_handed_to_resolve_and_rings_once_after_the_cap(
        store, armed, clock, monkeypatch):
    from neo.core import notify_user as nu
    calls = []
    real = nu.persist_inapp

    def _spy(*a, **kw):
        calls.append(kw)
        return real(*a, **kw)

    monkeypatch.setattr(nu, "persist_inapp", _spy)
    n = _task(store)
    _row(store, n, "selfmod/hf", at=T0 - 60)
    armed["status"]["selfmod/hf"] = {
        "status": "refused", "at": T0 - 30,
        "detail": "catch-up merge of origin/main conflicts"}
    clock["now"] += 95
    _tick(store)
    assert [r["branch"] for r in armed["resolves"]] == ["selfmod/hf"]
    assert armed["resolves"][0]["author"] == ME
    assert "conflicts" in armed["resolves"][0]["reason"]
    assert calls == [], "a hand-off is not a bell"
    hold = _newest_meta(store, n, "selfmod/hf")["auto_ship_hold"]
    assert hold["reason"] == "resolving" and hold["attempt"] == 1
    for _ in range(4):
        clock["now"] += 95
        _tick(store)
    assert len(armed["resolves"]) == tasks_mod.AUTO_RESOLVE_MAX_ATTEMPTS
    assert len(calls) == 1
    assert calls[0]["kind"] == "blocked"
    assert calls[0]["task_number"] == n
    assert "selfmod/hf" in calls[0]["title"]
    assert "needs you" in calls[0]["body"]
    hold = _newest_meta(store, n, "selfmod/hf")["auto_ship_hold"]
    assert hold["reason"] == "needs_you" and "conflicts" in hold["detail"]
    assert armed["batches"] == [], "a refused card is not re-approved"


def test_refusal_after_auto_approval_is_also_resolved(store, armed, clock,
                                                      monkeypatch):
    """The batch auto-ship approved was refused inside the run (conflict):
    the card is approved (closed), the refusal still gets resolved."""
    from neo.core import notify_user as nu
    calls = []
    monkeypatch.setattr(nu, "persist_inapp",
                        lambda *a, **kw: calls.append(kw) or True)
    n = _task(store)
    _row(store, n, "selfmod/c", at=T0 - 600, approved_by=ME,
         approved_at=T0 - 500, auto_approved=True,
         auto_approved_via="auto_ship_setting")
    armed["status"]["selfmod/c"] = {"status": "refused", "at": T0 - 400,
                                    "detail": "conflict"}
    _tick(store)
    assert [r["branch"] for r in armed["resolves"]] == ["selfmod/c"]
    assert calls == []


# --- the pure hold helper ---------------------------------------------------

def test_hold_helper_shapes():
    cfg = {"batch": 5, "wait_mins": 15, "max_load": 0.85}
    h = tasks_mod.auto_ship_hold
    assert h("ship", n=1, oldest_since=T0, cfg=cfg, load=0.1, promoting=False) is None
    assert h("idle", n=0, oldest_since=None, cfg=cfg, load=0.1, promoting=False) is None
    assert h("debounce", n=2, oldest_since=T0, cfg=cfg, load=0.1,
             promoting=False)["until"] == T0 + 900
    assert h("busy", n=2, oldest_since=T0, cfg=cfg, load=None,
             promoting=True) == {"reason": "promoting"}
    assert h("busy", n=2, oldest_since=T0, cfg=cfg, load=0.9234,
             promoting=False) == {"reason": "load", "load": 0.92,
                                  "max_load": 0.85, "until": T0 + 2700}
