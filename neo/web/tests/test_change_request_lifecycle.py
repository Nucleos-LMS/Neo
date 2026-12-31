"""A build request's status has to be TRUE, and its row has to open a thread.

A list of build requests is useless if it cannot be trusted: rows can say
"being built" when the work has already shipped, when the branch was retired,
or when it is pushed and green and only waiting on the approval tap with
nothing anywhere saying so.

The cause was that ``change_requests.status`` only ever reached a terminal
value if the build turn remembered to call ``update_change_request`` on its way
out — an instruction in a prompt. So the stage is no longer self-reported: it
is derived from the promotion ledger, which cannot forget.

Every row also resolves a thread — the one the work happened in, or the
conversation it was asked in — so no row is a dead click.
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import storage  # noqa: E402

from neo.web.routes import selfmod  # noqa: E402

ALEX = "alex@example.com"
NOW = 1_791_000_000


@pytest.fixture()
def store(tmp_path):
    st = storage.Store(tmp_path / "state.db")
    with st._conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS selfmod_promotions ("
                  " id INTEGER PRIMARY KEY AUTOINCREMENT, branch TEXT NOT NULL,"
                  " sha TEXT NOT NULL, approver TEXT NOT NULL, status TEXT NOT NULL,"
                  " detail TEXT, prev_deploy_sha TEXT, created_at INTEGER NOT NULL,"
                  " decided_at INTEGER)")
        c.execute("CREATE TABLE IF NOT EXISTS selfmod_branch_tasks ("
                  " branch TEXT PRIMARY KEY, task_number INTEGER NOT NULL,"
                  " created_at INTEGER NOT NULL)")
    return st


def _request(store, rid, *, thread_ts, status="building", result=None,
             summary="a change", created_at=NOW):
    store.create_change_request(
        request_id=rid, requester_id=ALEX, channel_id=None,
        thread_ts=thread_ts, summary=summary, details="", now=created_at)
    if status != "filed" or result:
        store.update_change_request(rid, status=status, result=result)


def _task(store, number, thread_ts, *, started_at=NOW):
    with store._conn() as c:
        c.execute(
            "INSERT INTO tasks (task_number, thread_ts, session_uuid,"
            " user_message, status, started_at, last_active_at, task_kind)"
            " VALUES (?,?,?,?,'done',?,?,'dm_claude')",
            (number, thread_ts, f"uuid-{number}", "hi", started_at, started_at))


def _card(store, task_number, branch, *, at=NOW):
    with store._conn() as c:
        c.execute(
            "INSERT INTO vulcan_thread_messages (task_number, author, source,"
            " kind, body, draft_id, draft_meta_json, created_at)"
            " VALUES (?,'echo','web','message','', ?, ?, ?)",
            (task_number, "selfmod--" + branch[len("selfmod/"):],
             '{"type": "selfmod", "branch": "%s"}' % branch, at))


def _promotion(store, branch, status, *, at=NOW):
    with store._conn() as c:
        c.execute(
            "INSERT INTO selfmod_promotions (branch, sha, approver, status,"
            " created_at) VALUES (?,'deadbee',?,?,?)", (branch, ALEX, status, at))


def _settle(store, monkeypatch, *, live=()):
    monkeypatch.setattr(selfmod, "_live_selfmod_branches", lambda: set(live))
    rows = sorted(store.list_change_requests(),
                  key=lambda r: r.get("created_at") or 0, reverse=True)
    return {r["request_id"]: r for r in selfmod._settle(store, rows)}


# --------------------------------------------------------------------------- #
# The stage is read off the ledger, not off what a turn remembered to write
# --------------------------------------------------------------------------- #

def test_a_promoted_branch_settles_its_request_to_done(store, monkeypatch):
    _request(store, "r1", thread_ts="web-abc",
             result="built on selfmod/example-2026-01-01 in task #10")
    _promotion(store, "selfmod/example-2026-01-01", "promoted")

    out = _settle(store, monkeypatch)["r1"]

    assert out["stage"] == "done"
    # ...and persisted, so Slack, email and the next read agree with the UI.
    assert store.list_change_requests()[0]["status"] == "done"


def test_a_retired_branch_settles_its_request_to_declined(store, monkeypatch):
    _request(store, "r1", thread_ts="web-abc",
             result="built on selfmod/tracker-2026-10-02 in task #10")
    _promotion(store, "selfmod/tracker-2026-10-02", "retired")

    assert _settle(store, monkeypatch)["r1"]["stage"] == "declined"


def test_superseded_then_promoted_still_reads_as_shipped(store, monkeypatch):
    """'superseded' means a newer approval replaced this one, not a rollback."""
    _request(store, "r1", thread_ts="web-abc",
             result="selfmod/example-fix-2026-01-01 pushed")
    _promotion(store, "selfmod/example-fix-2026-01-01", "superseded", at=NOW)
    _promotion(store, "selfmod/example-fix-2026-01-01", "promoted", at=NOW + 60)

    assert _settle(store, monkeypatch)["r1"]["stage"] == "done"


def test_a_pushed_branch_with_no_ledger_row_is_waiting_on_the_approver(
        store, monkeypatch):
    """The shape that otherwise sits unnoticed: built,
    pushed, every gate green, and nobody ever asked for the tap."""
    _request(store, "r1", thread_ts="web-abc",
             result="building in task #10 (approved by alex@example.com)")
    _task(store, 10, "web-build")
    _card(store, 10, "selfmod/triage-isolation-2026-10-02")

    out = _settle(store, monkeypatch,
                  live=["selfmod/triage-isolation-2026-10-02"])["r1"]

    assert out["stage"] == "awaiting_approval"
    assert out["branch"] == "selfmod/triage-isolation-2026-10-02"
    # Not a terminal state, so nothing is written to the row.
    assert store.list_change_requests()[0]["status"] == "building"


def test_a_branch_that_no_longer_exists_is_not_called_waiting(store, monkeypatch):
    _request(store, "r1", thread_ts="web-abc", result="building in task #10")
    _task(store, 10, "web-build")
    _card(store, 10, "selfmod/gone-2026-09-01")

    assert _settle(store, monkeypatch, live=[])["r1"]["stage"] == "building"


def test_git_unreadable_leaves_the_row_alone(store, monkeypatch):
    """Fail closed: when we cannot list branches we do not invent a stage."""
    _request(store, "r1", thread_ts="web-abc", result="building in task #10")
    _task(store, 10, "web-build")
    _card(store, 10, "selfmod/unknown-2026-10-02")
    monkeypatch.setattr(selfmod, "_live_selfmod_branches", lambda: None)

    rows = sorted(store.list_change_requests(), key=lambda r: r["created_at"])
    assert selfmod._settle(store, rows)[0]["stage"] == "building"


def test_two_branches_in_one_task_resolve_to_neither(store, monkeypatch):
    """A batch night cuts several branches from one thread. Guessing which one
    a request meant would mark the wrong piece of work shipped."""
    _request(store, "r1", thread_ts="web-abc", result="building in task #10")
    _task(store, 10, "web-build")
    _card(store, 10, "selfmod/one-2026-10-02")
    _card(store, 10, "selfmod/two-2026-10-02")
    _promotion(store, "selfmod/one-2026-10-02", "promoted")

    out = _settle(store, monkeypatch, live=["selfmod/two-2026-10-02"])["r1"]
    assert out["branch"] is None
    assert out["stage"] == "building"


def test_a_closed_row_does_not_inherit_the_sweeps_branch(store, monkeypatch):
    """Eleven declined rows all cite the sweep that closed them,
    and that thread happens to hold one unrelated approval card. Hopping
    through it would stamp that branch onto all eleven."""
    _request(store, "r1", thread_ts="web-abc", status="declined",
             result="declined by alex@example.com via Neo task #2996: duplicate")
    _task(store, 2996, "web-sweep")
    _card(store, 2996, "selfmod/something-else-2026-09-30")

    out = _settle(store, monkeypatch)["r1"]
    assert out["branch"] is None
    assert out["stage"] == "declined"


def test_settling_records_the_branch_on_the_row(store, monkeypatch):
    """Once closed, the task hop is off — so the branch has to be written down
    or the row forgets which one carried it."""
    _request(store, "r1", thread_ts="web-abc", result="building in task #10")
    _task(store, 10, "web-build")
    _card(store, 10, "selfmod/example-2026-01-01")
    _promotion(store, "selfmod/example-2026-01-01", "promoted")

    first = _settle(store, monkeypatch)["r1"]
    assert first["stage"] == "done"
    assert "selfmod/example-2026-01-01" in (first["result"] or "")
    # A second read derives the same answer from what the first one wrote.
    again = _settle(store, monkeypatch)["r1"]
    assert again["stage"] == "done"
    assert again["branch"] == "selfmod/example-2026-01-01"


# --------------------------------------------------------------------------- #
# One click opens a thread — every row, no exceptions
# --------------------------------------------------------------------------- #

def test_every_row_resolves_a_thread_to_open(store, monkeypatch):
    _request(store, "filed", thread_ts="web-asked", status="filed")
    _request(store, "built", thread_ts="web-asked2", result="building in task #10")
    _task(store, 7, "web-asked")
    _task(store, 8, "web-asked2")
    _task(store, 10, "web-build")
    _card(store, 10, "selfmod/live-2026-10-02")

    out = _settle(store, monkeypatch, live=["selfmod/live-2026-10-02"])

    # A request with no build thread yet still opens where it was asked.
    assert out["filed"]["origin_task"] == 7
    assert out["built"]["origin_task"] == 8
    assert out["built"]["task_number"] == 10


def test_a_workspace_prefixed_thread_still_finds_its_task(store, monkeypatch):
    """Workspace-shaped ids carry a ``thread-`` prefix the tasks table does not."""
    _request(store, "r1", thread_ts="thread-web-000000a3", status="filed")
    _task(store, 2785, "web-000000a3")

    assert _settle(store, monkeypatch)["r1"]["origin_task"] == 2785


def test_the_thread_open_when_it_was_filed_wins(store, monkeypatch):
    _request(store, "r1", thread_ts="web-long", status="filed", created_at=NOW)
    _task(store, 1, "web-long", started_at=NOW - 500)
    _task(store, 2, "web-long", started_at=NOW - 100)
    _task(store, 3, "web-long", started_at=NOW + 900)   # after the ask

    assert _settle(store, monkeypatch)["r1"]["origin_task"] == 2


def test_the_row_opens_the_thread_that_built_it_not_the_one_that_closed_it(
        store, monkeypatch):
    """``result`` names whatever task last touched the row. For a shipped row
    that is often the sweep that closed it, which tells you nothing."""
    _request(store, "r1", thread_ts="web-asked", status="done",
             result="shipped in selfmod/appearance-2026-09-29 — "
                    "row closed by Neo task #2996")
    _task(store, 2996, "web-sweep")
    _card(store, 2991, "selfmod/appearance-2026-09-29")

    out = _settle(store, monkeypatch)["r1"]
    assert out["task_number"] == 2991


def test_the_first_card_wins_over_a_later_batch_review(store, monkeypatch):
    """A batch review re-posts the same approval card into its own thread. The
    build thread is the first one that carried it."""
    _request(store, "r1", thread_ts="web-asked", result="building in task #3052")
    _task(store, 3052, "web-build")
    _card(store, 3052, "selfmod/home-v2-phase3-2026-10-02", at=NOW)
    _card(store, 3044, "selfmod/home-v2-phase3-2026-10-02", at=NOW + 3600)

    out = _settle(store, monkeypatch,
                  live=["selfmod/home-v2-phase3-2026-10-02"])["r1"]
    assert out["task_number"] == 3052


def test_derived_fields_reach_the_client(store, monkeypatch):
    _request(store, "r1", thread_ts="web-asked", status="filed")
    _task(store, 7, "web-asked")
    row = _settle(store, monkeypatch)["r1"]

    view = selfmod._cr_view(row)
    assert view["origin_task"] == 7
    assert "stage" in view and "branch" in view and "task_number" in view
