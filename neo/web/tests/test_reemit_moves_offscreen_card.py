"""Re-emitting a card marker must put the card ON SCREEN.

Neo's reply said "8 drafts awaiting your tap" while the cards sat
~1,500 rows up-thread, outside the phones' ?tail=60 fetch. Even a verbatim
re-emission could not surface them — the one-card-per-draft rule
(_deliver_neo_reply) resolved the marker to the existing row and touched it
IN PLACE, so nothing moved. The first repair (a fixed "awaiting your action"
strip above the composer) was rejected by the owner: the feature
"doesn't need any ui element, it just needs the card to actually … be emitted."

So emission itself is the mechanism now:

  1. an unchanged re-emitted card whose row is still inside the tail window is
     touched in place (no thread shuffle — unchanged);
  2. an unchanged re-emitted card whose row has fallen OFF the window MOVES to
     the bottom, exactly like a revision: one card per draft_id, newest row
     wins, and it is now inside every client's tail fetch.
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

import pytest


class _Store:
    """Minimal store with a real-enough message table for the move logic."""

    def __init__(self):
        self.rows = []  # dicts with id, kind, draft_id, draft_meta_json
        self.in_place_updates = 0

    def _next_id(self):
        return (self.rows[-1]["id"] + 1) if self.rows else 1

    def append_vulcan_message(self, *, task_number, **kw):
        row = {"id": self._next_id(), "task_number": task_number, **kw}
        self.rows.append(row)
        return row["id"]

    def list_vulcan_messages(self, task_number, since_id=0):
        return [r for r in self.rows
                if r["task_number"] == task_number and r["id"] > since_id]

    def get_vulcan_draft(self, task_number, draft_id):
        hits = [r for r in self.rows
                if r["task_number"] == task_number
                and r.get("kind") == "draft" and r.get("draft_id") == draft_id]
        return hits[-1] if hits else None

    def update_vulcan_draft(self, task_number, draft_id, **kw):
        self.in_place_updates += 1
        row = self.get_vulcan_draft(task_number, draft_id)
        if row and kw.get("draft_meta_json") is not None:
            row["draft_meta_json"] = kw["draft_meta_json"]
        return bool(row)

    # pipeline no-ops
    def update_task(self, *a, **kw):
        return None

    def apply_turn_meta(self, *a, **kw):
        return None

    def set_ai_title(self, *a, **kw):
        return None

    def set_message_turn_tools(self, *a, **kw):
        return None


@pytest.fixture
def tasks_mod(monkeypatch):
    from neo.web.routes import tasks as tasks_mod

    monkeypatch.setattr(tasks_mod, "mirror_to_channels",
                        lambda *a, **kw: None, raising=False)
    monkeypatch.setattr(tasks_mod, "_hold_group_posts",
                        lambda *a, **kw: set(), raising=False)
    return tasks_mod


TASK = {"task_number": 3165, "owner_email": "owner@example.com"}

MARKER = (
    "Still waiting on your tap.\n\n"
    '[DRAFT_CARD: {"type": "slack", "channel": "#general", '
    '"body": "ship it", "draft_id": "slack-reemit-1"}]\n'
)


def _deliver(tasks_mod, store, text=MARKER):
    assert tasks_mod._deliver_neo_reply(store, dict(TASK), text) is True


def _draft_rows(store):
    return [r for r in store.rows
            if r.get("kind") == "draft" and r.get("draft_id") == "slack-reemit-1"]


def _pad(store, n):
    for i in range(n):
        store.append_vulcan_message(
            task_number=TASK["task_number"], author="echo", source="vulcan",
            kind="text", body=f"filler {i}", now=1789000000 + i,
        )


def test_first_emission_appends_one_row(tasks_mod):
    store = _Store()
    _deliver(tasks_mod, store)
    assert len(_draft_rows(store)) == 1


def test_reemit_inside_the_window_touches_in_place(tasks_mod):
    store = _Store()
    _deliver(tasks_mod, store)
    _pad(store, 5)
    _deliver(tasks_mod, store)
    assert len(_draft_rows(store)) == 1, "an on-screen card must not shuffle"
    assert store.in_place_updates == 1


def test_reemit_off_the_window_moves_to_the_bottom(tasks_mod):
    store = _Store()
    _deliver(tasks_mod, store)
    _pad(store, 60)
    _deliver(tasks_mod, store)
    rows = _draft_rows(store)
    assert len(rows) == 2, "an off-screen re-emit must append (move)"
    assert store.in_place_updates == 0
    # The move is the newest row of the thread — inside any tail fetch.
    assert rows[-1]["id"] == store.rows[-1]["id"]
    assert json.loads(rows[-1]["draft_meta_json"])["draft_id"] == "slack-reemit-1"


def test_sent_card_is_never_resurrected_by_a_reemit(tasks_mod):
    store = _Store()
    _deliver(tasks_mod, store)
    _pad(store, 60)
    row = _draft_rows(store)[0]
    meta = json.loads(row["draft_meta_json"])
    meta["sent"] = True
    row["draft_meta_json"] = json.dumps(meta)
    _deliver(tasks_mod, store)
    assert len(_draft_rows(store)) == 1, "a sent card stays history"


# --- the window predicate itself ----------------------------------------------

def test_row_is_off_window_boundary(tasks_mod):
    t = tasks_mod
    thresh = t._REEMIT_MOVE_AFTER_ROWS
    assert thresh < 60, "must sit inside the phones' ?tail=60 fetch"

    store = _Store()
    rid = store.append_vulcan_message(
        task_number=1, author="echo", source="vulcan", kind="draft",
        draft_id="d", draft_meta_json="{}", now=1789000000)
    _pad_task1 = lambda n: [store.append_vulcan_message(  # noqa: E731
        task_number=1, author="echo", source="vulcan", kind="text",
        body="x", now=1789000001) for _ in range(n)]
    _pad_task1(thresh - 1)
    assert t._row_is_off_window(store, 1, {"id": rid}) is False
    _pad_task1(1)
    assert t._row_is_off_window(store, 1, {"id": rid}) is True


def test_row_is_off_window_fails_safe(tasks_mod):
    t = tasks_mod

    class _Broken:
        def list_vulcan_messages(self, *a, **kw):
            raise RuntimeError("db locked")

    assert t._row_is_off_window(_Broken(), 1, {"id": 7}) is False
    assert t._row_is_off_window(_Store(), 1, {"id": None}) is False
