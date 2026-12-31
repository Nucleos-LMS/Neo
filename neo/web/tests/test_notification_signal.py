"""The bell carries signal only.

It rings for an open card waiting for the person's approval, a reminder meant
for them (not a build or worker poll), or a long-running thread blocked on
their decision. Once the email is approved and sent, or the promotion approved,
the notification is stale and closes itself.

These pin: only signal kinds are written, one row per card, rows close on
their own when the underlying thing is done, and Neo's own check-ins never
ring.
"""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from neo.core import notify_user as nu  # noqa: E402
from neo.core.storage import Store  # noqa: E402
from neo.web import turn_meta  # noqa: E402

OWNER = "boss@example.com"
BASE = "https://neo.example.com"
NOW = 1_790_000_000


def _store() -> Store:
    return Store(Path(tempfile.mktemp(suffix=".db")))


def _task(store: Store, n: str = "a") -> int:
    tn, _ = store.get_or_create_task(
        thread_ts=f"t-{n}", session_uuid=f"s-{n}", conversation_id=f"c-{n}",
        local_task_id=f"l-{n}", user_message="hi", now=NOW, owner_email=OWNER)
    return int(tn)


def _card(store: Store, tn: int, draft_id: str, meta: dict, *, confirmed=False):
    store.append_vulcan_message(
        task_number=tn, author="echo", source="vulcan", kind="draft",
        body="", draft_id=draft_id, draft_meta_json=json.dumps(meta), now=NOW)
    if confirmed:
        with store._conn() as c:
            c.execute("UPDATE vulcan_thread_messages SET confirmed=1 "
                      "WHERE draft_id=?", (draft_id,))


def _approve(store, tn, draft_id, card):
    return nu.notify_approval(store, to_email=OWNER, task_number=tn,
                              task_title="Quarterly", card_type=card["type"],
                              base_url=BASE, card_id=draft_id, card=card)


def _open(store):
    return store.list_notifications(OWNER, state="open")


def test_retired_kinds_are_never_written():
    s = _store()
    for kind in ("reply", "audit_digest", "bot"):
        nu.persist_inapp(s, to_email=OWNER, kind=kind, title="x", body="",
                         url=BASE, task_number=None, channels=[])
    assert s.list_notifications(OWNER) == []
    assert nu.notify_reply(s, to_email=OWNER, task_number=1, task_title="t",
                           excerpt="p", base_url=BASE) is False
    assert s.list_notifications(OWNER) == []


def test_informational_cards_do_not_ring():
    s = _store()
    tn = _task(s)
    for t in ("thread", "browser", "progress", "app"):
        assert _approve(s, tn, f"{t}-1", {"type": t}) is False
    assert s.list_notifications(OWNER) == []


def test_one_row_per_card_across_reemits():
    s = _store()
    tn = _task(s)
    card = {"type": "email", "to": ["ann@example.com"], "subject": "Renewal"}
    _card(s, tn, "d1", card)
    for _ in range(5):
        _approve(s, tn, "d1", card)
    rows = _open(s)
    assert len(rows) == 1
    assert rows[0]["ref"] == "card:d1"
    assert "Renewal" in rows[0]["title"]
    assert s.count_unread_notifications(OWNER) == 1


def test_sent_email_closes_itself():
    s = _store()
    tn = _task(s)
    card = {"type": "email", "subject": "Renewal"}
    _card(s, tn, "d1", card)
    _approve(s, tn, "d1", card)
    assert nu.reconcile_open(s, OWNER, now=NOW + 10) == 0
    _card(s, tn, "d1", {**card, "sent": True})
    assert nu.reconcile_open(s, OWNER, now=NOW + 20) == 1
    assert _open(s) == []
    closed = s.list_notifications(OWNER, state="closed")
    assert closed[0]["resolved_reason"] == "sent"
    # Closed is not unread: the badge drops.
    assert s.count_unread_notifications(OWNER) == 0


def test_dismissed_and_superseded_close():
    s = _store()
    tn = _task(s)
    _card(s, tn, "a", {"type": "slack"})
    _card(s, tn, "b", {"type": "slack"})
    _approve(s, tn, "a", {"type": "slack"})
    _approve(s, tn, "b", {"type": "slack"})
    _card(s, tn, "a", {"type": "slack", "dismissed": True})
    _card(s, tn, "b", {"type": "slack", "superseded_by": "c"})
    nu.reconcile_open(s, OWNER, now=NOW + 5)
    reasons = sorted(r["resolved_reason"] for r in s.list_notifications(OWNER, state="closed"))
    assert reasons == ["dismissed", "superseded"]


