"""Local cache of Slack channel ↔ member set, for share-thread routing.

Shipped (share-1). Foundational for the share / forward /
judgment-rules tickets: when the super admin says "@neo add @harper to this
thread", the bot needs to know whether a channel with exactly
{the super admin, a member, Bot} already exists, *without* listing every channel
the bot is in on every message. The local SQLite index is the cache;
Slack is the source of truth — we refresh at boot and on
channel_*/member_* events.

This module is intentionally small and side-effect-free at import time
so it can be exercised from tests with a mocked Slack client.
"""
from __future__ import annotations

import hashlib
import logging
import time
from typing import Iterable

log = logging.getLogger(__name__)


def members_hash(user_ids: Iterable[str]) -> str:
    """Stable, order-independent hash of a member set.

    sha256 of the sorted, comma-joined user_ids, truncated to 32 hex
    chars (128 bits — plenty of collision headroom for the at-most-
    a-few-thousand channels a Slack workspace tends to have, while
    keeping the PRIMARY KEY compact).

    Empty sets hash to a fixed value rather than raising — callers
    treat that as "no channel could match this anyway" naturally.
    Duplicate user_ids in the iterable are deduped by the underlying
    set, so passing a list with a repeat doesn't change the hash.
    """
    uniq = sorted({u for u in user_ids if u})
    joined = ",".join(uniq).encode()
    return hashlib.sha256(joined).hexdigest()[:32]


def find_channel_for_members(
    store, members: Iterable[str], *, slack_client=None,
) -> dict | None:
    """Look up a cached channel with exactly this member set.

    Returns a dict with `channel_id`, `channel_type`, `channel_name`,
    `last_active_at` (all may be None on the type/name fields), or
    None if no channel matches. The empty-set case always returns
    None — there is no channel with zero members in Slack.

    When `slack_client` is provided, the candidate is re-verified
    against Slack's `conversations.info` and treated as a miss (with
    eviction from the local index) if `is_archived` is True. This
    protects the share-thread dedup from forwarding into a tomb when
    the index lags an archive event — see share-6.
    """
    members_set = {u for u in members if u}
    if not members_set:
        return None
    hit = store.get_channel_by_member_hash(members_hash(members_set))
    if not hit or slack_client is None:
        return hit
    channel_id = hit.get("channel_id")
    if not channel_id:
        return hit
    info = getattr(slack_client, "conversations_info", None)
    if not callable(info):
        return hit
    try:
        resp = info(channel=channel_id)
    except Exception as e:
        # On info failure we leave the hit in place — the post that
        # follows will surface a loud error if the channel is in fact
        # archived. The alternative (return None on every transient
        # SDK hiccup) would mint duplicate channels.
        log.warning(
            "find_channel_for_members: conversations_info(%s) failed (%s); "
            "returning cached hit and letting downstream call surface state",
            channel_id, e,
        )
        return hit
    ch = (resp or {}).get("channel") or {}
    if ch.get("is_archived"):
        log.info(
            "find_channel_for_members: %s is archived in Slack; evicting "
            "from local index and treating as no-match",
            channel_id,
        )
        try:
            store.forget_channel(channel_id)
        except Exception:
            log.exception("forget_channel(%s) failed during archived eviction", channel_id)
        return None
    return hit


def index_channel(
    store,
    channel_id: str,
    channel_type: str | None,
    channel_name: str | None,
    member_ids: Iterable[str],
    *,
    added_by: str | None = None,
    now: int | None = None,
) -> str:
    """Stash a (channel, members) mapping for fast lookup. Returns the
    members_hash actually written so callers can sanity-check.

    Both tables (channel_member_set and channel_membership) are
    updated in a single transaction inside Store.upsert_channel_member_set
    — if the member set changes (a member leaves), the prior row for
    this channel_id is dropped and a new hash takes its place atomically.
    """
    members_set = {u for u in member_ids if u}
    h = members_hash(members_set)
    ts = now if now is not None else int(time.time())
    store.upsert_channel_member_set(
        channel_id=channel_id,
        channel_type=channel_type,
        channel_name=channel_name,
        members_hash=h,
        last_active_at=ts,
        member_ids=members_set,
        added_by=added_by,
    )
    return h


def _classify_channel(ch: dict) -> str:
    """Map a Slack conversations.list channel object → our channel_type tag."""
    if ch.get("is_im"):
        return "im"
    if ch.get("is_mpim"):
        return "mpim"
    return "private_channel"


