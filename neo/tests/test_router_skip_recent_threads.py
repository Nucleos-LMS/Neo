"""Router gate: don't auto-fold a new top-level DM into a thread that
has recent in-flight or just-completed Neo activity.

Why this test exists:

  > "If I am in Thread A, and am waiting for a reply, and then I start
  > Thread B, and you think Thread B is a continuation of Thread A,
  > don't have the response of A then get posted in B."

Before this fix, the router would happily match a new top-level DM
against a candidate thread that Neo had posted in 9 minutes earlier,
fire the recall_summary flow, and tangle responses between threads.

After this fix, candidate threads whose ``last_seen_at`` is within
ROUTER_RECENT_ACTIVITY_WINDOW_SECS (default 900s = 15 min) are
filtered out of the candidate set BEFORE Haiku is asked. The
long-gap recall affordance ("oh yeah, that Acme thread from
yesterday") still works because old threads remain eligible.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock

HERE = Path(__file__).resolve().parent

from neo.channels.slack.bot import _route_incoming_dm, ROUTER_RECENT_ACTIVITY_WINDOW_SECS  # noqa: E402
from neo.core.storage import Store  # noqa: E402


def _fresh_store():
    fd, path = tempfile.mkstemp(suffix="-store.db")
    os.close(fd)
    store = Store(Path(path))
    return store, path


def _seed_thread(store, *, thread_ts: str, user_id: str, channel: str,
                 last_seen_at: int, summary: str | None = None):
    """Insert a row into the threads table with a specific last_seen_at."""
    with store._conn() as c:
        c.execute(
            """
            INSERT OR REPLACE INTO threads (
                thread_ts, session_uuid, channel_id, user_id,
                created_at, last_seen_at,
                last_topic_summary, msg_count, thread_kind
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                thread_ts, f"S-{thread_ts}", channel, user_id,
                last_seen_at, last_seen_at,
                summary, 1, "echo_dm",
            ),
        )


def _make_router_client():
    """Slack client mock that returns empty thread history (the router
    fetches recent messages per candidate; an empty list is fine for the
    gate test since the gate runs BEFORE the fetch)."""
    client = MagicMock()
    client.conversations_replies.return_value = {"messages": []}
    return client


def test_router_skips_candidate_with_recent_activity():
    """A candidate whose last_seen_at is inside the recent-activity
    window must be filtered out — when it's the ONLY candidate, the
    router returns action='new' without ever asking the model."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        recent_secs = ROUTER_RECENT_ACTIVITY_WINDOW_SECS - 60  # well inside
        _seed_thread(
            store,
            thread_ts="recent-thread-ts",
            user_id="UOWNER",
            channel="D0EXAMPLE01",
            last_seen_at=now - recent_secs,
            summary="Acme proposal pricing question",
        )

        # Patch the storage lookup the bot uses. ALWAYS restore the
        # attribute exactly as we found it (None vs missing) so later
        # tests don't see stray test-store state.
        from neo.channels.slack import bot
        had_attr = hasattr(bot, "store")
        original = getattr(bot, "store", None)
        bot.store = store
        try:
            decision = _route_incoming_dm(
                _make_router_client(),
                user_id="UOWNER",
                channel="D0EXAMPLE01",
                channel_type="im",
                text="Quick Acme pricing follow-up",
                new_thread_ts="brand-new-ts",
                now=now,
            )
        finally:
            if had_attr:
                bot.store = original
            else:
                delattr(bot, "store")

        assert decision.action == "new"
        assert decision.thread_ts is None
        assert "recent activity" in decision.reason
    finally:
        os.unlink(path)


def test_router_still_matches_cold_threads():
    """A candidate whose last_seen_at is OUTSIDE the recent-activity
    window must still flow through to the model. We don't want the gate
    to also kill the long-gap recall affordance — that's the whole point
    of the recall_summary feature."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        # 2 hours ago — well outside the 15-min window.
        cold_secs = ROUTER_RECENT_ACTIVITY_WINDOW_SECS + 60 * 60 * 2
        _seed_thread(
            store,
            thread_ts="cold-thread-ts",
            user_id="UOWNER",
            channel="D0EXAMPLE01",
            last_seen_at=now - cold_secs,
            summary="Acme proposal from yesterday",
        )

        # Stub the model call so we don't hit Haiku in tests. The exact
        # decision doesn't matter — we just need to prove the candidate
        # was forwarded (i.e., the gate didn't strip it).
        from neo.channels.slack import bot
        forwarded_candidates: list = []

        def stub_route_topic(text, candidates, **kwargs):
            forwarded_candidates.extend(candidates)
            from neo.core.topic_router import RouteDecision
            return RouteDecision(
                action="new", thread_ts=None, confidence=0.1, reason="stub",
            )

        had_store_attr = hasattr(bot, "store")
        original_store = getattr(bot, "store", None)
        original_route = bot.route_topic
        bot.store = store
        bot.route_topic = stub_route_topic
        try:
            _route_incoming_dm(
                _make_router_client(),
                user_id="UOWNER",
                channel="D0EXAMPLE01",
                channel_type="im",
                text="Picking up Acme — what did we land on?",
                new_thread_ts="brand-new-ts",
                now=now,
            )
        finally:
            bot.route_topic = original_route
            if had_store_attr:
                bot.store = original_store
            else:
                delattr(bot, "store")

        ts_set = {c["thread_ts"] for c in forwarded_candidates}
        assert "cold-thread-ts" in ts_set, (
            "cold threads (outside the recent-activity window) must remain "
            "eligible candidates; the gate must not over-filter."
        )
    finally:
        os.unlink(path)


