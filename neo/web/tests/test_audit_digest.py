"""Lane 9: the daily turn_audit digest for super admins.

Mutation checks: widen super_admins to every role and the member-exclusion
test fails; drop the `since` filter in list_turn_audit and the window test
fails; drop the status filter in promotion_refusals and the refusal test
fails; break the stable task key and the reuse test fails; drop the
"all quiet" branch and the quiet test fails.
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tools"))

import audit_digest as ad  # noqa: E402
from neo.domain import scheduled_jobs as sj  # noqa: E402
from neo.core.storage import Store  # noqa: E402

NOW = 1_800_000_000


def _store() -> tuple[Store, Path]:
    db = Path(tempfile.mktemp(suffix=".db"))
    return Store(db), db


def _admin_and_member(store: Store) -> None:
    # The store auto-seeds a primary user; demote it so the digest list is
    # provably role-driven, not primary-user-driven.
    for u in store.list_users():
        store.set_user_role(u["email"], "member")
    store.upsert_user("boss@example.com", name="Boss", now=NOW)
    store.set_user_role("boss@example.com", "super_admin")
    store.upsert_user("legacy@example.com", name="Legacy", now=NOW)
    store.set_user_role("legacy@example.com", "owner")
    store.upsert_user("member@example.com", name="Member", now=NOW)
    store.set_user_role("member@example.com", "member")


# --- window + grouping -------------------------------------------------------

def test_list_turn_audit_since_filters_old_rows():
    store, _ = _store()
    store.log_turn_audit("turn_user_refused", requester="a@x.com", now=NOW - 90000)
    store.log_turn_audit("turn_token_missing", requester="b@x.com", now=NOW - 100)
    rows = store.list_turn_audit(limit=100, since=NOW - 86400)
    assert [r["event"] for r in rows] == ["turn_token_missing"]
    # And without `since` both are still there (backwards compatible).
    assert len(store.list_turn_audit(limit=100)) == 2


def test_all_quiet_is_a_single_line():
    body, quiet = ad.build_digest([], [], since=NOW - 86400, now=NOW)
    assert quiet is True
    assert len(body.splitlines()) == 1
    assert "all quiet" in body


def test_digest_groups_by_event_with_counts_and_refusals():
    rows = [
        {"event": "turn_token_missing", "requester": "m@x.com", "task_number": 7, "detail": "no header"},
        {"event": "turn_token_missing", "requester": "m@x.com", "task_number": 8, "detail": ""},
        {"event": "selfdrive_claim_blocked", "requester": "n@x.com", "task_number": 9,
         "detail": "rewrote first-person action claim(s) to a request: tapped"},
    ]
    refusals = [{"branch": "selfmod/x", "sha": "abcdef1234567890", "approver": None,
                 "detail": "no approval on record", "created_at": NOW - 100}]
    body, quiet = ad.build_digest(rows, refusals, since=NOW - 86400, now=NOW)
    assert quiet is False
    assert "**turn_token_missing** × 2" in body
    assert "**selfdrive_claim_blocked** × 1" in body
    assert "selfmod/x @ abcdef123456" in body
    assert "no approval on record" in body
    # Most frequent event first.
    assert body.index("turn_token_missing") < body.index("selfdrive_claim_blocked")


# --- promotion refusals ------------------------------------------------------

def _seed_promotions(db: Path) -> None:
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE IF NOT EXISTS selfmod_promotions ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, branch TEXT NOT NULL,"
        " sha TEXT NOT NULL, approver TEXT, status TEXT NOT NULL,"
        " detail TEXT, prev_deploy_sha TEXT,"
        " created_at INTEGER NOT NULL, decided_at INTEGER)")
    rows = [
        ("selfmod/in-window", "a" * 12, None, "refused", "gate said no", NOW - 100),
        ("selfmod/too-old", "b" * 12, None, "refused", "ancient", NOW - 90000),
        ("selfmod/shipped", "c" * 12, "alex@example.com", "promoted", "", NOW - 100),
    ]
    conn.executemany(
        "INSERT INTO selfmod_promotions (branch, sha, approver, status, detail, created_at)"
        " VALUES (?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()


def test_promotion_refusals_filters_status_and_window():
    store, db = _store()
    _seed_promotions(db)
    got = ad.promotion_refusals(db, NOW - 86400)
    assert [r["branch"] for r in got] == ["selfmod/in-window"]


def test_promotion_refusals_missing_table_is_empty_not_an_error():
    _, db = _store()
    Store(db)  # creates the db file without the promotions table
    assert ad.promotion_refusals(db, 0) == []


# --- delivery ----------------------------------------------------------------

def test_delivers_to_super_admins_only_in_a_dedicated_reused_task():
    store, _ = _store()
    _admin_and_member(store)
    first = ad.deliver(store, "digest body one", now=NOW)
    assert sorted(e for e, _ in first) == ["boss@example.com", "legacy@example.com"]
    # Members never get a copy.
    assert "member@example.com" not in {e for e, _ in first}
    # Day two reuses the SAME dedicated task per admin — no task-per-day pile.
    second = ad.deliver(store, "digest body two", now=NOW + 86400)
    assert dict(first) == dict(second)
    tn = dict(first)["boss@example.com"]
    task = store.get_task(tn)
    assert (task.get("owner_email") or task.get("owner") or "").lower() == "boss@example.com"
    bodies = [m.get("body") or "" for m in store.list_vulcan_messages(tn)]
    assert any("digest body one" in b for b in bodies)
    assert any("digest body two" in b for b in bodies)


def test_delivery_does_not_ring_the_bell():
    """The bell is for things waiting on you; a daily digest is
    a record, so it posts to its task and stays out of the badge."""
    store, _ = _store()
    _admin_and_member(store)
    ad.deliver(store, "ding", now=NOW, admins=["boss@example.com"])
    assert store.list_notifications("boss@example.com") == []


def test_run_end_to_end_quiet_and_dry_run():
    store, db = _store()
    _admin_and_member(store)
    res = ad.run(store, now=NOW, db_path=db, dry_run=True)
    assert res["quiet"] is True and res["delivered"] == []
    # Nothing was posted anywhere on a dry run.
    assert store.list_notifications("boss@example.com") == []
    # A real run posts even when quiet — a silent day is still a heartbeat.
    res2 = ad.run(store, now=NOW, db_path=db)
    assert res2["quiet"] is True and len(res2["delivered"]) == 2


def test_run_includes_only_last_24h_rows():
    store, db = _store()
    _admin_and_member(store)
    store.log_turn_audit("turn_user_refused", requester="m@x.com", now=NOW - 90000)
    store.log_turn_audit("turn_env_scrubbed", requester="m@x.com", task_number=3, now=NOW - 60)
    res = ad.run(store, now=NOW, db_path=db, dry_run=True)
    assert res["rows"] == 1
    assert "turn_env_scrubbed" in res["body"]
    assert "turn_user_refused" not in res["body"]


# --- the scheduled-job row ---------------------------------------------------

def test_seed_job_is_daily_morning_pacific():
    job = next(j for j in sj.SEED_JOBS if j["slug"] == "audit_digest")
    assert job["every_secs"] == 86400
    assert job["argv"][-1] == "tools/audit_digest.py"
    assert (ROOT / "tools" / "audit_digest.py").exists()
    from datetime import datetime
    from zoneinfo import ZoneInfo
    pt = lambda h: datetime(2026, 11, 3, h, 30, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp()  # noqa: E731
    assert sj.in_window(job, pt(7))
    assert not sj.in_window(job, pt(0))
    assert not sj.in_window(job, pt(13))
