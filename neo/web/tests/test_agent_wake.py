"""Neo's own wakes cost a full turn each: screen and coalesce them.

Pinned here:
  * a detach check-in on a job that is alive AND whose log moved re-arms the
    SAME reminder row (the job's finish path cancels it by id) with no turn;
  * finished / dead / never-started / stalled / unreadable jobs still wake —
    the screen only ever removes a turn when it is sure;
  * finish-wakes and user reminders are never screened;
  * one task's agent wakes go out as ONE delivery, identical texts once,
    and a failed delivery leaves every row of the group pending;
  * identical pending agent wakes on a task are stored once.

Hermetic: throwaway SQLite Store, a fake job dir under tmp_path, the
delivery callable injected.
"""
from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_REPO_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core import agent_wake, reminders  # noqa: E402
from neo.core.storage import Store  # noqa: E402

USER = "owner@example.com"
TASK = 3695


def _detach():
    spec = importlib.util.spec_from_file_location(
        "detach_under_test", _REPO_ROOT / "tools" / "detach.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture()
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


@pytest.fixture(autouse=True)
def _flags(monkeypatch):
    for k in ("NEO_AGENT_WAKE_SCREEN", "ECHO_AGENT_WAKE_SCREEN",
              "NEO_AGENT_WAKE_COALESCE_SECS", "ECHO_AGENT_WAKE_COALESCE_SECS",
              "NEO_AGENT_CHECKIN_MAX_SILENT_SECS",
              "ECHO_AGENT_CHECKIN_MAX_SILENT_SECS"):
        monkeypatch.delenv(k, raising=False)


def _dead_pid() -> int:
    p = subprocess.Popen([sys.executable, "-c", "pass"])
    p.wait()
    return p.pid


def _job(ws: Path, name: str, *, pid: int | None = None, done: bool = False,
         log_mtime: float | None = None) -> Path:
    jd = ws / ".echo-jobs" / name
    jd.mkdir(parents=True)
    (jd / "job.json").write_text(json.dumps({"name": name, "state": "running",
                                             "task_number": TASK}))
    (jd / "log").write_text("working\n")
    if pid is not None:
        (jd / "pid").write_text(f"{pid}\n")
    if done:
        (jd / "exit").write_text("0\n")
        (jd / "DONE").write_text("1\n")
    if log_mtime is not None:
        os.utime(jd / "log", (log_mtime, log_mtime))
    return jd


def _checkin_text(ws: Path, name: str) -> str:
    return _detach()._checkin_text(name, ws / ".echo-jobs" / name)


def _schedule(store, text, *, created, fire, audience="agent", task=TASK,
              user=USER):
    return reminders.schedule(store, user_email=user, text=text,
                              at_epoch=fire, task_number=task, now=created,
                              audience=audience)["id"]


def _fire(store, now, *, outcome=True, window=None):
    seen: list = []

    def deliver(row):
        seen.append(row)
        return outcome

    n = reminders.fire_due(
        store, deliver, now=now, screen=lambda r: agent_wake.screen(r, now=now),
        coalesce_secs=agent_wake.coalesce_secs() if window is None else window)
    return n, seen


# --- the text contract with tools/detach.py --------------------------------
def test_parses_the_text_detach_actually_writes(tmp_path):
    ws = tmp_path / "ws"
    parsed = agent_wake.parse_checkin(_checkin_text(ws, "v5-wave1219"))
    assert parsed == ("v5-wave1219", ws)


def test_finish_and_start_check_texts_are_not_check_ins(tmp_path):
    d = _detach()
    jd = tmp_path / "ws" / ".echo-jobs" / "j"
    assert agent_wake.parse_checkin(d._done_text("j", jd, 0)) is None
    assert agent_wake.parse_checkin(d._startcheck_text("j", jd, ["x"])) is None


# --- screen: silent only when sure ------------------------------------------
def test_alive_and_progressing_rearms_the_same_row_without_a_turn(store, tmp_path):
    now = int(time.time())
    ws = tmp_path / "ws"
    _job(ws, "build", pid=os.getpid(), log_mtime=now - 60)
    rid = _schedule(store, _checkin_text(ws, "build"),
                    created=now - 2700, fire=now - 10)
    n, seen = _fire(store, now)
    assert (n, seen) == (0, [])
    row = store.get_reminder(rid)
    assert row["status"] == "pending"
    assert row["next_at"] == now + 2690   # same cadence as it was booked with
    assert row["last_fired_at"] == now


def test_stalled_job_wakes(store, tmp_path):
    now = int(time.time())
    ws = tmp_path / "ws"
    _job(ws, "build", pid=os.getpid(), log_mtime=now - 4000)
    rid = _schedule(store, _checkin_text(ws, "build"),
                    created=now - 2700, fire=now - 10)
    n, seen = _fire(store, now)
    assert n == 1 and len(seen) == 1
    assert store.get_reminder(rid)["status"] == "done"


@pytest.mark.parametrize("kind", ["done", "dead", "unstarted", "missing"])
def test_anything_but_alive_wakes(store, tmp_path, kind):
    now = int(time.time())
    ws = tmp_path / "ws"
    if kind == "done":
        _job(ws, "j", pid=os.getpid(), done=True, log_mtime=now - 5)
    elif kind == "dead":
        _job(ws, "j", pid=_dead_pid(), log_mtime=now - 5)
    elif kind == "unstarted":
        _job(ws, "j", pid=None, log_mtime=now - 5)
    _schedule(store, _checkin_text(ws, "j"), created=now - 2700, fire=now - 10)
    n, seen = _fire(store, now)
    assert n == 1 and len(seen) == 1, kind


def test_a_long_silence_still_gets_a_periodic_look(store, tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_AGENT_CHECKIN_MAX_SILENT_SECS", "3600")
    now = int(time.time())
    ws = tmp_path / "ws"
    _job(ws, "j", pid=os.getpid(), log_mtime=now - 5)
    _schedule(store, _checkin_text(ws, "j"), created=now - 3700, fire=now - 10)
    assert _fire(store, now)[0] == 1


def test_screen_off_delivers_everything(store, tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_AGENT_WAKE_SCREEN", "0")
    now = int(time.time())
    ws = tmp_path / "ws"
    _job(ws, "j", pid=os.getpid(), log_mtime=now - 5)
    _schedule(store, _checkin_text(ws, "j"), created=now - 2700, fire=now - 10)
    assert _fire(store, now)[0] == 1


def test_finish_wake_and_user_reminders_are_never_screened(store, tmp_path):
    now = int(time.time())
    ws = tmp_path / "ws"
    jd = _job(ws, "j", pid=os.getpid(), log_mtime=now - 5)
    _schedule(store, _detach()._done_text("j", jd, 0),
              created=now - 60, fire=now - 10)
    # A person's reminder that happens to read like a check-in still rings.
    _schedule(store, _checkin_text(ws, "j"), created=now - 2700,
              fire=now - 10, audience="user")
    n, seen = _fire(store, now)
    assert n == 2 and len(seen) == 2


# --- coalescing ---------------------------------------------------------------
def test_one_tasks_due_wakes_share_one_delivery(store, tmp_path):
    now = int(time.time())
    ws = tmp_path / "ws"
    jd = _job(ws, "a", pid=_dead_pid(), log_mtime=now - 5)
    done = _detach()._done_text("b", jd, 0)
    ids = [_schedule(store, _checkin_text(ws, "a"), created=now - 2700, fire=now - 30),
           _schedule(store, done, created=now - 60, fire=now - 20)]
    other = _schedule(store, "Check: other task", created=now - 600,
                      fire=now - 10, task=TASK + 1)
    n, seen = _fire(store, now)
    assert n == 3
    assert len(seen) == 2  # one turn for TASK, one for the other task
    merged = next(r for r in seen if r["task_number"] == TASK)
    assert "Check-in on detached job 'a'" in merged["text"]
    assert done in merged["text"]
    assert sorted(merged["coalesced_ids"]) == sorted(ids)
    assert all(store.get_reminder(i)["status"] == "done" for i in ids + [other])


def test_a_failed_group_delivery_leaves_every_row_pending(store, tmp_path):
    now = int(time.time())
    ids = [_schedule(store, f"Check {i}", created=now - 600, fire=now - 10 + i)
           for i in range(3)]
    assert _fire(store, now, outcome=False)[0] == 0
    assert all(store.get_reminder(i)["status"] == "pending" for i in ids)
    assert _fire(store, now + 90)[0] == 3


def test_pull_forward_takes_only_check_ins_that_need_a_look(store, tmp_path):
    now = int(time.time())
    ws = tmp_path / "ws"
    _job(ws, "stuck", pid=_dead_pid(), log_mtime=now - 5)
    _job(ws, "busy", pid=os.getpid(), log_mtime=now - 5)
    jd = ws / ".echo-jobs" / "stuck"
    due = _schedule(store, _detach()._done_text("x", jd, 0),
                    created=now - 60, fire=now - 5)
    stuck = _schedule(store, _checkin_text(ws, "stuck"),
                      created=now - 600, fire=now + 600)
    busy = _schedule(store, _checkin_text(ws, "busy"),
                     created=now - 600, fire=now + 600)
    start = _schedule(store, _detach()._startcheck_text("new", jd, ["x"]),
                      created=now - 60, fire=now + 120)
    n, seen = _fire(store, now, window=1200)
    assert n == 2 and len(seen) == 1
    assert sorted(seen[0]["coalesced_ids"]) == sorted([due, stuck])
    # A healthy job's check-in and a start check keep their own slots.
    assert store.get_reminder(busy)["next_at"] == now + 600
    assert store.get_reminder(start)["status"] == "pending"


def test_nothing_is_pulled_without_a_due_wake(store, tmp_path):
    now = int(time.time())
    rid = _schedule(store, "Check soon", created=now - 60, fire=now + 300)
    assert _fire(store, now, window=1200) == (0, [])
    assert store.get_reminder(rid)["status"] == "pending"


def test_user_reminders_are_never_grouped(store):
    now = int(time.time())
    for t in ("water the plants", "book the room"):
        _schedule(store, t, created=now - 600, fire=now - 10, audience="user")
    n, seen = _fire(store, now)
    assert n == 2 and len(seen) == 2


# --- storage dedupe -----------------------------------------------------------
def test_identical_pending_agent_wakes_are_stored_once(store):
    now = int(time.time())
    a = _schedule(store, "Check X", created=now, fire=now + 600)
    b = _schedule(store, "Check X", created=now, fire=now + 900)
    c = _schedule(store, "Check X", created=now, fire=now + 900, task=TASK + 1)
    u1 = _schedule(store, "Check X", created=now, fire=now + 600, audience="user")
    u2 = _schedule(store, "Check X", created=now, fire=now + 600, audience="user")
    assert a == b
    assert len({a, c, u1, u2}) == 4
    # Once it has fired, a new identical wake is a new row.
    store.complete_reminder(a, fired_at=now)
    assert _schedule(store, "Check X", created=now, fire=now + 600) != a


def test_a_job_under_another_account_still_wakes(store, tmp_path, monkeypatch):
    """Its runner cannot renew its own turn token; the model's `rearm` is
    what keeps its finish-wake alive past 6h, so it must keep waking."""
    now = int(time.time())
    ws = tmp_path / "ws"
    _job(ws, "j", pid=os.getpid(), log_mtime=now - 5)
    monkeypatch.setattr(agent_wake.os, "geteuid", lambda: os.getuid() + 1)
    _schedule(store, _checkin_text(ws, "j"), created=now - 2700, fire=now - 10)
    assert _fire(store, now)[0] == 1


def test_identical_texts_in_one_group_are_said_once():
    now = int(time.time())
    rows = [{"id": i, "user_email": USER, "task_number": TASK, "text": "Check Y",
             "next_at": now - 10, "tz": reminders.DEFAULT_TZ, "repeat_rule": None,
             "audience": "agent"} for i in (1, 2)]
    seen: list = []

    class _Base:
        def complete_reminder(self, rid, fired_at):
            seen.append(("done", rid))

    n = reminders.fire_due(_Base(), lambda r: seen.append(r) or True, now=now,
                           due=rows, screen=lambda r: None)
    assert n == 2
    assert seen[0]["text"] == "Check Y"
    assert ("done", 1) in seen and ("done", 2) in seen
