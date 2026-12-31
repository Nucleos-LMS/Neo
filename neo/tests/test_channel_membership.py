"""Tests for the channel-membership index (share-1).

Backs the share-thread / forward-thread routing flow: "does a channel
with exactly {Alex, Drew, Bot} already exist?" Slack is the source
of truth; the SQLite index is a cache refreshed at boot + on
channel_*/member_* events.

Covers the acceptance criteria from
`bugs/share-1-channel-membership-detection.md`:
- members_hash order-independent + empty-set safe
- find_channel_for_members → None when no match, cached dict when present
- index_channel rewrites both tables atomically when the member set changes
- lookup_channels_containing returns every overlapping channel
- refresh_index_from_slack walks pagination for both list + members
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock


from neo.channels.channel_membership import (  # noqa: E402
    find_channel_for_members,
    index_channel,
    members_hash,
    on_channel_left,
    on_member_joined,
    on_member_left,
    refresh_index_from_slack,
)
from neo.core.storage import Store  # noqa: E402


def _fresh_store() -> tuple[Store, Path]:
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    return Store(Path(f.name)), Path(f.name)


# ---- members_hash ---------------------------------------------------------

def test_members_hash_order_independent():
    """{a,b,c} and {c,a,b} must produce the same hash — that's the whole
    point of using a sorted-set hash for lookups."""
    assert members_hash({"a", "b", "c"}) == members_hash({"c", "a", "b"})
    assert members_hash(["a", "b", "c"]) == members_hash(["c", "b", "a"])


def test_members_hash_handles_empty_set():
    """Empty sets must hash to a stable value rather than raising — the
    caller treats this as 'no channel matches' downstream."""
    h = members_hash(set())
    assert isinstance(h, str)
    assert len(h) == 32
    # Stable across calls.
    assert members_hash(set()) == h


def test_members_hash_dedupes_duplicates():
    """Passing a list with duplicate ids must produce the same hash as
    the deduplicated set — the index keys off set semantics."""
    assert members_hash(["a", "b", "a", "c"]) == members_hash({"a", "b", "c"})


def test_members_hash_ignores_empty_strings():
    """Defensive: blank/None entries shouldn't perturb the hash; they
    arise from event payloads with missing fields."""
    assert members_hash({"a", "b", ""}) == members_hash({"a", "b"})


# ---- find_channel_for_members --------------------------------------------

def test_find_channel_returns_none_when_no_match():
    store, path = _fresh_store()
    try:
        assert find_channel_for_members(store, {"Alex", "Drew", "Bot"}) is None
    finally:
        os.unlink(path)


def test_find_channel_returns_cached_channel():
    """After index_channel writes {Alex, Drew, Bot}, the lookup must
    return the cached row regardless of set ordering."""
    store, path = _fresh_store()
    try:
        index_channel(
            store, "C123", "mpim", "alex-drew-bot",
            {"Alex", "Drew", "Bot"},
        )
        # Same set, different ordering on the lookup side.
        got = find_channel_for_members(store, {"Bot", "Drew", "Alex"})
        assert got is not None
        assert got["channel_id"] == "C123"
        assert got["channel_type"] == "mpim"
        assert got["channel_name"] == "alex-drew-bot"
    finally:
        os.unlink(path)


def test_find_channel_empty_set_returns_none():
    """An empty member set never resolves to a channel — there is no
    Slack channel with zero members."""
    store, path = _fresh_store()
    try:
        index_channel(
            store, "C123", "private_channel", "x", {"Alex", "Bot"},
        )
        assert find_channel_for_members(store, set()) is None
    finally:
        os.unlink(path)


def test_find_channel_strict_membership():
    """Subset / superset must NOT match — we want EXACT member-set
    equality so we don't recommend reusing a 5-person channel when Alex
    asked for a 3-person one."""
    store, path = _fresh_store()
    try:
        index_channel(
            store, "C123", "mpim", "n-v-m-b",
            {"Alex", "Drew", "Member_e", "Bot"},
        )
        # Strict subset of the cached set.
        assert find_channel_for_members(store, {"Alex", "Drew", "Bot"}) is None
        # Strict superset of the cached set.
        assert find_channel_for_members(
            store, {"Alex", "Drew", "Member_e", "Bot", "Stranger"},
        ) is None
    finally:
        os.unlink(path)


# ---- index_channel atomicity ---------------------------------------------

def test_index_channel_writes_both_tables():
    """index_channel must populate channel_member_set AND
    channel_membership in the same call so lookups in either direction
    succeed."""
    store, path = _fresh_store()
    try:
        index_channel(
            store, "C42", "mpim", "test",
            {"Alex", "Drew", "Bot"},
        )
        # Member-set side.
        got = find_channel_for_members(store, {"Alex", "Drew", "Bot"})
        assert got is not None and got["channel_id"] == "C42"
        # Per-user side.
        for uid in {"Alex", "Drew", "Bot"}:
            hits = store.lookup_channels_containing(uid)
            assert any(h["channel_id"] == "C42" for h in hits), (uid, hits)
    finally:
        os.unlink(path)


def test_index_channel_replaces_on_member_change():
    """Drew leaves → the channel's hash recomputes, the old hash row
    is gone, and the new hash resolves back to the same channel."""
    store, path = _fresh_store()
    try:
        index_channel(
            store, "C42", "mpim", "test",
            {"Alex", "Drew", "Bot"},
        )
        old_hit = find_channel_for_members(store, {"Alex", "Drew", "Bot"})
        assert old_hit is not None

        # Member set changes (Drew left, Bot+Alex remain).
        index_channel(store, "C42", "mpim", "test", {"Alex", "Bot"})

        # Old member-set lookup no longer matches.
        assert find_channel_for_members(store, {"Alex", "Drew", "Bot"}) is None
        # New member-set lookup hits the same channel.
        new_hit = find_channel_for_members(store, {"Alex", "Bot"})
        assert new_hit is not None
        assert new_hit["channel_id"] == "C42"

        # The per-user index no longer claims Drew is in C42.
        harper_hits = store.lookup_channels_containing("Drew")
        assert not any(h["channel_id"] == "C42" for h in harper_hits)
        # Alex / Bot still are.
        assert any(
            h["channel_id"] == "C42"
            for h in store.lookup_channels_containing("Alex")
        )
    finally:
        os.unlink(path)


# ---- lookup_channels_containing ------------------------------------------

def test_lookup_channels_containing_returns_all_overlapping():
    """Every channel cached with this user must show up."""
    store, path = _fresh_store()
    try:
        index_channel(store, "C1", "mpim", "a", {"Alex", "Drew", "Bot"})
        index_channel(store, "C2", "private_channel", "b", {"Alex", "Member_e", "Bot"})
        index_channel(store, "C3", "im", "c", {"Alex", "Bot"})
        # A channel WITHOUT Drew — must not appear in her result.
        index_channel(store, "C4", "mpim", "d", {"Member_e", "Bot"})

        v = sorted(c["channel_id"] for c in store.lookup_channels_containing("Drew"))
        assert v == ["C1"]

        alex = sorted(c["channel_id"] for c in store.lookup_channels_containing("Alex"))
        assert alex == ["C1", "C2", "C3"]

        # Unknown user → empty list.
        assert store.lookup_channels_containing("Stranger") == []
        # Empty user_id → empty list (defensive).
        assert store.lookup_channels_containing("") == []
    finally:
        os.unlink(path)


# ---- refresh_index_from_slack pagination ---------------------------------

def test_refresh_index_from_slack_walks_pagination():
    """Two pages of conversations.list + paginated conversations.members
    must all land in the local index. Verifies cursor handling for both
    APIs, and that channel_type is classified correctly from is_im /
    is_mpim flags."""
    store, path = _fresh_store()
    try:
        client = MagicMock()
        # Two pages of conversations.list.
        client.conversations_list.side_effect = [
            {
                "channels": [
                    {"id": "C1", "name": "alex-bot", "is_im": True},
                    {"id": "C2", "name": "n-v-bot", "is_mpim": True},
                ],
                "response_metadata": {"next_cursor": "page2"},
            },
            {
                "channels": [
                    {"id": "C3", "name": "private", "is_private": True},
                ],
                "response_metadata": {"next_cursor": ""},
            },
        ]
        # C1 single page; C2 paginated members; C3 single page.
        client.conversations_members.side_effect = [
            {"members": ["Alex", "Bot"], "response_metadata": {"next_cursor": ""}},
            {
                "members": ["Alex", "Drew"],
                "response_metadata": {"next_cursor": "members_p2"},
            },
            {"members": ["Bot"], "response_metadata": {"next_cursor": ""}},
            {"members": ["Alex", "Member_e", "Bot"], "response_metadata": {"next_cursor": ""}},
        ]

        n = refresh_index_from_slack(store, client)
        assert n == 3
        # All three pages of conversations.list consumed.
        assert client.conversations_list.call_count == 2
        # 1 (C1) + 2 (C2 paginated) + 1 (C3) = 4 members calls.
        assert client.conversations_members.call_count == 4

        # Classification.
        c1 = find_channel_for_members(store, {"Alex", "Bot"})
        assert c1 is not None and c1["channel_id"] == "C1"
        assert c1["channel_type"] == "im"

        c2 = find_channel_for_members(store, {"Alex", "Drew", "Bot"})
        assert c2 is not None and c2["channel_id"] == "C2"
        assert c2["channel_type"] == "mpim"

        c3 = find_channel_for_members(store, {"Alex", "Member_e", "Bot"})
        assert c3 is not None and c3["channel_id"] == "C3"
        assert c3["channel_type"] == "private_channel"
    finally:
        os.unlink(path)


def test_refresh_skips_channels_that_fail_member_fetch():
    """One bad channel must not abort the whole sync — the index should
    still capture every channel that responds successfully."""
    store, path = _fresh_store()
    try:
        client = MagicMock()
        client.conversations_list.return_value = {
            "channels": [
                {"id": "GOOD", "name": "g", "is_mpim": True},
                {"id": "BAD",  "name": "b", "is_mpim": True},
                {"id": "ALSO_GOOD", "name": "g2", "is_mpim": True},
            ],
            "response_metadata": {"next_cursor": ""},
        }

        def members_side_effect(channel, **kw):
            if channel == "BAD":
                raise RuntimeError("ratelimited")
            return {
                "members": [f"{channel}-u1", f"{channel}-u2"],
                "response_metadata": {"next_cursor": ""},
            }
        client.conversations_members.side_effect = members_side_effect

        n = refresh_index_from_slack(store, client)
        assert n == 2  # GOOD + ALSO_GOOD; BAD skipped.
        assert find_channel_for_members(store, {"GOOD-u1", "GOOD-u2"}) is not None
        assert find_channel_for_members(store, {"BAD-u1", "BAD-u2"}) is None
    finally:
        os.unlink(path)


# ---- Event handlers ------------------------------------------------------

def test_on_member_joined_updates_index():
    """A member_joined_channel event must add the user to the channel's
    member set AND rehash the channel so find_channel_for_members
    reflects reality."""
    store, path = _fresh_store()
    try:
        index_channel(store, "C42", "mpim", "n-b", {"Alex", "Bot"})
        on_member_joined(store, "C42", "Drew", added_by="Alex")

        assert find_channel_for_members(store, {"Alex", "Bot"}) is None
        new_hit = find_channel_for_members(store, {"Alex", "Drew", "Bot"})
        assert new_hit is not None and new_hit["channel_id"] == "C42"
        # Per-user index updated.
        assert any(
            h["channel_id"] == "C42"
            for h in store.lookup_channels_containing("Drew")
        )
    finally:
        os.unlink(path)


def test_on_member_left_updates_index():
    store, path = _fresh_store()
    try:
        index_channel(
            store, "C42", "mpim", "n-v-b",
            {"Alex", "Drew", "Bot"},
        )
        on_member_left(store, "C42", "Drew")

        assert find_channel_for_members(store, {"Alex", "Drew", "Bot"}) is None
        new_hit = find_channel_for_members(store, {"Alex", "Bot"})
        assert new_hit is not None and new_hit["channel_id"] == "C42"
        # Per-user index no longer points Drew at C42.
        assert not any(
            h["channel_id"] == "C42"
            for h in store.lookup_channels_containing("Drew")
        )
    finally:
        os.unlink(path)


def test_on_channel_left_purges_channel():
    """When the bot leaves a channel, every cached row for it must go —
    no stale lookups, no per-user index leftovers."""
    store, path = _fresh_store()
    try:
        index_channel(
            store, "C42", "mpim", "n-v-b",
            {"Alex", "Drew", "Bot"},
        )
        on_channel_left(store, "C42")
        assert find_channel_for_members(
            store, {"Alex", "Drew", "Bot"},
        ) is None
        for uid in {"Alex", "Drew", "Bot"}:
            assert not store.lookup_channels_containing(uid), uid
    finally:
        os.unlink(path)


# ---- Migration idempotency -----------------------------------------------

def test_schema_migration_is_idempotent():
    """Re-opening the same DB must not raise — CREATE TABLE IF NOT EXISTS
    + the per-column PRAGMA checks must tolerate repeated boots."""
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    try:
        s1 = Store(Path(f.name))
        index_channel(s1, "C1", "mpim", "x", {"a", "b", "c"})
        # Second open must succeed and preserve data.
        s2 = Store(Path(f.name))
        got = find_channel_for_members(s2, {"a", "b", "c"})
        assert got is not None and got["channel_id"] == "C1"
    finally:
        os.unlink(f.name)


def test_channel_member_set_tables_exist_after_init():
    """Explicit PRAGMA-style check that the share-1 tables really got
    created. Catches a regression where the migration silently does
    nothing on a fresh DB."""
    import sqlite3
    store, path = _fresh_store()
    try:
        with sqlite3.connect(path) as c:
            names = {
                r[0] for r in c.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        assert "channel_membership" in names
        assert "channel_member_set" in names
    finally:
        os.unlink(path)


# ---- Time stamping -------------------------------------------------------

def test_index_channel_stamps_last_active_at():
    store, path = _fresh_store()
    try:
        t0 = int(time.time())
        index_channel(store, "C1", "im", "x", {"a", "b"})
        hit = find_channel_for_members(store, {"a", "b"})
        assert hit is not None
        assert hit["last_active_at"] is not None
        assert hit["last_active_at"] >= t0
    finally:
        os.unlink(path)
