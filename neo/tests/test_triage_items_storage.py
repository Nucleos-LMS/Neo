"""Storage tests for the persisted triage inbox (triage_items table).

Covers the round-trip, idempotency (same owner+source_ref updates in place),
priority counts, dismiss/keep, owner scoping, and the 30-day expiry sweep.
The table is created lazily via CREATE TABLE IF NOT EXISTS inside the
accessors — these tests also implicitly prove that path (a fresh Store has no
triage_items table until the first triage accessor touches it).
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path


from neo.core.storage import Store  # noqa: E402

OWNER = "alex@example.com"
DAY = 86400


def _fresh_store() -> Store:
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    return Store(Path(f.name))


def _add(store, *, priority="high", title="T", summary="S",
         source_kind="email", source_ref="ref-1", now=None):
    return store.add_triage_item(
        owner_email=OWNER, priority=priority, title=title, summary=summary,
        source_kind=source_kind, source_ref=source_ref,
        now=now if now is not None else int(time.time()),
    )


def test_round_trip():
    s = _fresh_store()
    now = int(time.time())
    rid = _add(s, now=now)
    items = s.list_triage_items(OWNER)
    assert len(items) == 1
    it = items[0]
    assert it["id"] == rid
    assert it["priority"] == "high"
    assert it["title"] == "T"
    assert it["source_ref"] == "ref-1"
    assert it["dismissed"] == 0
    assert it["keep"] == 0
    # 30-day expiry stamped.
    assert it["expires_at"] == now + 30 * DAY


def test_idempotent_same_source_ref_updates_in_place():
    s = _fresh_store()
    now = int(time.time())
    rid1 = _add(s, priority="low", title="old", source_ref="dup", now=now)
    rid2 = _add(s, priority="high", title="new", source_ref="dup", now=now + 10)
    assert rid1 == rid2  # same row reused
    items = s.list_triage_items(OWNER)
    assert len(items) == 1
    assert items[0]["priority"] == "high"
    assert items[0]["title"] == "new"


def test_different_source_ref_inserts_new():
    s = _fresh_store()
    _add(s, source_ref="a")
    _add(s, source_ref="b")
    assert len(s.list_triage_items(OWNER)) == 2


def test_priority_counts():
    s = _fresh_store()
    _add(s, priority="high", source_ref="h1")
    _add(s, priority="high", source_ref="h2")
    _add(s, priority="medium", source_ref="m1")
    _add(s, priority="low", source_ref="l1")
    assert s.triage_priority_counts(OWNER) == {"high": 2, "medium": 1, "low": 1}


def test_bad_priority_defaults_low():
    s = _fresh_store()
    _add(s, priority="URGENT!!", source_ref="x")
    assert s.list_triage_items(OWNER)[0]["priority"] == "low"


def test_dismiss_hides_and_sweeps():
    s = _fresh_store()
    rid = _add(s, source_ref="x")
    s.dismiss_triage_item(rid)
    assert s.list_triage_items(OWNER) == []
    # include_dismissed surfaces it until swept.
    assert len(s.list_triage_items(OWNER, include_dismissed=True)) == 1
    deleted = s.sweep_expired_triage_items(int(time.time()))
    assert deleted == 1
    assert len(s.list_triage_items(OWNER, include_dismissed=True)) == 0


def test_keep_clears_expiry_and_survives_sweep():
    s = _fresh_store()
    # Item already past expiry.
    old = int(time.time()) - 40 * DAY
    rid = _add(s, source_ref="x", now=old)
    s.keep_triage_item(rid, int(time.time()))
    it = s.list_triage_items(OWNER)[0]
    assert it["keep"] == 1
    assert it["expires_at"] is None
    # Sweep must not delete a kept row even though it was created long ago.
    assert s.sweep_expired_triage_items(int(time.time())) == 0
    assert len(s.list_triage_items(OWNER)) == 1


def test_expired_unkept_hidden_and_swept():
    s = _fresh_store()
    old = int(time.time()) - 40 * DAY
    _add(s, source_ref="x", now=old)
    # Hidden from open list (past expiry, not kept).
    assert s.list_triage_items(OWNER) == []
    # And deleted by sweep.
    assert s.sweep_expired_triage_items(int(time.time())) == 1


def test_owner_scoping():
    s = _fresh_store()
    now = int(time.time())
    s.add_triage_item(owner_email=OWNER, priority="high", title="mine",
                      summary="", source_kind="email", source_ref="a", now=now)
    s.add_triage_item(owner_email="other@x.com", priority="high", title="theirs",
                      summary="", source_kind="email", source_ref="b", now=now)
    # A NULL-owner row is legacy data from before items had owners. It belongs
    # to the primary user only; showing it to every member would leak one
    # person's triage into another's list (test_triage_member_isolation.py).
    s.add_triage_item(owner_email=None, priority="low", title="shared",
                      summary="", source_kind="email", source_ref="c", now=now)
    titles = {i["title"] for i in s.list_triage_items(OWNER)}
    assert titles == {"mine", "shared"}
    other_titles = {i["title"] for i in s.list_triage_items("other@x.com")}
    assert other_titles == {"theirs"}
