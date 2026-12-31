"""The stale-pending sweep must never produce a silent blank "done".

A meeting-prep run was killed mid-flight by a worker
restart. reconcile_active's stale sweep — which exists to unstick tasks whose
run died (crash/deploy) — correctly flipped it to done, but the run had never
delivered a single renderable message, and progress rows are hidden from the
client. Result: a thread whose header says "done" over a completely empty
page, with nothing to tap and no way to know anything was ever attempted.

Rule pinned here: closing a stale task that has ZERO non-progress messages
must leave one honest, visible row ("interrupted … reply and I'll pick it
back up"), so a done thread can never render blank. A stale task that DID
deliver something is closed without any extra row — its output speaks.
"""
from __future__ import annotations

import sqlite3
import sys
import time
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
for _p in (str(_REPO),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from neo.core.storage import Store  # noqa: E402


@pytest.fixture()
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "rec.db"))
    return Store(tmp_path / "rec.db")


def _seed_stale_pending(store, n, *, with_output: bool):
    old = int(time.time()) - 3600  # idle > 900s
    with store._conn() as c:
        c.execute(
            "INSERT INTO tasks (task_number, thread_ts, session_uuid,"
            " user_message, summary, status, started_at, last_active_at,"
            " task_kind) VALUES (?, ?, ?, ?, ?, 'pending', ?, ?, 'dm_claude')",
            (n, f"thr-{n}", f"sess-{n}", "prep", "prep", old, old),
        )
    store.append_vulcan_message(
        task_number=n, author="echo", source="vulcan", kind="progress",
        body="✅ Done.", now=old,
    )
    if with_output:
        store.append_vulcan_message(
            task_number=n, author="echo", source="vulcan", kind="message",
            body="the actual brief", now=old,
        )


def _renderable(store, n):
    with store._conn() as c:
        return [r[0] for r in c.execute(
            "SELECT body FROM vulcan_thread_messages "
            "WHERE task_number = ? AND kind != 'progress'", (n,))]


def _run_sweep(store, monkeypatch):
    import neo.web.reconcile as rec
    # Isolate the stale sweep: no slack token work, no live-worker probes.
    monkeypatch.setattr(rec, "_ensure_slack_token", lambda: None)
    import neo.web.routes.tasks as vt
    monkeypatch.setattr(vt, "_live_worker_ages", lambda tn: [])
    monkeypatch.setattr(vt, "_run_output_is_fresh",
                        lambda task, fresh_secs=900: False)
    return rec.reconcile_active(store)


def test_blank_stale_task_gets_an_honest_note_not_a_silent_done(store, monkeypatch):
    _seed_stale_pending(store, 101, with_output=False)
    _run_sweep(store, monkeypatch)
    assert store.get_task(101)["status"] == "done"
    msgs = _renderable(store, 101)
    assert len(msgs) == 1, "a closed thread must never render EMPTY"
    assert "interrupted" in msgs[0]
    assert "pick it back up" in msgs[0]


def test_stale_task_with_real_output_closes_without_extra_noise(store, monkeypatch):
    _seed_stale_pending(store, 102, with_output=True)
    _run_sweep(store, monkeypatch)
    assert store.get_task(102)["status"] == "done"
    msgs = _renderable(store, 102)
    assert msgs == ["the actual brief"], "delivered output speaks for itself"


def test_fresh_pending_task_is_left_alone(store, monkeypatch):
    _seed_stale_pending(store, 103, with_output=False)
    with store._conn() as c:
        c.execute("UPDATE tasks SET last_active_at = ? WHERE task_number = 103",
                  (int(time.time()),))
    _run_sweep(store, monkeypatch)
    assert store.get_task(103)["status"] == "pending"
    assert _renderable(store, 103) == []


# ---------------------------------------------------------------------------
# Empty-placeholder shells: taps that never became conversations
# ---------------------------------------------------------------------------


def _seed_placeholder(store, n, *, age_secs, status="pending", msgs=0):
    old = int(time.time()) - age_secs
    with store._conn() as c:
        c.execute(
            "INSERT INTO tasks (task_number, thread_ts, session_uuid,"
            " user_message, status, started_at, last_active_at, task_kind)"
            " VALUES (?, ?, ?, 'New conversation', ?, ?, ?, 'dm_claude')",
            (n, f"web-{n}", f"s-{n}", status, old, old),
        )
    for i in range(msgs):
        store.append_vulcan_message(task_number=n, author="alex@example.com",
                                    source="vulcan", body=f"m{i}", now=old)


def test_day_old_empty_placeholder_is_swept(store, monkeypatch):
    _seed_placeholder(store, 201, age_secs=2 * 86400)
    _run_sweep(store, monkeypatch)
    assert store.get_task(201)["status"] == "deleted"


def test_fresh_or_spoken_in_placeholders_survive(store, monkeypatch):
    _seed_placeholder(store, 202, age_secs=600)                # fresh tap
    _seed_placeholder(store, 203, age_secs=2 * 86400, msgs=1)  # real thread
    _run_sweep(store, monkeypatch)
    assert store.get_task(202)["status"] != "deleted"
    assert store.get_task(203)["status"] != "deleted"
    # 203 aged + pending + stale-swept is fine — but never DELETED.
