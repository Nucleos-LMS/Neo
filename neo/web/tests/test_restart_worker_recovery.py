"""A restart must bring back every turn it killed, not two of them.

the super admin: *"every time a card gets promoted, all the workers in
running tasks die. Can we make it so the server when it comes back restarts
every worker that just died from the previous restart?"*

Recovery already existed — ``reap_unanswered_web_runs`` runs once at startup
— but it ran with the STEADY-STATE parameters, and all three of them are
wrong for the one moment we know for a fact that every worker is dead:

  * ``limit=2``: a promotion that killed six turns brought two back.
  * ``min_age_secs=60``: a turn killed seconds before the deploy was "too
    young to be dead", on a box that had just had its process table wiped.
  * the 300s recent-pending guard: it exists to avoid double-dispatching a
    turn that is still running, and after a restart it excluded exactly the
    turns killed most recently — so the person whose turn died closest to
    the deploy waited the longest for it to come back.

What it must NOT lose is the double-dispatch protection, which is a live
process scan, not a clock. Two stacked workers share one output jsonl and
every run's reply is thrown away (reached attempt 4 that way).
"""
from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from neo.web.routes import tasks as vt  # noqa: E402


class _Store:
    def __init__(self, db_path):
        self.db_path = db_path
        self.updates = []

    def _rows(self):
        c = sqlite3.connect(str(self.db_path))
        c.row_factory = sqlite3.Row
        return c

    def get_task(self, tn):
        c = self._rows()
        r = c.execute("SELECT * FROM tasks WHERE task_number=?", (tn,)).fetchone()
        c.close()
        return dict(r) if r else None

    def bump_redispatch(self, tn):
        return 1

    def update_task(self, tn, **kw):
        self.updates.append((tn, kw))

    def append_vulcan_message(self, **kw):
        pass


class _App:
    def __init__(self, store):
        self.state = type("S", (), {"store": store})()


@pytest.fixture()
def world(tmp_path, monkeypatch):
    """Three web turns with no Neo answer, aged 10s / 90s / 2h."""
    # Ages are relative to the moment THIS test runs, not module import —
    # a full-suite run imports this file minutes before the test executes,
    # and a stale clock quietly ages "90s old" past the 300s guard.
    NOW = int(time.time())
    db = tmp_path / "state.db"
    c = sqlite3.connect(str(db))
    c.execute("""CREATE TABLE tasks (task_number INTEGER PRIMARY KEY,
                 status TEXT, last_active_at INTEGER, archived_at INTEGER,
                 workspace TEXT)""")
    c.execute("""CREATE TABLE vulcan_thread_messages (
                 id INTEGER PRIMARY KEY AUTOINCREMENT, task_number INTEGER,
                 author TEXT, source TEXT, body TEXT, kind TEXT,
                 created_at INTEGER)""")
    for tn, age in ((101, 10), (102, 90), (103, 7200)):
        # last_active_at = when it was dispatched, i.e. when the ask landed.
        c.execute("INSERT INTO tasks VALUES (?,?,?,?,?)",
                  (tn, "pending", NOW - age, 0, str(tmp_path / f"ws{tn}")))
        c.execute("""INSERT INTO vulcan_thread_messages
                     (task_number, author, source, body, kind, created_at)
                     VALUES (?,?,?,?,?,?)""",
                  (tn, "alex@example.com", "vulcan", f"do thing {tn}",
                   "message", NOW - age))
        (tmp_path / f"ws{tn}").mkdir()
    c.commit()
    c.close()

    store = _Store(db)
    app = _App(store)
    spawned: list[int] = []
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: [])   # all dead
    monkeypatch.setattr(vt, "_resolve_workspace",
                        lambda t: Path(t["workspace"]))
    monkeypatch.setattr(vt, "_spawn_neo_run",
                        lambda *, app, store, task, prompt:
                        spawned.append(int(task["task_number"])))
    return app, spawned


def test_the_steady_state_sweep_leaves_the_freshest_victims_behind(world):
    """Not a bug in the sweep — this is what it is FOR. Pinned so the
    restart numbers below are visibly a different question, not a tweak."""
    app, spawned = world
    vt.reap_unanswered_web_runs(app)
    assert 101 not in spawned, "10s old: inside min_age AND inside the 300s guard"
    assert 102 not in spawned, "90s old: still inside the 300s recent-pending guard"


