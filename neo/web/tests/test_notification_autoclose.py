"""Things that close stop ringing.

When a promotion card ships healthily, is approved or is unblocked, or the
underlying condition of a notification is resolved, the notification is marked
read automatically, and read ones leave the notification lists.

Pins: a selfmod card closes on approval, on a ship under ANY branch (its sha
reached the deploy branch), and when a newer card for the same branch
replaces it; thread-less blockers (auth outage, auto-ship refusal) close when
their condition clears; every closed row is read; the default list is
unread-only; mark-read closes informational rows at once.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from neo.core import notify_user as nu  # noqa: E402
from neo.core.storage import Store  # noqa: E402

OWNER = "boss@example.com"
BASE = "https://neo.example.com"
NOW = 1_790_000_000
BRANCH = "selfmod/x-2026-12-04"
SHA = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"


@pytest.fixture(autouse=True)
def _no_git(monkeypatch):
    """Default: nothing is on the deploy branch. Tests that need the real
    git check undo this."""
    monkeypatch.setattr(nu, "_sha_on_deploy", lambda sha: False)


def _store() -> Store:
    s = Store(Path(tempfile.mktemp(suffix=".db")))
    with s._conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS selfmod_promotions ("
                  " id INTEGER PRIMARY KEY AUTOINCREMENT, branch TEXT NOT NULL,"
                  " sha TEXT NOT NULL, approver TEXT NOT NULL, status TEXT NOT NULL,"
                  " detail TEXT, prev_deploy_sha TEXT, created_at INTEGER NOT NULL,"
                  " decided_at INTEGER)")
    return s


def _ledger(s, status, *, at, branch=BRANCH, sha=SHA, decided=None):
    with s._conn() as c:
        c.execute("INSERT INTO selfmod_promotions (branch, sha, approver, status,"
                  " created_at, decided_at) VALUES (?,?,?,?,?,?)",
                  (branch, sha, OWNER, status, at, decided))


def _task(s, n="a") -> int:
    tn, _ = s.get_or_create_task(
        thread_ts=f"t-{n}", session_uuid=f"s-{n}", conversation_id=f"c-{n}",
        local_task_id=f"l-{n}", user_message="hi", now=NOW, owner_email=OWNER)
    return int(tn)


def _selfmod_card(s, tn, draft_id="selfmod--x", *, sha=SHA, branch=BRANCH, at=NOW):
    card = {"type": "selfmod", "branch": branch, "sha": sha, "title": "Fix it"}
    s.append_vulcan_message(task_number=tn, author="echo", source="vulcan",
                            kind="draft", body="", draft_id=draft_id,
                            draft_meta_json=json.dumps(card), now=at)
    nu.notify_approval(s, to_email=OWNER, task_number=tn, task_title="T",
                       card_type="selfmod", base_url=BASE, card_id=draft_id,
                       card=card)


def _open(s):
    return s.list_notifications(OWNER, state="open")


def _closed_reasons(s):
    return [r["resolved_reason"] for r in s.list_notifications(OWNER, state="closed")]


# --- gap 1: selfmod approval cards ---------------------------------------

def test_selfmod_card_closes_when_approval_is_recorded():
    s = _store()
    _selfmod_card(s, _task(s))
    _ledger(s, "asked", at=NOW + 1)
    nu.reconcile_open(s, OWNER, now=NOW + 2)
    assert len(_open(s)) == 1, "an 'asked' row is not an answer"
    _ledger(s, "approved", at=NOW + 3)
    nu.reconcile_open(s, OWNER, now=NOW + 4)
    assert _open(s) == []
    assert _closed_reasons(s) == ["approved"]


def test_old_approval_for_another_sha_does_not_close_a_new_card():
    s = _store()
    _ledger(s, "approved", at=NOW - 100, sha="ffffffffffffffff")
    _selfmod_card(s, _task(s))
    nu.reconcile_open(s, OWNER, now=NOW + 1)
    assert len(_open(s)) == 1


def test_approval_carried_on_then_promoted_still_closes():
    # The approval row for this sha was settled 'superseded' (carried to the
    # catch-up merge sha) — the human still answered this card.
    s = _store()
    _ledger(s, "superseded", at=NOW - 50, sha=SHA)
    _selfmod_card(s, _task(s))
    nu.reconcile_open(s, OWNER, now=NOW + 1)
    assert _open(s) == [] and _closed_reasons(s) == ["approved"]


def test_decision_after_the_card_closes_it_even_for_another_sha():
    # A card that names no sha, and one whose approval was carried to the
    # catch-up merge commit: the latest decided row AFTER the card answers it.
    s = _store()
    _selfmod_card(s, _task(s), "selfmod--nosha", sha="")
    _ledger(s, "refused", at=NOW - 5, sha="")
    nu.reconcile_open(s, OWNER, now=NOW + 1)
    assert len(_open(s)) == 1, "a refusal from BEFORE the card is not an answer"
    _ledger(s, "approved", at=NOW + 2, sha="9999999999999999")
    nu.reconcile_open(s, OWNER, now=NOW + 3)
    assert _open(s) == [] and _closed_reasons(s) == ["approved"]
    s2 = _store()
    _selfmod_card(s2, _task(s2), "selfmod--rb", sha="")
    _ledger(s2, "rolled_back", at=NOW + 2, sha="8888888888888888")
    nu.reconcile_open(s2, OWNER, now=NOW + 3)
    assert _closed_reasons(s2) == ["rolled_back"]


def test_promoted_after_a_stray_recheck_row_still_closes_as_shipped():
    s = _store()
    _selfmod_card(s, _task(s))
    _ledger(s, "promoted", at=NOW + 1, sha="0123456789abcdef")
    _ledger(s, "superseded", at=NOW + 2, sha="0123456789abcdef")
    nu.reconcile_open(s, OWNER, now=NOW + 3)
    assert _closed_reasons(s) == ["shipped"]


def test_shipped_under_another_branch_closes_via_deploy_ancestry(monkeypatch):
    s = _store()
    _selfmod_card(s, _task(s))
    nu.reconcile_open(s, OWNER, now=NOW + 1)
    assert len(_open(s)) == 1
    monkeypatch.setattr(nu, "_sha_on_deploy", lambda sha: sha == SHA)
    nu.reconcile_open(s, OWNER, now=NOW + 2)
    assert _closed_reasons(s) == ["shipped"]


def test_newer_card_for_same_branch_supersedes_older():
    s = _store()
    tn = _task(s)
    _selfmod_card(s, tn, "selfmod--x-1", sha="1111111111111111", at=NOW)
    _selfmod_card(s, tn, "selfmod--x-2", sha="2222222222222222", at=NOW + 10)
    other = _task(s, "b")
    _selfmod_card(s, other, "selfmod--y", branch="selfmod/y-2026-12-04", at=NOW)
    nu.reconcile_open(s, OWNER, now=NOW + 20)
    refs = sorted(r["ref"] for r in _open(s))
    assert refs == ["card:selfmod--x-2", "card:selfmod--y"]
    assert _closed_reasons(s) == ["superseded"]


def test_sha_on_deploy_reads_git(tmp_path, monkeypatch):
    monkeypatch.undo()
    repo = tmp_path / "r"
    repo.mkdir()

    def g(*a):
        return subprocess.run(["git", "-C", str(repo), *a], check=True,
                              capture_output=True, text=True).stdout.strip()
    g("init", "-q", "-b", "deploy")
    g("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q",
      "--allow-empty", "-m", "one")
    shipped = g("rev-parse", "HEAD")
    g("checkout", "-q", "-b", "selfmod/z")
    g("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q",
      "--allow-empty", "-m", "two")
    pending = g("rev-parse", "HEAD")
    monkeypatch.setattr(nu, "_REPO_ROOT", repo)
    monkeypatch.setenv("NEO_DEPLOY_BRANCH", "deploy")
    nu._ON_DEPLOY_CACHE.clear()
    assert nu._sha_on_deploy(shipped) is True
    assert nu._sha_on_deploy(pending) is False
    assert nu._sha_on_deploy("not-a-sha; rm -rf /") is False


# --- gap 2: blocked rows whose condition clears ---------------------------

def test_auth_outage_closes_after_a_later_promotion():
    s = _store()
    nu.persist_inapp(s, to_email=OWNER, kind="blocked", title="re-auth",
                     ref="auth-outage")
    born = int(_open(s)[0]["created_at"])
    _ledger(s, "promoted", at=born - 10, branch="selfmod/old")
    nu.reconcile_open(s, OWNER, now=born + 1)
    assert len(_open(s)) == 1, "a promotion BEFORE the outage proves nothing"
    _ledger(s, "promoted", at=born + 5, branch="selfmod/new", decided=born + 6)
    nu.reconcile_open(s, OWNER, now=born + 7)
    assert _closed_reasons(s) == ["cleared"]


def test_autoship_refusal_closes_when_branch_ships():
    s = _store()
    tn = _task(s)
    nu.persist_inapp(s, to_email=OWNER, kind="blocked", title="Auto-ship refused",
                     task_number=tn, ref=f"selfmod-refused:{BRANCH}")
    born = int(_open(s)[0]["created_at"])
    _ledger(s, "refused", at=born + 1)
    nu.reconcile_open(s, OWNER, now=born + 2)
    assert len(_open(s)) == 1
    _ledger(s, "promoted", at=born + 3)
    nu.reconcile_open(s, OWNER, now=born + 4)
    assert _closed_reasons(s) == ["shipped"]


# --- gap 3: closed is read --------------------------------------------------

def test_every_close_marks_read():
    s = _store()
    _selfmod_card(s, _task(s))
    _ledger(s, "approved", at=NOW + 1)
    nu.reconcile_open(s, OWNER, now=NOW + 2)
    (row,) = s.list_notifications(OWNER, state="closed")
    assert row["read_at"] is not None
    assert s.count_unread_notifications(OWNER) == 0


def test_migration_backfills_read_on_closed_rows():
    path = Path(tempfile.mktemp(suffix=".db"))
    s = Store(path)
    nid = s.add_notification(user_email=OWNER, kind="mention", title="x", now=NOW)
    with s._conn() as c:
        c.execute("UPDATE notifications SET resolved_at=?, read_at=NULL "
                  "WHERE id=?", (NOW + 1, nid))
    from neo.core import storage as _storage
    _storage._reset_schema_memo()  # the backfill runs once per process per file
    s2 = Store(path)
    (row,) = s2.list_notifications(OWNER, state="closed")
    assert row["read_at"] == NOW + 1


# --- gap 4: read rows leave the lists ---------------------------------------

def test_unread_list_drops_read_rows():
    s = _store()
    a = s.add_notification(user_email=OWNER, kind="approval", title="a",
                           now=NOW, ref="card:a", task_number=1)
    s.add_notification(user_email=OWNER, kind="approval", title="b",
                       now=NOW + 1, ref="card:b", task_number=1)
    s.mark_notifications_read(OWNER, ids=[a], now=NOW + 2)
    assert [r["title"] for r in s.list_notifications(OWNER, state="unread")] == ["b"]
    assert len(s.list_notifications(OWNER, state="open")) == 2
    assert len(s.list_notifications(OWNER)) == 2


def test_close_seen_closes_informational_rows_only():
    s = _store()
    m = s.add_notification(user_email=OWNER, kind="mention", title="m", now=NOW)
    r = s.add_notification(user_email=OWNER, kind="reminder", title="r", now=NOW,
                           ref="reminder:1")
    b = s.add_notification(user_email=OWNER, kind="blocked", title="b", now=NOW,
                           ref="auth-outage")
    ap = s.add_notification(user_email=OWNER, kind="approval", title="ap",
                            now=NOW, ref="card:z", task_number=1)
    s.mark_notifications_read(OWNER, ids=[m, b, ap], now=NOW + 1)
    assert nu.close_seen(s, OWNER, ids=[m, b, ap], now=NOW + 1) == 2
    open_ids = {x["id"] for x in _open(s)}
    assert open_ids == {r, ap}, "an unread reminder and an approval stay open"


def test_api_default_is_unread_and_mark_read_closes(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from neo.web.routes import api as api_mod

    s = _store()
    m = s.add_notification(user_email=OWNER, kind="mention", title="m", now=NOW)
    ap = s.add_notification(user_email=OWNER, kind="approval", title="ap",
                            now=NOW, ref="card:z", task_number=None)
    monkeypatch.setattr(api_mod, "_user_from_session",
                        lambda request: {"email": OWNER})
    monkeypatch.setattr(nu, "reconcile_open", lambda *a, **k: 0)
    app = FastAPI()
    app.state.store = s
    app.include_router(api_mod.router)
    c = TestClient(app)
    assert {r["id"] for r in c.get("/api/notifications").json()["notifications"]} == {m, ap}
    res = c.post("/api/notifications/read", json={"ids": [m, ap]}).json()
    assert res["closed"] == 1
    assert c.get("/api/notifications").json()["notifications"] == []
    allrows = c.get("/api/notifications?state=all").json()["notifications"]
    assert {r["id"] for r in allrows} == {m, ap}
    closed = c.get("/api/notifications?state=closed").json()["notifications"]
    assert [r["id"] for r in closed] == [m]
