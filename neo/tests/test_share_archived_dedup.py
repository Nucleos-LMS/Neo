"""Regression tests for share-6: dedup must skip archived channels.

The failure pinned here:
Neo saw `drew-example-alex-example-bot-test` (C0EXAMPLEAD) in the
channel-membership index, offered to forward into it, and forwarded —
even though Neo had archived that channel itself the day prior.
Alex and Drew saw nothing in the target.

Acceptance criteria pinned here:

1. `find_channel_for_members(..., slack_client=...)` calls
   `conversations.info` for the candidate and returns None (and evicts)
   when `is_archived` is True. Verified by
   `test_find_existing_skips_archived` + the share_handler-level
   `test_find_channel_for_members_safe_skips_archived`.

2. `archive_channel(store, slack_client, channel_id)` archives in Slack
   AND drops every row in the channel-membership index in one call.
   Verified by `test_archive_channel_drops_from_index` plus the
   `finally`-cleanup guard `test_archive_channel_evicts_even_on_slack_error`.

3. `_post` and `_safe_invite` translate Slack's `channel_is_archived`
   error into `ChannelArchivedError` so the bug-repro silent-success
   regression (posting "Forwarded into <#archived>" while the actual
   thread vanished into a tomb) is impossible to reintroduce. Verified
   by `test_post_to_archived_raises_loudly` +
   `test_invite_to_archived_raises_loudly` + a non-archived-error pass-
   through guard.
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest


from neo.channels import share_handler  # noqa: E402
from neo.channels.channel_membership import (  # noqa: E402
    archive_channel,
    find_channel_for_members,
    index_channel,
)
from neo.channels.share_handler import (  # noqa: E402
    ChannelArchivedError,
    _find_channel_for_members_safe,
    _is_channel_archived_error,
    _post,
    _safe_invite,
)
from neo.core.storage import Store  # noqa: E402


ALEX = "UEXAMPLE01"
DREW = "U0EXAMPLE3"
BOT = "UNEOBOT0"
ARCHIVED_ID = "C0EXAMPLEAD"  # a sample id


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "state.db")


class _FakeSlackError(Exception):
    """Mimics slack_sdk.errors.SlackApiError without the dependency.

    slack_sdk surfaces channel_is_archived as `SlackApiError("...")`
    with `.response.data == {"ok": False, "error": "channel_is_archived"}`.
    Our duck-typed check in share_handler reads either attribute, so
    the test double exposes the same shape.
    """

    def __init__(self, error: str = "channel_is_archived") -> None:
        super().__init__(f"The request failed: {error}")
        self.response = {"ok": False, "error": error}


# ---------------------------------------------------------------------------
# 1. Lookup filter (channel_membership level)
# ---------------------------------------------------------------------------


def test_find_existing_skips_archived(store: Store):
    """conversations.info reports is_archived:True for the cached
    candidate → find_channel_for_members returns None (and evicts the
    stale row so subsequent lookups also miss).
    """
    index_channel(
        store, ARCHIVED_ID, "private_channel",
        "drew-example-alex-example-bot-test",
        {ALEX, DREW, BOT},
    )
    # Baseline: without slack_client, lookup hits the stale row.
    assert find_channel_for_members(store, {ALEX, DREW, BOT}) is not None

    client = MagicMock()
    client.conversations_info.return_value = {
        "ok": True,
        "channel": {"id": ARCHIVED_ID, "is_archived": True},
    }

    hit = find_channel_for_members(
        store, {ALEX, DREW, BOT}, slack_client=client,
    )

    assert hit is None
    client.conversations_info.assert_called_once_with(channel=ARCHIVED_ID)
    # Eviction: the stale row is gone — a second lookup (even without
    # the client) must also miss.
    assert find_channel_for_members(store, {ALEX, DREW, BOT}) is None


def test_find_existing_passes_through_when_not_archived(store: Store):
    """Sanity: is_archived:False (or absent) must NOT trigger eviction."""
    index_channel(store, "C_LIVE", "private_channel", "alex-drew-bot",
                  {ALEX, DREW, BOT})
    client = MagicMock()
    client.conversations_info.return_value = {
        "ok": True,
        "channel": {"id": "C_LIVE", "is_archived": False},
    }

    hit = find_channel_for_members(
        store, {ALEX, DREW, BOT}, slack_client=client,
    )
    assert hit is not None
    assert hit["channel_id"] == "C_LIVE"
    # Row still in place after the check.
    assert find_channel_for_members(store, {ALEX, DREW, BOT}) is not None


def test_find_existing_keeps_hit_when_info_call_fails(store: Store):
    """Transient conversations.info failure → return cached hit so the
    downstream post raises a loud channel_is_archived if it's actually
    archived. The alternative (return None on any SDK error) would mint
    duplicate channels under network blips."""
    index_channel(store, "C_PROBABLY_LIVE", "private_channel", "x",
                  {ALEX, DREW, BOT})
    client = MagicMock()
    client.conversations_info.side_effect = RuntimeError("rate limited")

    hit = find_channel_for_members(
        store, {ALEX, DREW, BOT}, slack_client=client,
    )
    assert hit is not None
    assert hit["channel_id"] == "C_PROBABLY_LIVE"


def test_find_channel_for_members_safe_skips_archived(store: Store):
    """share_handler-level wrapper plumbs the client through, so a
    pending share with an archived candidate routes into the create
    branch — not the reuse branch. This is the share-flow contract."""
    index_channel(store, ARCHIVED_ID, "private_channel", "tomb",
                  {ALEX, DREW, BOT})

    client = MagicMock()
    client.conversations_info.return_value = {
        "channel": {"id": ARCHIVED_ID, "is_archived": True},
    }

    hit = _find_channel_for_members_safe(
        store, {ALEX, DREW, BOT}, client=client,
    )
    assert hit is None


# ---------------------------------------------------------------------------
# 2. Archive eviction
# ---------------------------------------------------------------------------


def test_archive_channel_drops_from_index(store: Store):
    """`archive_channel` calls conversations.archive AND drops the
    channel-membership rows in one call — no manual cleanup required."""
    index_channel(
        store, ARCHIVED_ID, "private_channel",
        "drew-example-alex-example-bot-test",
        {ALEX, DREW, BOT},
    )
    # Sanity: row exists before archive.
    assert store.list_channel_members(ARCHIVED_ID) == {ALEX, DREW, BOT}

    client = MagicMock()
    client.conversations_archive.return_value = {"ok": True}

    archive_channel(store, client, ARCHIVED_ID)

    client.conversations_archive.assert_called_once_with(channel=ARCHIVED_ID)
    # All per-user rows gone.
    assert store.list_channel_members(ARCHIVED_ID) == set()
    # member-set hash lookup also empty (the dedup path).
    assert find_channel_for_members(store, {ALEX, DREW, BOT}) is None


def test_archive_channel_evicts_even_on_slack_error(store: Store):
    """If Slack returns an error for the archive call we STILL evict
    the local index — the alternative is to keep recommending the
    channel as a dedup target while it's in a weird half-state. The
    inevitable conversations.info recheck on next dedup also catches
    this, but doing both is cheap and prevents the bug under either
    failure mode."""
    index_channel(store, "C_HALF", "private_channel", "x",
                  {ALEX, DREW, BOT})

    client = MagicMock()
    client.conversations_archive.side_effect = RuntimeError("slack down")

    with pytest.raises(RuntimeError):
        archive_channel(store, client, "C_HALF")
    # Eviction still happened.
    assert store.list_channel_members("C_HALF") == set()


# ---------------------------------------------------------------------------
# 3. Loud channel_is_archived errors on writes
# ---------------------------------------------------------------------------


def test_post_to_archived_raises_loudly():
    """`chat.postMessage` returning channel_is_archived must propagate
    as a `ChannelArchivedError`. Pre-share-6 this was caught by a broad
    `except Exception` in the share flow, producing a "Forwarded into
    <#archived>" message in the source thread while nothing actually
    landed in the target."""
    client = MagicMock()
    client.chat_postMessage.side_effect = _FakeSlackError("channel_is_archived")

    with pytest.raises(ChannelArchivedError):
        _post(client, channel=ARCHIVED_ID, thread_ts="1.0", text="should fail")


def test_invite_to_archived_raises_loudly():
    """conversations.invite into an archived channel must propagate
    too — Slack actually returns channel_is_archived for invites into
    tombs."""
    client = MagicMock()
    client.conversations_invite.side_effect = _FakeSlackError(
        "channel_is_archived",
    )

    with pytest.raises(ChannelArchivedError):
        _safe_invite(client, channel=ARCHIVED_ID, users=f"{DREW}")


def test_post_passes_through_non_archived_errors():
    """Other Slack errors (rate_limited, not_in_channel) must propagate
    unchanged — we don't want to mask everything as ChannelArchivedError."""
    client = MagicMock()
    client.chat_postMessage.side_effect = _FakeSlackError("rate_limited")

    with pytest.raises(_FakeSlackError):
        _post(client, channel="C_NORMAL", thread_ts="1.0", text="x")