def test_a_restart_recovers_every_turn_it_killed(world):
    """The ask, exactly: everything that was running comes back."""
    app, spawned = world
    n = vt.reap_unanswered_web_runs(
        app, min_age_secs=0, limit=vt.RESTART_RECOVERY_LIMIT,
        skip_recent_pending_secs=0, reason="restart recovery")
    assert n == 3
    assert sorted(spawned) == [101, 102, 103]


def test_the_restart_pass_still_refuses_to_stack_a_second_worker(world, monkeypatch):
    """THE GUARANTEE. Relaxing the CLOCK must not relax the liveness check:
    a turn whose worker survived (only neo-web restarted, say) is left
    alone. Two workers on one task throw away each other's replies."""
    app, spawned = world
    monkeypatch.setattr(vt, "_live_worker_ages",
                        lambda tn: [(4242, 12)] if tn == 101 else [])
    vt.reap_unanswered_web_runs(
        app, min_age_secs=0, limit=vt.RESTART_RECOVERY_LIMIT,
        skip_recent_pending_secs=0, reason="restart recovery")
    assert 101 not in spawned, "a live worker must survive the restart pass"
    assert sorted(spawned) == [102, 103]


def test_the_restart_pass_fails_closed_when_liveness_is_unknown(world, monkeypatch):
    """None means the procfs scan FAILED, not that the task is idle. The
    restart pass inherits that rule unchanged."""
    app, spawned = world
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: None)
    vt.reap_unanswered_web_runs(
        app, min_age_secs=0, limit=vt.RESTART_RECOVERY_LIMIT,
        skip_recent_pending_secs=0, reason="restart recovery")
    assert spawned == []


def test_a_live_session_stream_survives_the_restart_pass(world, monkeypatch):
    """neo-sessions may not have restarted with neo-web. Its heartbeat stamp
    is the liveness signal for a session turn, which has no worker process
    at all."""
    app, spawned = world
    ws = Path(app.state.store.get_task(102)["workspace"])
    (ws / ".session-streaming").write_text("")
    vt.reap_unanswered_web_runs(
        app, min_age_secs=0, limit=vt.RESTART_RECOVERY_LIMIT,
        skip_recent_pending_secs=0, reason="restart recovery")
    assert 102 not in spawned
    assert sorted(spawned) == [101, 103]


def test_a_deleted_or_archived_thread_is_not_resurrected(world):
    """The loudest of the clocks that brought a deleted thread back was this
    reaper. A restart must not undo that."""
    app, spawned = world
    c = sqlite3.connect(str(app.state.store.db_path))
    c.execute("UPDATE tasks SET status='deleted' WHERE task_number=101")
    c.execute("UPDATE tasks SET archived_at=? WHERE task_number=102",
              (int(time.time()),))
    c.commit()
    c.close()
    vt.reap_unanswered_web_runs(
        app, min_age_secs=0, limit=vt.RESTART_RECOVERY_LIMIT,
        skip_recent_pending_secs=0, reason="restart recovery")
    assert spawned == [103]


def test_the_recovery_window_bounds_how_far_back_a_restart_looks(world):
    """A task stuck 'pending' since last week is not something this restart
    killed, and must not be re-dispatched on every boot forever."""
    app, spawned = world
    vt.reap_unanswered_web_runs(
        app, min_age_secs=0, max_age_secs=3600,
        limit=vt.RESTART_RECOVERY_LIMIT,
        skip_recent_pending_secs=0, reason="restart recovery")
    assert 103 not in spawned, "2h old is outside a 1h window"
    assert sorted(spawned) == [101, 102]


def test_startup_uses_the_restart_parameters_not_the_sweep_defaults():
    """The whole fix is WHICH numbers startup passes. Pinned at the source,
    because calling it bare is exactly the bug and it reads as correct."""
    import inspect

    from neo.web import app as vapp
    src = inspect.getsource(vapp)
    call = src[src.index("reap_unanswered_web_runs, app,"):]
    call = call[:call.index(")")]
    assert "min_age_secs=0" in call
    assert "skip_recent_pending_secs=0" in call
    assert "RESTART_RECOVERY_LIMIT" in call
    assert vt.RESTART_RECOVERY_LIMIT > 2