def test_router_mixed_candidates_keeps_only_cold():
    """When the candidate set mixes recent + cold threads, the recent
    ones get filtered and the cold ones reach the model."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        _seed_thread(store, thread_ts="recent-ts",
                     user_id="UOWNER", channel="D0EXAMPLE01",
                     last_seen_at=now - 60,  # 1 min ago — recent
                     summary="just-finished Acme analysis")
        _seed_thread(store, thread_ts="cold-ts",
                     user_id="UOWNER", channel="D0EXAMPLE01",
                     last_seen_at=now - 60 * 60 * 4,  # 4 hours ago — cold
                     summary="Acme thread from this morning")

        from neo.channels.slack import bot
        forwarded: list = []

        def stub_route_topic(text, candidates, **kwargs):
            forwarded.extend(candidates)
            from neo.core.topic_router import RouteDecision
            return RouteDecision(
                action="new", thread_ts=None, confidence=0.1, reason="stub",
            )

        had_store_attr = hasattr(bot, "store")
        original_store = getattr(bot, "store", None)
        original_route = bot.route_topic
        bot.store = store
        bot.route_topic = stub_route_topic
        try:
            _route_incoming_dm(
                _make_router_client(),
                user_id="UOWNER",
                channel="D0EXAMPLE01",
                channel_type="im",
                text="another follow-up",
                new_thread_ts="brand-new-ts",
                now=now,
            )
        finally:
            bot.route_topic = original_route
            if had_store_attr:
                bot.store = original_store
            else:
                delattr(bot, "store")

        ts_set = {c["thread_ts"] for c in forwarded}
        assert "cold-ts" in ts_set
        assert "recent-ts" not in ts_set, (
            "thread with last_seen_at inside the recent-activity window "
            "must NOT be forwarded to the model — that's the back-to-back "
            "tangle bug."
        )
    finally:
        os.unlink(path)


def test_router_constant_is_reasonable():
    """The recent-activity window must be tight enough to catch back-
    to-back work but loose enough to leave long-gap recall intact. The
    spec calls for 15 min == 900s — pinned here so a future tweak is
    intentional, not accidental."""
    assert 5 * 60 <= ROUTER_RECENT_ACTIVITY_WINDOW_SECS <= 30 * 60, (
        "ROUTER_RECENT_ACTIVITY_WINDOW_SECS should sit between 5 and 30 "
        "minutes; outside that range the back-to-back-tangle gate either "
        "doesn't fire often enough or starts eating the long-gap recall."
    )
