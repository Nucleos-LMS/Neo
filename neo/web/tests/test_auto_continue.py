"""Never make the person say "continue".

Every ending that used to say "say continue" now registers ONE automatic
wake on the task (neo.core.auto_continue -> continuations):

* the foreground-limit note (turn_epilogue.limit_note),
* the model's own closing "say continue" / "want me to continue?",
* a turn that died mid-work (neo_session snag note),
* the reaper tombstone after the offload retry (routes/tasks.py).

Only a paused (stuck) loop or a failed registration hands it back, plainly.
Paths are relative to __file__: the gate runs this in a detached worktree.
"""
from __future__ import annotations

import re
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
for p in (str(ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)

from neo.core import auto_continue as ac  # noqa: E402
from neo.core import continuations as C  # noqa: E402
from neo.core import turn_epilogue as te  # noqa: E402

OWNER = "alex@example.com"
ASK = re.compile(r"say\s+[\"'“]?continue|reply\s+[\"'“`]?continue", re.I)


@pytest.fixture
def store(monkeypatch):
    from neo.core.storage import Store
    st = Store(Path(tempfile.mktemp(suffix=".db")))
    tn, _ = st.get_or_create_task(thread_ts="web-ac", session_uuid="u1",
                                  conversation_id=None, local_task_id="web-ac",
                                  user_message="build it", now=1000,
                                  task_kind="dm_claude", owner_email=OWNER)
    st.tn = tn
    monkeypatch.setattr(ac, "_open_store", lambda: st)
    return st


def _pending(st):
    return st.list_continuations(task_number=st.tn, status=("pending",))


def _report(refusals=2, events=None, launches=None):
    return {"refusals": refusals, "budget_s": 60, "launches": launches or [],
            "events": events if events is not None else [
                {"tool": "Bash", "kind": "work", "command": "npm run build"},
                {"tool": "Write", "kind": "work", "target": "/w/app.js",
                 "rescued": "/w/.neo-rescued/app.js"}]}


# --- the foreground-limit note --------------------------------------------

def test_limit_turn_schedules_a_wake_and_never_asks(store, tmp_path):
    out = te.apply("Here is the plan.\n\n[TITLE: X]", tmp_path, _report(),
                   task_number=store.tn, requester=OWNER)
    assert ac.PICKUP_NOTE in out
    assert not ASK.search(out) and "refused and not run" not in out
    assert out.rstrip().endswith("[TITLE: X]")
    rows = _pending(store)
    assert len(rows) == 1
    d = rows[0]["directive"]
    assert d.startswith(ac.MARK) and "npm run build" in d and "neo detach" in d
    assert ".neo-rescued" in d and rows[0]["user_email"] == OWNER


def test_second_limit_turn_does_not_stack_wakes(store, tmp_path):
    te.apply("a", tmp_path, _report(), task_number=store.tn, requester=OWNER)
    out = te.apply("b", tmp_path, _report(), task_number=store.tn, requester=OWNER)
    assert ac.PICKUP_NOTE in out and len(_pending(store)) == 1


def test_no_task_falls_back_without_say_continue(tmp_path):
    out = te.apply("x", tmp_path, _report(), task_number=None)
    assert "refused and not run" in out and "couldn't schedule" in out
    assert not ASK.search(out)


def test_handed_off_turn_schedules_nothing(store, tmp_path):
    (tmp_path / "attachments").mkdir()
    out = te.apply("ok", tmp_path, _report(launches=["build"]), task_number=store.tn, requester=OWNER)
    assert ac.PICKUP_NOTE not in out and not _pending(store)


# --- the model's own "say continue" ---------------------------------------

def test_model_say_continue_triggers_wake_and_is_stripped(store, tmp_path):
    txt = ("Built the parser. Say continue and I'll run the tests next.\n\n"
           "[TOOLS: github]")
    out = te.apply(txt, tmp_path, {}, task_number=store.tn, requester=OWNER)
    assert not ASK.search(out) and "Built the parser." in out
    assert "automatically" in out and out.rstrip().endswith("[TOOLS: github]")
    assert len(_pending(store)) == 1


def test_model_want_me_to_continue_question(store, tmp_path):
    out = te.apply("Done with wave 1.\n\nWant me to continue with wave 2?",
                   tmp_path, {}, task_number=store.tn, requester=OWNER)
    assert "Want me to continue" not in out and len(_pending(store)) == 1


def test_model_ask_with_a_launched_job_is_dropped_not_woken(store, tmp_path):
    out = te.apply("Launched. If no update arrives, say \"continue\" here.",
                   tmp_path, _report(refusals=0, events=[], launches=["j"]),
                   task_number=store.tn, requester=OWNER)
    assert not ASK.search(out) and not _pending(store)


def test_feature_docs_mid_body_are_not_a_stall(store, tmp_path):
    txt = ("Voice reader: if you interrupt, say \"continue\" to resume.\n"
           + "Details. " * 80 + "\nShipped.")
    assert te.apply(txt, tmp_path, {}, task_number=store.tn, requester=OWNER) == txt
    assert not _pending(store)


@pytest.mark.parametrize("t", [
    "Say continue and I'll run the rest as a background job.",
    "Reply `continue` and I'll pick up where I left off.",
    "Should I keep going on the remaining hosts?",
    "Would you like me to continue with the rest?",
])
def test_asks_detected(t):
    assert ac.asks_to_continue("Some work.\n\n" + t)


@pytest.mark.parametrize("t", [
    "Continue reading below for details.",
    "The job will continue in the background.",
    "Say go and I'll send the email.",  # outward gate: not auto-woken
])
def test_non_asks_ignored(t):
    assert not ac.asks_to_continue(t)


# --- the mid-turn snag note -----------------------------------------------

def test_snag_note_never_asks_and_schedules(store):
    from neo.web.neo_session import _SNAG_NOTE, _snag_pickup
    assert not ASK.search(_SNAG_NOTE)
    out = _snag_pickup("partial answer\n\n" + _SNAG_NOTE, store.tn, store=store, requester=OWNER)
    assert _SNAG_NOTE in out and len(_pending(store)) == 1


# --- the reaper tombstone ---------------------------------------------------

def test_tombstone_schedules_a_wake(store):
    from neo.web.routes import tasks as T
    body = T._tombstone_pickup(store, store.tn, "unanswered web run")
    assert body and "automatically" in body and not ASK.search(body)
    rows = _pending(store)
    assert len(rows) == 1 and "Do NOT rerun the work inline" in rows[0]["directive"]


def test_no_live_db_write_under_pytest(monkeypatch):
    monkeypatch.delenv("NEO_STATE_DB", raising=False)
    res = ac.schedule(12345, reason="x")
    assert res["status"] == ac.FAILED


# --- no count cap; only a stuck loop pauses -------------

def _post(st, author, source, at, kind="message", body="hi"):
    with st._conn() as c:
        c.execute("INSERT INTO vulcan_thread_messages (task_number, author, source,"
                  " kind, body, created_at) VALUES (?,?,?,?,?,?)",
                  (st.tn, author, source, kind, body, at))


def _pickup(st, t, reply):
    """One automatic pickup: register, fire it at t, and let its turn post
    ``reply`` (None = the turn said nothing but the pickup note)."""
    res = ac.schedule(st.tn, reason="limit", user_email=OWNER, store=st, now=t)
    if res["status"] == ac.SCHEDULED:
        assert C.fire_due(st, lambda r, trig: True, now=t + 61) == 1
        _post(st, "echo", "vulcan", t + 70, body=reply or ac.PICKUP_NOTE)
    return res


def _notes(st):
    with st._conn() as c:
        return [r[0] for r in c.execute(
            "SELECT body FROM vulcan_thread_messages WHERE task_number = ? "
            "AND body = ?", (st.tn, ac.PAUSE_NOTE.format(n=ac.PAUSE_AFTER)))]


def _bells(st):
    with st._conn() as c:
        return c.execute("SELECT COUNT(*) FROM notifications WHERE task_number = ?",
                         (st.tn,)).fetchone()[0]


def test_there_is_no_count_cap_left():
    assert not hasattr(C, "CHAIN_MAX") and not hasattr(ac, "EXHAUSTED")


def test_fifty_productive_pickups_in_a_row_all_fire(store):
    for i in range(50):
        res = _pickup(store, 2000 + i * 200, f"stage {i} built and tested")
        assert res["status"] == ac.SCHEDULED, (i, res)
    assert len(store.list_continuations(task_number=store.tn, status=("fired",),
                                        limit=100)) == 50
    assert not _notes(store)


def test_a_stuck_loop_pauses_once_and_notifies_once(store):
    results = [_pickup(store, 2000 + i * 200, None)["status"] for i in range(12)]
    assert results[:ac.PAUSE_AFTER + 1] == [ac.SCHEDULED] * (ac.PAUSE_AFTER + 1)
    assert set(results[ac.PAUSE_AFTER + 1:]) == {ac.PAUSED}
    assert len(_notes(store)) == 1 and _bells(store) == 1
    assert not _pending(store)
    assert "Reply here" in ac.fallback_line({"status": ac.PAUSED, "after": 5})


def test_a_human_reply_resumes_it(store):
    for i in range(10):
        _pickup(store, 2000 + i * 200, None)
    assert _pickup(store, 5000, None)["status"] == ac.PAUSED
    _post(store, OWNER, "web", 6000, body="keep going")
    assert _pickup(store, 6100, None)["status"] == ac.SCHEDULED
    for i in range(ac.PAUSE_AFTER):
        assert _pickup(store, 7000 + i * 200, None)["status"] == ac.SCHEDULED
    assert _pickup(store, 9000, None)["status"] == ac.PAUSED
    assert len(_notes(store)) == 2, "a second pause after a new reply notifies again"


def test_any_progress_in_a_run_clears_the_count(store):
    for i in range(ac.PAUSE_AFTER - 1):
        _pickup(store, 2000 + i * 200, None)
    _pickup(store, 4000, "launched the batch, 3 of 9 done")
    for i in range(ac.PAUSE_AFTER):
        assert _pickup(store, 5000 + i * 200, None)["status"] == ac.SCHEDULED


def test_old_exhausted_rows_do_not_block_a_task(store):
    for i in range(25):
        cid = store.create_continuation(user_email=OWNER, task_number=store.tn,
                                        directive=f"w{i}", deadline_at=1500, now=1100)
        store.mark_continuation(cid, status="fired", trigger="deadline",
                                fired_at=1200 + i)
        _post(store, "echo", "vulcan", 1200 + i, body="did a thing")
    with store._conn() as c:
        c.execute("UPDATE task_continuations SET status = 'exhausted'")
    assert _pickup(store, 3000, "carried on")["status"] == ac.SCHEDULED
    out = te.apply("x", Path(tempfile.mkdtemp()), _report(), task_number=store.tn,
                   requester=OWNER)
    assert "automatic pickups" not in out


def test_unreadable_progress_counts_as_progress(store, monkeypatch):
    for i in range(10):
        _pickup(store, 2000 + i * 200, None)
    monkeypatch.setattr(type(store), "last_human_message_at",
                        lambda self, tn: 1 / 0)
    assert store.stalled_pickups(store.tn, 5, ac._is_status) is False