# --------------------------------------------------------------------------- #
# The re-dispatch budget                                                       #
# --------------------------------------------------------------------------- #

def _exhausted(world, monkeypatch, attempts: int):
    app, spawned = world
    monkeypatch.setattr(type(app.state.store), "bump_redispatch",
                        lambda self, tn: attempts, raising=False)
    posted = []
    monkeypatch.setattr(type(app.state.store), "append_vulcan_message",
                        lambda self, **kw: posted.append(kw), raising=False)
    return app, spawned, posted


def test_restarts_do_not_spend_the_timeout_budget_at_the_same_rate(world, monkeypatch):
    """The counter resets on each new USER message, not each answer, so every
    restart of one long turn spends from the same budget as a real timeout.
    Six promotions landed in three hours; a turn living across
    four of them would have been tombstoned for 'timing out'."""
    app, spawned, posted = _exhausted(world, monkeypatch, attempts=5)
    vt.reap_unanswered_web_runs(
        app, min_age_secs=0, limit=vt.RESTART_RECOVERY_LIMIT,
        skip_recent_pending_secs=0, reason="restart recovery",
        max_redispatch=vt.RESTART_RECOVERY_MAX_ATTEMPTS)
    assert spawned, "5 restarts is inside the restart budget — keep recovering"
    assert posted == [], "and nothing is tombstoned"


def test_the_steady_state_budget_is_unchanged(world, monkeypatch):
    """The timeout cap is a real diagnosis and must not be loosened by this.
    (The tombstone WORDING changed — honest about surviving
    background workers, Alex-approved — but it must still read as a TIMEOUT
    diagnosis with the narrower-slice advice, never the restart wording.)"""
    app, spawned, posted = _exhausted(world, monkeypatch, attempts=5)
    vt.reap_unanswered_web_runs(app, min_age_secs=0, skip_recent_pending_secs=0)
    assert spawned == [], "5 > the default cap of 4"
    assert posted, "and the turn is tombstoned, as before"
    body = posted[0]["body"]
    assert "timing out" in body and "narrower slice" in body
    assert "restarting" not in body


def test_the_final_budgeted_attempt_is_an_offload_turn(world, monkeypatch):
    """The last dispatch INSIDE the cap carries the recovery directive (detach
    to background, continue from the middle) instead of a plain restart — a
    fifth identical restart of inline work dies exactly like the first four
    did. It must SPEND attempt 4, not add an attempt 5: the budget above is
    pinned unchanged."""
    app, spawned, posted = _exhausted(world, monkeypatch, attempts=4)
    prompts = []
    monkeypatch.setattr(vt, "_spawn_neo_run",
                        lambda *, app, store, task, prompt:
                        (spawned.append(int(task["task_number"])),
                         prompts.append(prompt)))
    vt.reap_unanswered_web_runs(app, min_age_secs=0, skip_recent_pending_secs=0)
    assert spawned, "attempt 4 is inside the budget and must still dispatch"
    assert posted == [], "nothing is tombstoned while budget remains"
    assert all("RECOVERY DIRECTIVE" in p for p in prompts), \
        "the final budgeted attempt carries the offload directive"
    assert all("do thing" in p for p in prompts), \
        "the original request still rides along after the directive"


def test_a_restart_tombstone_says_restarts_not_timeouts(world, monkeypatch):
    """'Give me a narrower slice' is advice for a turn that timed out. Handing
    it to someone whose turn was killed by deploys sends them to fix a
    problem they do not have."""
    app, spawned, posted = _exhausted(world, monkeypatch, attempts=99)
    vt.reap_unanswered_web_runs(
        app, min_age_secs=0, limit=vt.RESTART_RECOVERY_LIMIT,
        skip_recent_pending_secs=0, reason="restart recovery",
        max_redispatch=vt.RESTART_RECOVERY_MAX_ATTEMPTS)
    assert spawned == []
    assert posted, "an exhausted turn still gets an honest answer, not silence"
    body = posted[0]["body"]
    assert "restarting" in body and "send it again" in body
    assert "too large for one run" not in body
    assert "narrower slice" not in body, \
        "the timeout diagnosis must not leak into the restart tombstone"