def test_promoted_selfmod_closes_as_shipped():
    s = _store()
    tn = _task(s)
    card = {"type": "selfmod", "branch": "selfmod/x-2026-11-24", "title": "Fix it"}
    _card(s, tn, "selfmod--x", card)
    _approve(s, tn, "selfmod--x", card)
    with s._conn() as c:
        c.execute("CREATE TABLE IF NOT EXISTS selfmod_promotions ("
                  " id INTEGER PRIMARY KEY AUTOINCREMENT, branch TEXT NOT NULL,"
                  " sha TEXT NOT NULL, approver TEXT NOT NULL, status TEXT NOT NULL,"
                  " detail TEXT, prev_deploy_sha TEXT, created_at INTEGER NOT NULL,"
                  " decided_at INTEGER)")
        c.execute("INSERT INTO selfmod_promotions (branch, sha, approver, status,"
                  " created_at) VALUES (?,?,?,?,?)",
                  ("selfmod/x-2026-11-24", "abc", OWNER, "asked", NOW))
    nu.reconcile_open(s, OWNER, now=NOW + 5)
    assert len(_open(s)) == 1, "an 'asked' row is not a ship"
    with s._conn() as c:
        c.execute("INSERT INTO selfmod_promotions (branch, sha, approver, status,"
                  " created_at) VALUES (?,?,?,?,?)",
                  ("selfmod/x-2026-11-24", "abc", OWNER, "promoted", NOW + 6))
    nu.reconcile_open(s, OWNER, now=NOW + 7)
    assert _open(s) == []
    assert s.list_notifications(OWNER, state="closed")[0]["resolved_reason"] == "shipped"


def test_unresolvable_approval_goes_stale_and_legacy_rows_clear():
    s = _store()
    tn = _task(s)
    _card(s, tn, "d1", {"type": "email"})
    _approve(s, tn, "d1", {"type": "email"})
    # The pre-ref backlog: an approval row with no card id.
    s.add_notification(user_email=OWNER, kind="approval", title="Needs your review",
                       url=BASE, task_number=tn, now=NOW)
    born = int(next(r for r in _open(s) if r["ref"])["created_at"])
    nu.reconcile_open(s, OWNER, now=born + 60)
    assert [r["ref"] for r in _open(s)] == ["card:d1"]
    nu.reconcile_open(s, OWNER, now=born + nu.APPROVAL_STALE_SECS + 120)
    assert _open(s) == []


def test_blocked_closes_when_a_human_answers_not_when_neo_posts():
    s = _store()
    tn = _task(s)
    nu.notify_blocked(s, to_email=OWNER, task_number=tn, task_title="Migration",
                      reason="Pick the cutover date", base_url=BASE)
    nu.notify_blocked(s, to_email=OWNER, task_number=tn, task_title="Migration",
                      reason="Pick the cutover date", base_url=BASE)
    assert len(_open(s)) == 1
    later = int(_open(s)[0]["created_at"]) + 5
    s.append_vulcan_message(task_number=tn, author="echo", source="vulcan",
                            kind="message", body="still waiting", now=later)
    s.append_vulcan_message(task_number=tn, author="reminder", source="vulcan",
                            kind="message", body="check-in", now=later)
    nu.reconcile_open(s, OWNER, now=later + 1)
    assert len(_open(s)) == 1
    s.append_vulcan_message(task_number=tn, author=OWNER, source="vulcan",
                            kind="message", body="Friday", now=later + 2)
    nu.reconcile_open(s, OWNER, now=later + 3)
    assert _open(s) == []


def test_agent_reminders_never_ring():
    s = _store()
    poll = {"id": 7, "user_email": OWNER, "task_number": 3,
            "text": "check-in on detached job 'build': run tools/detach.py status build",
            "audience": "user"}
    flagged = {"id": 8, "user_email": OWNER, "task_number": 3,
               "text": "look at the worker", "audience": "agent"}
    mine = {"id": 9, "user_email": OWNER, "task_number": None,
            "text": "Call the front desk", "audience": "user"}
    assert nu.is_agent_reminder(poll) and nu.is_agent_reminder(flagged)
    assert not nu.is_agent_reminder(mine)
    assert nu.notify_reminder(s, row=poll, base_url=BASE) is False
    assert nu.notify_reminder(s, row=flagged, base_url=BASE) is False
    assert nu.notify_reminder(s, row=mine, base_url=BASE)
    rows = s.list_notifications(OWNER)
    assert [r["kind"] for r in rows] == ["reminder"]
    assert rows[0]["url"].endswith("/app/notifications?kind=reminder")


def test_reminder_audience_persists():
    s = _store()
    rid = s.create_reminder(user_email=OWNER, text="poll", next_at=NOW + 60,
                            tz="UTC", repeat_rule=None, task_number=None,
                            created_by=OWNER, now=NOW, audience="agent")
    row = next(r for r in s.list_reminders(user_email=OWNER) if r["id"] == rid)
    assert row["audience"] == "agent"


def test_filters_and_order():
    s = _store()
    tn = _task(s)
    nu.notify_blocked(s, to_email=OWNER, task_number=tn, task_title="T",
                      reason="decide", base_url=BASE)
    nu.notify_reminder(s, row={"id": 1, "user_email": OWNER, "text": "call"},
                       base_url=BASE)
    kinds = [r["kind"] for r in s.list_notifications(OWNER, kinds=["reminder"])]
    assert kinds == ["reminder"]
    newest = [r["id"] for r in s.list_notifications(OWNER)]
    oldest = [r["id"] for r in s.list_notifications(OWNER, order="oldest")]
    assert newest == list(reversed(oldest))


def test_blocked_trailer_is_read_and_stripped():
    text = "Done with the dry run.\n\n[BLOCKED: Approve deleting 40 stale branches]\n[TOOLS: github]"
    assert turn_meta.blocked_reason(text) == "Approve deleting 40 stale branches"
    assert turn_meta.blocked_reason("all good") is None
    clean_text, tools, _, _ = turn_meta.extract(text)
    assert "[BLOCKED" not in clean_text and tools == ["github"]
