"""Thread lifecycle: delete and archive STOP THE WORK; purge is final.

Deleting a thread has to stop its workers too, or it comes back. Deleting
used to be one UPDATE that hid the row from one list query, so everything with a clock attached to the thread —
reminders above all — went on firing and brought it straight back.

These tests pin the two halves of the fix separately, because they failed
separately: the ROW state (storage) and the STOPPING (task_lifecycle). The
ones that matter most are the clock tests and the reaper test — those are
the mechanisms that can actually resurrect a thread.
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import storage  # noqa: E402
from neo.web import task_lifecycle  # noqa: E402

ALEX = "alex@example.com"
OTHER = "teammate@example.com"


def _task(st: storage.Store, *, n: int, owner: str = ALEX,
          message: str = "a thread") -> int:
    num, _ = st.get_or_create_task(
        thread_ts=f"t-{n}", session_uuid=f"s-{n}", conversation_id=f"c-{n}",
        local_task_id=str(n), user_message=message, now=int(time.time()),
        task_kind="dm_claude", owner_email=owner,
    )
    return num


@pytest.fixture()
def st(tmp_path, monkeypatch):
    monkeypatch.setenv("ECHO_PRIMARY_USER", ALEX)
    monkeypatch.setenv("ECHO_SCOPE_ENFORCE", "warn")
    return storage.Store(tmp_path / "state.db")


# --------------------------------------------------------------------------- #
# Row state                                                                    #
# --------------------------------------------------------------------------- #

def test_soft_delete_stamps_the_bin_and_remembers_the_status(st):
    n = _task(st, n=1)
    st.update_task(n, status="done")
    assert st.soft_delete_task(n, now=1_000_000) is True
    t = st.get_task(n)
    assert t["status"] == "deleted"
    assert t["deleted_at"] == 1_000_000
    assert t["status_before"] == "done"
    assert t["archived_at"] == 0


def test_redeleting_does_not_restart_the_thirty_day_clock(st):
    """A second delete must not push the purge date out. Otherwise a thread
    that gets re-deleted (a double tap, a bulk pass over the bin) can sit in
    the bin forever and never be collected."""
    n = _task(st, n=1)
    st.soft_delete_task(n, now=1_000_000)
    st.soft_delete_task(n, now=2_000_000)
    assert st.get_task(n)["deleted_at"] == 1_000_000


def test_delete_disarms_self_driving(st):
    """The self-driving poller reads tasks.self_driving directly, so a
    deleted-but-still-armed thread would keep injecting turns into itself."""
    n = _task(st, n=1)
    with st._conn() as c:
        c.execute("UPDATE tasks SET self_driving = 2 WHERE task_number = ?", (n,))
    st.soft_delete_task(n)
    assert st.get_task(n)["self_driving"] == 0


def test_archive_hides_from_the_live_list_but_keeps_the_status(st):
    live, filed = _task(st, n=1), _task(st, n=2)
    st.update_task(filed, status="done")
    st.archive_task(filed, now=1_000_000)
    nums = [r["task_number"] for r in st.list_recent_tasks(limit=50)]
    assert live in nums and filed not in nums
    t = st.get_task(filed)
    assert t["status"] == "done"          # archive does NOT overwrite status
    assert t["archived_at"] == 1_000_000
    assert t["deleted_at"] == 0


def test_restore_puts_back_the_pre_delete_status(st):
    n = _task(st, n=1)
    st.update_task(n, status="done")
    st.soft_delete_task(n)
    assert st.restore_task(n) is True
    t = st.get_task(n)
    assert t["status"] == "done"
    assert t["deleted_at"] == 0 and t["status_before"] is None
    assert n in [r["task_number"] for r in st.list_recent_tasks(limit=50)]


def test_restore_is_a_no_op_on_a_live_thread(st):
    n = _task(st, n=1)
    assert st.restore_task(n) is False


def test_bins_list_only_their_own_members(st):
    live, arch, dele = _task(st, n=1), _task(st, n=2), _task(st, n=3)
    st.archive_task(arch)
    st.soft_delete_task(dele)
    assert [r["task_number"] for r in st.list_lifecycle_tasks("archived")] == [arch]
    assert [r["task_number"] for r in st.list_lifecycle_tasks("deleted")] == [dele]
    assert live in [r["task_number"] for r in st.list_recent_tasks(limit=50)]
    with pytest.raises(ValueError):
        st.list_lifecycle_tasks("nonsense")


# --------------------------------------------------------------------------- #
# Purge                                                                        #
# --------------------------------------------------------------------------- #

def test_purge_removes_the_task_and_its_task_keyed_rows(st):
    n, keep = _task(st, n=1), _task(st, n=2)
    now = int(time.time())
    for tn in (n, keep):
        st.append_vulcan_message(task_number=tn, author="echo", source="web",
                                 body=f"body {tn}", now=now)
        st.schedule_draft_send(tn, "d-1", now + 60, created_by=ALEX, now=now)
        st.set_live_preview(tn, f"live {tn}", started_at=now, now=now)
    removed = st.purge_task(n)
    assert removed.get("tasks") == 1
    assert removed.get("vulcan_thread_messages") == 1
    assert removed.get("live_previews") == 1
    assert st.get_task(n) is None
    assert st.get_live_preview(n) is None
    # The neighbour is untouched — purge is keyed, not a sweep.
    assert st.get_task(keep) is not None
    assert len(st.list_vulcan_messages(keep)) == 1
    assert st.get_scheduled_draft_send(keep, "d-1") is not None
    assert st.get_live_preview(keep)["body"] == f"live {keep}"


def test_purge_keeps_the_credential_audit_trail(st):
    """connection_use_log is deliberately NOT purged: an audit trail a user
    can erase with a UI button is not an audit trail."""
    assert "connection_use_log" not in storage.Store.PURGE_TABLES


def test_tasks_due_for_purge_respects_the_window(st):
    fresh, stale = _task(st, n=1), _task(st, n=2)
    now = 10_000_000
    st.soft_delete_task(fresh, now=now - 3 * 86400)
    st.soft_delete_task(stale, now=now - 31 * 86400)
    due = st.tasks_due_for_purge(now=now)
    assert due == [stale]


def test_purge_expired_hard_deletes_only_the_expired(st):
    fresh, stale = _task(st, n=1), _task(st, n=2)
    now = 10_000_000
    st.soft_delete_task(fresh, now=now - 3 * 86400)
    st.soft_delete_task(stale, now=now - 31 * 86400)
    assert task_lifecycle.purge_expired(st, now=now) == [stale]
    assert st.get_task(stale) is None
    assert st.get_task(fresh) is not None


def test_days_until_purge_counts_down_and_floors_at_zero():
    base = 1_000_000
    task = {"deleted_at": base}
    assert task_lifecycle.days_until_purge(task, now=base) == 30
    assert task_lifecycle.days_until_purge(task, now=base + 29 * 86400) == 1
    assert task_lifecycle.days_until_purge(task, now=base + 31 * 86400) == 0
    assert task_lifecycle.days_until_purge({"deleted_at": 0}) is None


@pytest.mark.parametrize("name", ["", "notes", "..", "etc"])
def test_workspace_purge_refuses_anything_that_is_not_a_workspace(tmp_path, name):
    """The rmtree in purge_task is guarded by this predicate and nothing
    else, so it is tested as the safety boundary it is."""
    p = tmp_path / name if name else tmp_path
    assert task_lifecycle._workspace_is_purgeable(Path(p)) is False
    assert task_lifecycle._workspace_is_purgeable(Path("/")) is False
    assert task_lifecycle._workspace_is_purgeable(Path("/etc")) is False
    # A repo checkout is the shape that matters: it is a real directory two
    # levels deep that is emphatically not a task workspace.
    assert task_lifecycle._workspace_is_purgeable(ROOT) is False


def test_workspace_purge_accepts_a_real_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    ws = tmp_path / "thread-t-1"
    ws.mkdir()
    assert task_lifecycle._workspace_is_purgeable(ws) is True


def test_purge_removes_the_workspace_directory(st, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    n = _task(st, n=1)
    ws = tmp_path / "thread-t-1"
    (ws / "attachments").mkdir(parents=True)
    (ws / "attachments" / "x.txt").write_text("bytes")
    report = task_lifecycle.purge_task(st, st.get_task(n), grace=0.1)
    assert report.get("workspace") == str(ws)
    assert not ws.exists()


# --------------------------------------------------------------------------- #
# Stopping the work — the half that actually answers "it keeps coming back"   #
# --------------------------------------------------------------------------- #

def test_stop_cancels_the_reminders_that_resurrect_a_thread(st, tmp_path, monkeypatch):
    """THE bug. A recurring reminder is a clock OUTSIDE the thread pointing
    INTO it, so deleting the thread never stopped it (had a 30-minute
    one and came back every half hour, delete after delete)."""
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    from neo.core import reminders  # noqa: WPS433 — test-local

    n = _task(st, n=1)
    rid = reminders.schedule(
        st, user_email=ALEX, text="sweep", when_local="2030-01-01T09:00:00",
        repeat="every:30m", task_number=n)["id"]
    other = _task(st, n=2)
    other_rid = reminders.schedule(
        st, user_email=ALEX, text="keep me", when_local="2030-01-01T09:00:00",
        task_number=other)["id"]

    report = task_lifecycle.stop_task_work(st, st.get_task(n), grace=0.1)
    assert report["clocks"].get("reminders") == 1

    with st._conn() as c:
        rows = dict(c.execute(
            "SELECT id, status FROM reminders WHERE id IN (?, ?)",
            (rid, other_rid)).fetchall())
    assert rows[rid] == "canceled"
    assert rows[other_rid] == "pending"   # the neighbour's clock still runs


def test_stop_cancels_scheduled_sends_and_disarms_self_driving(st, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    n = _task(st, n=1)
    now = int(time.time())
    st.schedule_draft_send(n, "d-1", now + 3600, created_by=ALEX, now=now)
    with st._conn() as c:
        c.execute("UPDATE tasks SET self_driving = 1 WHERE task_number = ?", (n,))

    report = task_lifecycle.stop_task_work(st, st.get_task(n), grace=0.1)
    assert report["clocks"].get("scheduled_sends") == 1
    assert st.get_task(n)["self_driving"] == 0
    with st._conn() as c:
        status = c.execute(
            "SELECT status FROM scheduled_draft_sends WHERE task_number = ?",
            (n,)).fetchone()[0]
    assert status == "canceled"


def test_process_scan_matches_the_task_number_exactly(tmp_path):
    """1884 must never match 18840 — the last-argv-token rule."""
    assert task_lifecycle._is_worker_for(
        ["python", "-m", "neo.web.neo_worker", "1884"], 1884) is True
    assert task_lifecycle._is_worker_for(
        ["python", "-m", "neo.web.neo_worker", "18840"], 1884) is False
    assert task_lifecycle._is_worker_for(
        ["python", "-m", "neo.web.session_worker", "1884"], 1884) is False
    assert task_lifecycle._is_worker_for(["python"], 1884) is False


def test_kill_stops_a_process_running_in_the_task_workspace(tmp_path):
    """Rule 2 — cwd attribution. This is what catches app runs, Playwright
    scripts and renders a turn launched from its own working directory."""
    ws = tmp_path / "thread-t-99"
    ws.mkdir()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"], cwd=str(ws))
    try:
        assert child.pid in (task_lifecycle.task_processes(99, ws) or [])
        report = task_lifecycle.kill_task_processes(99, ws, grace=3.0)
        assert child.pid in report["terminated"]
        assert child.wait(timeout=10) is not None
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_kill_never_touches_a_process_outside_the_workspace(tmp_path):
    ws = tmp_path / "thread-t-99"
    ws.mkdir()
    (tmp_path / "elsewhere").mkdir()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(5)"],
        cwd=str(tmp_path / "elsewhere"))
    try:
        assert child.pid not in (task_lifecycle.task_processes(99, ws) or [])
        task_lifecycle.kill_task_processes(99, ws, grace=0.2)
        assert child.poll() is None   # still running
    finally:
        child.kill()
        child.wait(timeout=5)


def test_scan_failure_is_not_an_empty_list(monkeypatch):
    """None means "I could not look", [] means "nothing is running". Reading
    the first as the second is how the reaper stacked workers."""
    monkeypatch.setattr(task_lifecycle.os, "listdir",
                        lambda _p: (_ for _ in ()).throw(OSError("nope")))
    assert task_lifecycle.task_processes(1) is None
    report = task_lifecycle.kill_task_processes(1, None, grace=0.0)
    assert report["scan_failed"] is True and report["terminated"] == []


def test_a_sibling_workspace_prefix_is_not_the_same_workspace(tmp_path):
    """.../thread-abc must not match .../thread-abcdef."""
    ws = tmp_path / "thread-abc"
    ws.mkdir()
    sibling = tmp_path / "thread-abcdef"
    sibling.mkdir()
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(5)"], cwd=str(sibling))
    try:
        assert child.pid not in (task_lifecycle.task_processes(99, ws) or [])
    finally:
        child.kill()
        child.wait(timeout=5)


# --------------------------------------------------------------------------- #
# Bulk + tenancy                                                               #
# --------------------------------------------------------------------------- #

def test_bulk_reports_per_task_outcomes(st, tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_BASE", str(tmp_path))
    a, b = _task(st, n=1), _task(st, n=2)
    out = task_lifecycle.bulk(st, "archive", [a, b, 9999], grace=0.1)
    assert sorted(out["ok"]) == sorted([a, b])
    assert out["failed"][9999] == "not_found"
    assert st.get_task(a)["archived_at"] > 0
    with pytest.raises(ValueError):
        task_lifecycle.bulk(st, "obliterate", [a])


def test_scoped_store_cannot_archive_or_purge_another_owners_thread(st):
    mine = _task(st, n=1, owner=OTHER)
    theirs = _task(st, n=2, owner=ALEX)
    scoped = st.for_owner(OTHER)

    assert scoped.archive_task(theirs) is False
    assert st.get_task(theirs)["archived_at"] == 0
    assert scoped.restore_task(theirs) is False
    assert scoped.purge_task(theirs) == {}
    assert st.get_task(theirs) is not None

    # …and the owner's own thread still moves normally.
    assert scoped.archive_task(mine) is True
    assert scoped.restore_task(mine) is True
    assert scoped.purge_task(mine).get("tasks") == 1


def test_scoped_bins_do_not_leak_another_owners_threads(st):
    mine = _task(st, n=1, owner=OTHER)
    theirs = _task(st, n=2, owner=ALEX)
    st.archive_task(mine)
    st.archive_task(theirs)
    scoped = st.for_owner(OTHER)
    assert [r["task_number"] for r in scoped.list_lifecycle_tasks("archived")] == [mine]


def test_purge_sweep_is_classified_system_only():
    """A cross-owner sweep must never be reachable from a per-user view."""
    assert "tasks_due_for_purge" in storage.ScopedStore.SCOPE_SYSTEM_ONLY