def test_is_channel_archived_error_detects_dict_response():
    """The duck-typed detector handles both attribute-style and dict-
    style `.response` shapes (slack_sdk returns a SlackResponse object
    with a `.data` dict; our test double uses a plain dict)."""
    e = _FakeSlackError("channel_is_archived")
    assert _is_channel_archived_error(e) is True

    class _Resp:
        data = {"ok": False, "error": "channel_is_archived"}

    class _Real(Exception):
        response = _Resp()

    assert _is_channel_archived_error(_Real()) is True

    # Negative cases.
    assert _is_channel_archived_error(_FakeSlackError("rate_limited")) is False
    assert _is_channel_archived_error(RuntimeError("nope")) is False


# ---------------------------------------------------------------------------
# 4. Integration: archived-candidate must route through create, not reuse
# ---------------------------------------------------------------------------


def test_handle_share_request_routes_to_create_when_candidate_archived(
    store: Store, monkeypatch,
):
    """End-to-end: the original failure. Stage an
    archived channel in the index, fire handle_share_request, assert
    Alex sees the create-prompt (not the reuse-prompt) and the pending
    state has `existing_channel_id=None`."""
    monkeypatch.setenv("NEO_SLACK_PRIMARY_USER_ID", ALEX)
    monkeypatch.setenv("NEO_SLACK_BOT_USER_ID", BOT)
    monkeypatch.setenv("NEO_DM_CHANNEL", "D_OWNER_DM")

    # Stage the archived row exactly as it existed in prod pre-fix.
    index_channel(
        store, ARCHIVED_ID, "private_channel",
        "drew-example-alex-example-bot-test",
        {ALEX, DREW, BOT},
    )

    # Fake Slack: looks up users.info, conversations_info reports archived.
    class _FakeSlack:
        def __init__(self) -> None:
            self.posts: list[dict[str, Any]] = []

        def chat_postMessage(self, **kwargs):
            self.posts.append(kwargs)
            return {"ok": True, "ts": "1700.0001", "channel": kwargs.get("channel")}

        def users_info(self, user: str):
            return {
                "ok": True,
                "user": {
                    "id": user, "name": "drew",
                    "profile": {"display_name": "Drew", "real_name": "Drew"},
                },
            }

        def conversations_info(self, channel: str):
            assert channel == ARCHIVED_ID  # verifies we actually check
            return {"ok": True, "channel": {"id": channel, "is_archived": True}}

    slack = _FakeSlack()
    event = {"channel": "D_OWNER_DM", "ts": "9.0", "thread_ts": "9.0"}

    result = share_handler.handle_share_request(
        event, slack, store,
        target_user_ids=[DREW], initiator=ALEX, now=900,
    )

    # NOT proposed_reuse — that's the regression we're guarding against.
    assert result == "proposed_create"
    text = slack.posts[0]["text"]
    assert "No matching channel" in text
    assert "Found existing channel" not in text

    pending = store.get_pending_share_decision(
        channel="D_OWNER_DM", thread_ts="9.0",
    )
    assert pending is not None
    assert pending["existing_channel_id"] is None

    # The archived row was also evicted, so future lookups won't match.
    assert find_channel_for_members(store, {ALEX, DREW, BOT}) is None