def refresh_index_from_slack(store, slack_client, *, page_limit: int = 200) -> int:
    """One-shot sync: list every channel the bot can see, fetch members,
    upsert into the local index. Returns count of channels indexed.

    Called at boot (bot.py::main) and from a periodic re-sync. The
    Slack SDK paginates conversations.list via response_metadata.next_cursor;
    we walk every page so the index covers everything the bot is in.

    `slack_client` may be the slack_sdk WebClient *or* a Bolt
    `app.client` — both expose conversations_list / conversations_members
    with identical kwargs. Pagination for conversations.members uses the
    same cursor pattern; we walk it too so large MPIMs / channels are
    fully captured.
    """
    count = 0
    cursor = ""
    while True:
        resp = slack_client.conversations_list(
            types="im,mpim,private_channel",
            limit=page_limit,
            cursor=cursor,
        )
        for ch in resp.get("channels", []):
            channel_id = ch.get("id")
            if not channel_id:
                continue
            try:
                members = _fetch_all_members(slack_client, channel_id, page_limit)
            except Exception as e:
                # One bad channel shouldn't kill the whole refresh — log
                # and move on. The next refresh will retry it.
                log.warning(
                    "refresh_index_from_slack: skipping %s (members fetch failed: %s)",
                    channel_id, e,
                )
                continue
            index_channel(
                store,
                channel_id,
                _classify_channel(ch),
                ch.get("name", ""),
                members,
            )
            count += 1
        cursor = (resp.get("response_metadata") or {}).get("next_cursor", "") or ""
        if not cursor:
            break
    return count


def _fetch_all_members(slack_client, channel_id: str, page_limit: int) -> set[str]:
    """Walk conversations.members pagination and return the full set."""
    out: set[str] = set()
    cursor = ""
    while True:
        resp = slack_client.conversations_members(
            channel=channel_id,
            limit=page_limit,
            cursor=cursor,
        )
        out.update(resp.get("members", []) or [])
        cursor = (resp.get("response_metadata") or {}).get("next_cursor", "") or ""
        if not cursor:
            break
    return out


def on_member_joined(
    store, channel_id: str, user_id: str, *, added_by: str | None = None,
    now: int | None = None,
) -> None:
    """Apply a member_joined_channel event. Rehashes the channel's
    member set so find_channel_for_members reflects the new membership.

    Designed to be safe under load: if we somehow miss the event, the
    next refresh_index_from_slack will repair the index from Slack.
    """
    ts = now if now is not None else int(time.time())
    store.upsert_channel_membership(channel_id, user_id, added_by=added_by, added_at=ts)
    _rehash_channel(store, channel_id, ts)


def on_member_left(store, channel_id: str, user_id: str, *, now: int | None = None) -> None:
    """Apply a member_left_channel event."""
    ts = now if now is not None else int(time.time())
    store.remove_channel_membership(channel_id, user_id)
    _rehash_channel(store, channel_id, ts)


def on_channel_left(store, channel_id: str) -> None:
    """Bot left / was kicked: drop everything we knew about the channel."""
    store.forget_channel(channel_id)


def archive_channel(store, slack_client, channel_id: str) -> dict:
    """Archive `channel_id` in Slack AND evict it from the local index
    in one call. Use this anywhere Neo itself initiates an archive
    (cleanup tools, future archive_channel TOOL_CALL, etc.) so the
    channel-membership index can't keep matching a tomb.

    The eviction runs in a `finally` so a Slack API failure doesn't
    leave the index in a state where the channel could still match a
    later share-flow dedup. Returns the Slack API response.

    share-6: The original failure was archive happening
    via the Slack MCP, which bypasses this function — the
    `find_channel_for_members(..., slack_client=...)` re-check is the
    backstop for that path. This wrapper handles the in-process case.
    """
    try:
        return slack_client.conversations_archive(channel=channel_id)
    finally:
        try:
            store.forget_channel(channel_id)
        except Exception:  # pragma: no cover — defensive
            log.exception(
                "archive_channel: forget_channel(%s) failed after archive",
                channel_id,
            )


def _rehash_channel(store, channel_id: str, now: int) -> None:
    """Recompute the member-set hash for a channel after a join/leave.

    Pulls the current (post-mutation) member set out of channel_membership
    and re-upserts the channel_member_set row so the hash matches reality.
    If the post-mutation set is empty, we drop the row — an empty set
    isn't meaningful for lookup.
    """
    members = store.list_channel_members(channel_id)
    if not members:
        store.forget_channel(channel_id)
        return
    # Preserve channel_type / channel_name from the existing row if we
    # have one — single-member events don't carry that metadata.
    existing = None
    with store._conn() as c:
        row = c.execute(
            """
            SELECT channel_type, channel_name FROM channel_member_set
            WHERE channel_id = ?
            """,
            (channel_id,),
        ).fetchone()
        if row:
            existing = {"channel_type": row[0], "channel_name": row[1]}
    store.upsert_channel_member_set(
        channel_id=channel_id,
        channel_type=(existing or {}).get("channel_type"),
        channel_name=(existing or {}).get("channel_name"),
        members_hash=members_hash(members),
        last_active_at=now,
        member_ids=members,
    )
