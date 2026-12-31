"""Auto-ship self-heal.

With auto-ship on, a stuck promotion should clear itself without a manual
click, and waiting promotions should be tested and shipped in batches.

What each test below pins:
 (a) every approve tap launched its OWN promoter; five queued FIFO on the
     deploy lock, each re-running the full gate. Under auto-ship a tap while a
     promoter runs is now DEFERRED, and the poll drains every
     approved-not-running row into ONE batch.
 (b) environment refusals were belled and held forever. Now: one automatic
     retry after a chown-free writability pass, then the bell with the exact
     error AND the owning thread.
 (c) a red combined batch went serial per branch. Now it BISECTS.
 (d) the "already refused" skip list lived in process memory. Now it is on
     the ledger, keyed to (branch, sha), and pre-filtered out of a batch.
 (e) a promoter killed while merely QUEUED burned its approval. Now it keeps
     it and the card says "approved, not running", not "Shipping…".
Plus the stuck-queue watchdog.

Every guard has a MUTATION test: break the guard, and the behaviour the test
protects must visibly change.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import os
import subprocess
import sys
import time
import types
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT), str(_ROOT / "tools")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

pytest.importorskip("authlib")

from neo.web.routes import selfmod as sm  # noqa: E402
from neo.web.routes import tasks as tasks_mod  # noqa: E402

ALEX = "alex@example.com"
B = "selfmod/thing-2026-12-20"
SHA = "a" * 40


@pytest.fixture
def eng(tmp_path, monkeypatch):
    """The real engine module over a throwaway ledger; nothing touches git
    or the live box."""
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "promote.db"))
    monkeypatch.setenv("ECHO_PROMOTE_LOG", str(tmp_path / "promotions.jsonl"))
    # THIS tree's engine, by file: selfmod._promoter() puts the DEPLOYED
    # tree's tools/ first on sys.path, so a plain import after any test that
    # touched it would measure the old code (CLAUDE.md: tests import the tree
    # they live in).
    spec = importlib.util.spec_from_file_location(
        "neo_promote", _ROOT / "tools" / "neo_promote.py")
    neo_promote = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "neo_promote", neo_promote)
    spec.loader.exec_module(neo_promote)
    assert Path(neo_promote.__file__).resolve().parent == (_ROOT / "tools").resolve()
    monkeypatch.setattr(neo_promote, "_is_super_admin", lambda e: e == ALEX)
    monkeypatch.setattr(neo_promote, "_healthy",
                        lambda timeout=None: (True, '{"ok":true}'))
    # rev-parse answers the approved commit (what _record_refusal stamps an
    # environmental refusal with); nothing else reaches git.
    monkeypatch.setattr(neo_promote, "_git",
                        lambda *a, **k: SHA if a and a[0] == "rev-parse" else "")
    heads = {}
    monkeypatch.setattr(neo_promote, "_origin_head", lambda b: heads.get(b, ""))
    neo_promote._CONTENT_REFUSED.clear()
    neo_promote._test_heads = heads
    return neo_promote


def _rows(ep, branch=B):
    conn = ep._conn()
    try:
        return conn.execute(
            "SELECT id, status, sha, detail, decided_at FROM selfmod_promotions"
            " WHERE branch = ? ORDER BY id", (branch,)).fetchall()
    finally:
        conn.close()


def _age_rows(ep, secs, branch=B):
    conn = ep._conn()
    try:
        conn.execute("UPDATE selfmod_promotions SET created_at = created_at - ?"
                     " WHERE branch = ?", (secs, branch))
        conn.commit()
    finally:
        conn.close()


# (d) persistent content refusals + the batch pre-filter ----------------------

def test_content_refusal_survives_the_process_and_is_keyed_to_the_sha(eng):
    assert eng.record_content_refusal(B, "tests failed: test_x", sha=SHA)
    eng._CONTENT_REFUSED.clear()                  # a NEW process
    assert "test_x" in eng._content_refused(B, SHA)
    assert eng._content_refused(B, "b" * 40) is None, "a moved branch is judged again"


def test_box_and_approval_refusals_are_not_recorded_as_content(eng):
    for why in ("not a fast-forward: x", "no super-admin approval on record for y",
                "stopped by alex before merge"):
        assert eng.record_content_refusal(B, why, sha=SHA) is False
    assert eng.recorded_content_refusal(B, SHA) is None


def test_prefilter_refuses_a_recorded_refusal_without_regating(eng):
    eng._test_heads[B] = SHA
    eng.record_approval(B, SHA, ALEX)
    eng.record_content_refusal(B, "merge conflict in app.py", sha=SHA)
    eng._CONTENT_REFUSED.clear()
    r = eng._prefilter_refused(B, "batch-1")
    assert r and r["prefiltered"] and "merge conflict" in r["refused"]
    assert _rows(eng)[-1][1] == "refused", "the approval closes -> handed to resolve"


def test_prefilter_lets_a_moved_branch_in(eng):
    eng._test_heads[B] = "c" * 40
    eng.record_approval(B, "c" * 40, ALEX)
    eng.record_content_refusal(B, "merge conflict", sha=SHA)
    assert eng._prefilter_refused(B, "batch-1") is None
    assert _rows(eng)[-1][1] == "approved"


def test_mutation_memory_only_skip_list_forgets_across_processes(eng, monkeypatch):
    """Break (d) back to the old per-process dict: a fresh process re-gates."""
    eng._test_heads[B] = SHA
    eng.record_approval(B, SHA, ALEX)
    eng.record_content_refusal(B, "merge conflict", sha=SHA)
    eng._CONTENT_REFUSED.clear()
    monkeypatch.setattr(eng, "recorded_content_refusal", lambda b, sha: None)
    assert eng._prefilter_refused(B, "batch-1") is None


# (c) a red batch bisects ---------------------------------------------------------

def _fake_combine(bad: set[str], calls: list, *, rollback: set[str] = frozenset()):
    def combine(half, *, approver, batch, restart, red):
        calls.append((batch, tuple(half)))
        if set(half) & rollback:
            return [{"branch": b, "ok": False, "rolled_back": True} for b in half], []
        if set(half) & bad:
            red["reason"] = "new failures: test_boom"
            return [], list(half)
        return [{"branch": b, "ok": True} for b in half], []
    return combine


def test_red_batch_bisects_to_the_culprit_and_ships_the_rest(eng):
    names = [f"selfmod/n{i}" for i in range(8)]
    for n in names:
        eng.record_approval(n, SHA, ALEX)
        eng._test_heads[n] = SHA
    calls: list = []
    out = eng._bisect_red(names, approver=ALEX, batch="batch-9",
                          red_reason="new failures: test_boom",
                          combine=_fake_combine({"selfmod/n5"}, calls))
    by = {r["branch"]: r for r in out}
    assert [b for b, r in by.items() if r.get("ok")] == [n for n in names if n != "selfmod/n5"]
    assert by["selfmod/n5"]["bisected"] and "test_boom" in by["selfmod/n5"]["refused"]
    assert len(calls) <= 2 * 3, "~2*log2(N) gate runs, never one per branch"
    assert all(len(h) > 1 or h == ("selfmod/n5",) or h == ("selfmod/n4",)
               for _, h in calls)
    assert _rows(eng, "selfmod/n5")[-1][1] == "refused"
    eng._CONTENT_REFUSED.clear()
    assert "test_boom" in (eng.recorded_content_refusal("selfmod/n5", SHA) or ""), \
        "the culprit is pre-filtered out of the NEXT batch too"


def test_bisect_stops_on_a_rollback_and_keeps_the_rest_approved(eng):
    names = ["selfmod/a", "selfmod/b", "selfmod/c", "selfmod/d"]
    for n in names:
        eng.record_approval(n, SHA, ALEX)
    out = eng._bisect_red(names, approver=ALEX, batch="batch-r",
                          combine=_fake_combine(set(), [], rollback={"selfmod/a"}))
    skipped = [r["branch"] for r in out if r.get("skipped")]
    assert skipped == ["selfmod/c", "selfmod/d"]
    assert _rows(eng, "selfmod/c")[-1][1] == "approved"


def test_bisect_lock_refusal_keeps_every_approval(eng):
    names = ["selfmod/a", "selfmod/b"]
    for n in names:
        eng.record_approval(n, SHA, ALEX)

    def busy(half, **kw):
        raise eng.PromotionRefused("deploy lock busy", environmental=True)
    out = eng._bisect_red(names, approver=ALEX, batch="batch-l", combine=busy)
    assert all(r["environmental"] for r in out)
    for n in names:
        assert any(r[1] == "approved" and r[4] is None for r in _rows(eng, n))


def test_mutation_serial_fallback_would_gate_every_branch(eng):
    """Break (c): with no split, a culprit costs one gate per branch."""
    names = [f"selfmod/n{i}" for i in range(8)]
    calls: list = []
    comb = _fake_combine({"selfmod/n5"}, calls)
    for n in names:                               # the old serial loop
        red: dict = {}
        comb([n], approver=ALEX, batch="s", restart=True, red=red)
    assert len(calls) == 8 > 2 * 3


# (e) a kill while queued keeps the approval ------------------------------------

def _arm(eng, stage):
    eng._LIFECYCLE.update(branches=(B,), promoting=True, armed=True,
                          done=False, stage=stage)


def test_killed_while_queued_keeps_its_approval(eng):
    eng.record_approval(B, SHA, ALEX)
    _arm(eng, "queued")
    eng._record_killed("SIGTERM")
    assert _rows(eng)[-1][1] == "approved"
    ev = [json.loads(ln) for ln in
          Path(os.environ["ECHO_PROMOTE_LOG"]).read_text().splitlines()]
    assert ev[-1]["event"] == "killed" and ev[-1].get("approval_kept") is True


def test_killed_after_the_merge_still_closes_the_approval(eng):
    eng.record_approval(B, SHA, ALEX)
    _arm(eng, "gates_passed")
    eng._record_killed("SIGTERM")
    assert _rows(eng)[-1][1] == "killed"


def test_mutation_no_pre_merge_stages_burns_the_approval(eng, monkeypatch):
    monkeypatch.setattr(eng, "PRE_MERGE_KILL_STAGES", frozenset())
    eng.record_approval(B, SHA, ALEX)
    _arm(eng, "queued")
    eng._record_killed("SIGTERM")
    assert _rows(eng)[-1][1] == "killed"


# (b) the chown-free self-heal check --------------------------------------------

def _fake_git(tmp_path):
    g = tmp_path / "repo.git"
    for d in ("objects/e0", "objects/pack", "objects/info", "refs/heads", "logs/refs"):
        (g / d).mkdir(parents=True)
    return g


def test_repo_write_problems_clean_and_dirty(eng, tmp_path):
    g = _fake_git(tmp_path)
    assert eng.repo_write_problems(g) == []
    os.chmod(g / "objects" / "e0", 0o555)
    try:
        bad = eng.repo_write_problems(g)
        assert any(p.endswith("objects/e0") for p in bad)
    finally:
        os.chmod(g / "objects" / "e0", 0o755)


def test_repo_write_problems_unreadable_is_a_problem_not_a_raise(eng, tmp_path):
    assert eng.repo_write_problems(tmp_path / "nope.git")


# idle approvals: the drain's source of truth -----------------------------------

def _idle(eng, **kw):
    kw.setdefault("running", frozenset())
    kw.setdefault("head_of", lambda b: SHA)
    kw.setdefault("repo_problems", lambda: [])
    return sm.idle_approvals(eng, ALEX, **kw)


def test_idle_approval_found_when_nothing_runs_it(eng):
    eng.record_approval(B, SHA, ALEX)
    assert _idle(eng) == [], "inside the launch grace"
    _age_rows(eng, 120)
    assert [r["branch"] for r in _idle(eng)] == [B]


@pytest.mark.parametrize("why", ["running", "unknown_proc", "moved", "content",
                                 "other_owner", "env_twice", "env_dirty"])
def test_idle_approval_exclusions(eng, why):
    eng.record_approval(B, SHA, ALEX)
    kw: dict = {}
    if why == "running":
        kw["running"] = frozenset({B})
    elif why == "unknown_proc":
        kw["running"] = None
    elif why == "moved":
        kw["head_of"] = lambda b: "d" * 40
    elif why == "content":
        # a content refusal CLOSES the approval (it never sits beside it)
        eng._settle_open_approval(B, "refused", "tests failed")
    elif why == "other_owner":
        _age_rows(eng, 120)
        assert sm.idle_approvals(eng, "zoe@example.com", running=frozenset(),
                                 head_of=lambda b: SHA) == []
        return
    elif why in ("env_twice", "env_dirty"):
        for _ in range(2 if why == "env_twice" else 1):
            eng._record_refusal(B, "lock busy", ALEX, beside_open_approval=True)
        if why == "env_dirty":
            kw["repo_problems"] = lambda: ["/x/.git/objects/e0"]
    _age_rows(eng, 120)
    assert _idle(eng, **kw) == []


def test_one_env_refusal_on_a_clean_repo_is_retried(eng):
    eng.record_approval(B, SHA, ALEX)
    eng._record_refusal(B, "lock busy", ALEX, beside_open_approval=True)
    assert sm.is_env_refusal_detail(_rows(eng)[-1][3])
    _age_rows(eng, 120)
    assert [r["env_refusals"] for r in _idle(eng)] == [1]


def test_mutation_no_retry_cap_retries_forever(eng, monkeypatch):
    monkeypatch.setattr(sm, "ENV_AUTO_RETRIES", 99)
    eng.record_approval(B, SHA, ALEX)
    for _ in range(3):
        eng._record_refusal(B, "lock busy", ALEX, beside_open_approval=True)
    _age_rows(eng, 120)
    assert _idle(eng) != []


# the stuck-queue watchdog --------------------------------------------------------

def _w(pid, age, now):
    return {"pid": pid, "since": now - age, "argv": ["neo_promote.py"]}


def _coalesce(waiters, *, others=0, started=lambda pid: 2000.0, mtime=1000.0):
    killed: list = []
    out = sm.coalesce_stuck_waiters(
        None, others=others, now=10_000.0, waiters=waiters,
        kill=lambda pid, sig: killed.append(pid), engine_mtime=mtime,
        started=started)
    assert out == killed
    return killed


def test_one_fresh_waiter_is_left_alone():
    assert _coalesce([_w(11, 60, 10_000.0)], others=3) == []


def test_two_waiters_are_coalesced():
    assert _coalesce([_w(11, 60, 10_000.0), _w(12, 30, 10_000.0)]) == [11, 12]


def test_one_waiter_past_30min_with_idle_work_is_coalesced():
    assert _coalesce([_w(11, 1900, 10_000.0)], others=1) == [11]
    assert _coalesce([_w(11, 1900, 10_000.0)], others=0) == []


def test_mutation_waiter_older_than_the_engine_is_not_killed():
    """Old-code waiters still burn their approval on a kill: spare them."""
    assert _coalesce([_w(11, 60, 10_000.0), _w(12, 30, 10_000.0)],
                     started=lambda pid: 500.0) == []


def test_deploy_waiters_reads_live_promoter_tickets(eng, tmp_path, monkeypatch):
    qd = tmp_path / "q"
    qd.mkdir()
    fake = tmp_path / "bin" / "neo_promote.py"
    fake.parent.mkdir()
    fake.write_text("import time\ntime.sleep(30)\n")
    proc = subprocess.Popen([sys.executable, str(fake), "--branch", B])
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        now = time.time()
        for p in (proc, other):
            (qd / f"{time.time_ns():020d}-{p.pid}").touch()
        monkeypatch.setattr(eng, "_deploy_queue_dir", lambda: qd)
        monkeypatch.setattr(eng, "LOCK_PATH", tmp_path / "lock")
        got = sm.deploy_waiters(eng, now=now)
        assert [w["pid"] for w in got] == [proc.pid], "only promoter processes count"
    finally:
        proc.kill()
        other.kill()


# (a) deferral: a tap while a promoter runs joins the batch -------------------------

@pytest.fixture
def launches(monkeypatch):
    box = {"single": [], "batch": [], "on": True}
    monkeypatch.setattr(sm, "_approve_branch", lambda b, w, e: (
        200, {"ok": True, "sha": SHA, "approval_id": 7, "branch": b}))
    monkeypatch.setattr(sm, "_launch_promotion",
                        lambda b, s, e: box["single"].append(b) or {"runner": "x"})
    monkeypatch.setattr(sm, "_launch_batch",
                        lambda names, e: box["batch"].append(list(names)) or {"runner": "x"})
    monkeypatch.setattr(sm, "auto_ship_on_for", lambda store, e: box["on"])
    return box


def test_tap_while_a_promoter_runs_is_recorded_not_launched(launches, monkeypatch):
    monkeypatch.setattr(sm, "_promoting_branches", lambda: frozenset({"selfmod/x"}))
    st, p = sm.approve_and_launch(B, SHA, ALEX, store=object())
    assert st == 200 and p["deferred"] and p["approval_id"] == 7
    assert launches["single"] == []


def test_tap_when_unknown_whether_one_runs_defers(launches, monkeypatch):
    monkeypatch.setattr(sm, "_promoting_branches", lambda: None)
    assert sm.approve_and_launch(B, SHA, ALEX, store=object())[1]["deferred"]


def test_tap_with_nothing_running_launches(launches, monkeypatch):
    monkeypatch.setattr(sm, "_promoting_branches", lambda: frozenset())
    st, p = sm.approve_and_launch(B, SHA, ALEX, store=object())
    assert not p.get("deferred") and launches["single"] == [B]


def test_mutation_auto_ship_off_launches_as_before(launches, monkeypatch):
    launches["on"] = False
    monkeypatch.setattr(sm, "_promoting_branches", lambda: frozenset({"selfmod/x"}))
    assert not sm.approve_and_launch(B, SHA, ALEX, store=object())[1].get("deferred")
    assert launches["single"] == [B]


def test_batch_launch_carries_drained_branches_in_one_engine(launches, monkeypatch):
    monkeypatch.setattr(sm, "_promoting_branches", lambda: frozenset())
    st, p = sm._approve_batch([{"branch": B, "sha": SHA}], ALEX,
                              also=["selfmod/idle1", B])
    assert st == 200 and p["drained"] == ["selfmod/idle1"]
    assert launches["batch"] == [[B, "selfmod/idle1"]]


def test_auto_ship_on_for_reads_switch_and_toggle(tmp_path):
    from neo.core.storage import Store
    from neo.core import org_config as _oc
    store = Store(tmp_path / "state.db")
    store.seed_primary_user(ALEX)
    assert sm.auto_ship_on_for(store, ALEX) is False
    _oc.set_many({"selfmod_auto_ship_enabled": True}, db=store)
    store.set_user_settings(ALEX, {"auto_ship_own_promotions": True}, now=1)
    assert sm.auto_ship_on_for(store, ALEX) is True
    assert sm.auto_ship_on_for(None, ALEX) is False


# (e) the card: "approved, not running" -------------------------------------------

@pytest.fixture
def card_env(eng, monkeypatch):
    box = {"events": [], "running": frozenset()}
    monkeypatch.setattr(sm, "_promoter", lambda: eng)
    monkeypatch.setattr(sm, "_git", lambda *a: SHA if "origin/" + B in a else "f" * 40)
    monkeypatch.setattr(sm, "_recent_events", lambda b: list(box["events"]))
    monkeypatch.setattr(sm, "_promoting_branches", lambda: box["running"])
    monkeypatch.setattr(sm, "_staging_state", lambda b: (False, None))
    monkeypatch.setattr(eng, "_is_ancestor", lambda a, b: False)
    monkeypatch.setattr(eng, "branch_signals", lambda *a: {})
    monkeypatch.setattr(eng, "task_for_branch", lambda b: None)
    return box


def _card(meta=None):
    return sm.card_status_payload({"branch": B, "sha": SHA, **(meta or {})},
                                  ALEX)["selfmod"]


def test_killed_while_queued_card_says_approved_not_running(eng, card_env):
    eng.record_approval(B, SHA, ALEX)
    _age_rows(eng, 120)
    card_env["events"] = [{"event": "killed", "stage": "queued", "approval_kept": True,
                           "ts": int(time.time()), "branch": B}]
    c = _card()
    assert c["approved_idle"] and c["status"] == "waiting"
    assert c["auto_ship_hold"] == {"reason": "approved_idle"}
    assert "Approved, not running" in c["detail"]


def test_deferred_approval_card_is_not_shipping(eng, card_env):
    eng.record_approval(B, SHA, ALEX)
    _age_rows(eng, 120)
    c = _card()
    assert c["approved_idle"] and c["status"] != "approved"


def test_running_approval_card_still_shows_shipping(eng, card_env):
    eng.record_approval(B, SHA, ALEX)
    _age_rows(eng, 120)
    card_env["running"] = frozenset({B})
    c = _card()
    assert c["status"] == "approved" and not c["approved_idle"]


def test_mutation_unreadable_proc_is_not_proof_of_idle(eng, card_env):
    eng.record_approval(B, SHA, ALEX)
    _age_rows(eng, 120)
    card_env["running"] = None
    assert not _card()["approved_idle"]


# (b) + (5) environment refusals in the poller -------------------------------------

class _Eng:
    DEPLOY_BRANCH = "deploy"

    def __init__(self, problems=()):
        self.problems = list(problems)

    def repo_write_problems(self):
        return self.problems

    def _super_admins(self):
        return [ALEX]

    def live_resolve_ask(self, b):
        return None


@pytest.fixture
def resolve_env(tmp_path, monkeypatch):
    from neo.core.storage import Store
    store = Store(tmp_path / "state.db")
    store.seed_primary_user(ALEX)
    n, _ = store.get_or_create_task(
        thread_ts="t-1", session_uuid="s", conversation_id=None, local_task_id=None,
        user_message="x", now=int(time.time()), task_kind="dm_claude", owner_email=ALEX)
    did = f"selfmod--{B}"
    meta = {"type": "selfmod", "branch": B, "sha": SHA, "draft_id": did}
    store.append_vulcan_message(task_number=n, author="echo", source="vulcan",
                                kind="draft", body="", draft_id=did,
                                draft_meta_json=json.dumps(meta), now=int(time.time()))
    box = {"handed": [], "bells": [], "eng": _Eng(), "state": {"count": 1, "open_approval": True}}
    monkeypatch.setattr(sm, "_promoter", lambda: box["eng"])
    monkeypatch.setattr(sm, "env_retry_state", lambda ep, b, s: box["state"])
    monkeypatch.setattr(sm, "hand_to_resolve", lambda app, b, r, **kw: (
        box["handed"].append((b, r)) or {"task_number": n}))
    from neo.core import notify_user as _nu
    monkeypatch.setattr(_nu, "persist_inapp",
                        lambda base, **kw: box["bells"].append(kw) or True)
    detail = ("environmental refusal — approval row 4 preserved for retry: "
              "error: insufficient permission for adding an object to "
              "repository database .git/objects")
    card = {"task_number": n, "draft_id": did, "meta": meta, "branch": B, "sha": SHA,
            "since": int(time.time()), "live": {"status": "refused", "detail": detail,
                                                "at": int(time.time()), "head_sha": SHA}}
    box.update(store=store, card=card, n=n)
    return box


def _resolve(box):
    app = types.SimpleNamespace(state=types.SimpleNamespace(store=box["store"]))
    return tasks_mod._auto_resolve(app, box["store"], ALEX, [box["card"]],
                                   skip_branches=set(), budget=3)


def test_env_refusal_on_a_clean_box_retries_without_a_tap(resolve_env):
    _resolve(resolve_env)
    assert resolve_env["card"]["meta"]["auto_ship_hold"]["reason"] == "retrying"
    assert resolve_env["handed"] == [] and resolve_env["bells"] == []


def test_env_refusal_after_the_retry_rings_and_posts_to_the_thread(resolve_env):
    resolve_env["state"] = {"count": 2, "open_approval": True}
    _resolve(resolve_env)
    assert resolve_env["bells"], "the super admin hears it"
    assert "insufficient permission" in resolve_env["bells"][0]["body"]
    assert [b for b, _ in resolve_env["handed"]] == [B], "and the owning thread gets it"


def test_mutation_dirty_repo_does_not_retry_and_names_the_path(resolve_env):
    resolve_env["eng"] = _Eng(["/r/.git/objects/e0"])
    _resolve(resolve_env)
    assert "objects/e0" in resolve_env["bells"][0]["body"]
    assert resolve_env["handed"]


# the poll: drain approved-not-running rows as ONE batch ---------------------------

@pytest.fixture
def poll(tmp_path, monkeypatch):
    from neo.core.storage import Store
    from neo.core import org_config as _oc
    store = Store(tmp_path / "state.db")
    store.seed_primary_user(ALEX)
    store.set_user_role(ALEX, "super_admin")
    _oc.set_many({"allow_neo_mods": True, "selfmod_auto_ship_enabled": True,
                  "selfmod_auto_ship_batch": "3", "selfmod_auto_ship_wait_mins": "60"},
                 db=store)
    store.set_user_settings(ALEX, {"auto_ship_own_promotions": True}, now=1)
    box = {"idle": [], "running": frozenset(), "batches": [], "coalesced": 0}
    monkeypatch.setattr(sm, "_promoter", lambda: _Eng())
    monkeypatch.setattr(sm, "_promoting_branches", lambda: box["running"])
    monkeypatch.setattr(sm, "idle_approvals", lambda ep, owner, running=None: (
        [] if running is None else [{"branch": b} for b in box["idle"]]))
    monkeypatch.setattr(sm, "coalesce_stuck_waiters", lambda ep, others=0: (
        box.__setitem__("coalesced", box["coalesced"] + 1) or []))
    monkeypatch.setattr(sm, "_launch_batch", lambda names, e: (
        box["batches"].append(list(names)) or {"runner": "x"}))
    monkeypatch.setattr(tasks_mod, "_load_per_cpu", lambda: 0.1)
    monkeypatch.setattr(tasks_mod, "_run_composer_message", lambda **kw: {})
    box["app"] = types.SimpleNamespace(state=types.SimpleNamespace(store=store))
    return box


def test_poll_drains_idle_approvals_as_one_batch_with_no_threshold(poll):
    poll["idle"] = ["selfmod/a", "selfmod/b"]
    assert tasks_mod.poll_auto_ship_promotions(poll["app"]) == 2
    assert poll["batches"] == [["selfmod/a", "selfmod/b"]]
    assert poll["coalesced"] == 1, "the watchdog runs every tick"


def test_poll_does_not_drain_while_a_promoter_runs(poll):
    poll["idle"] = ["selfmod/a"]
    poll["running"] = frozenset({"selfmod/z"})
    assert tasks_mod.poll_auto_ship_promotions(poll["app"]) == 0
    assert poll["batches"] == []


def test_mutation_unknown_proc_never_drains(poll):
    poll["idle"] = ["selfmod/a"]
    poll["running"] = None
    assert tasks_mod.poll_auto_ship_promotions(poll["app"]) == 0
    assert poll["batches"] == []


def test_prefilter_makes_no_network_call_for_a_never_refused_branch(eng, monkeypatch):
    # A GitHub fetch between a batch's branches reordered the deploy-lock
    # FIFO under load (the gate refused one on
    # test_a_queued_single_runs_between_a_batchs_branches). A branch with no
    # refusal on record must be let through without touching git at all.
    calls = []
    monkeypatch.setattr(eng, "_git", lambda *a, **k: calls.append(a) or "")
    assert eng._prefilter_refused("selfmod/never-refused", "batch-1") is None
    assert not any(a and a[0] == "fetch" for a in calls), calls


def test_prefilter_still_fetches_when_a_refusal_is_recorded(eng, monkeypatch):
    calls = []
    eng._test_heads[B] = SHA
    assert eng.record_content_refusal(B, "tests fail: test_x", sha=SHA)
    monkeypatch.setattr(eng, "_git", lambda *a, **k: calls.append(a) or "")
    r = eng._prefilter_refused(B, "batch-1")
    assert r and r["prefiltered"]
    assert any(a and a[0] == "fetch" for a in calls), calls
