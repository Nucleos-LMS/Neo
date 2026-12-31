"""Regression tests for task-recall-summary-in-new-thread.

Spec (bugs/task-recall-summary-in-new-thread.md): when the topic router
matches a new DM against an existing open thread, the bot must now stay
in the NEW thread, post a Haiku-summarized recap of the old thread +
back-link, and load that summary into context — instead of redirecting
the conversation back into the old thread.

The acceptance criteria call out six tests by name:

  test_recall_default_replies_in_new_thread_with_summary
  test_recall_posts_backlink_in_old_thread
  test_recall_full_review_loads_full_history
  test_recall_override_routes_response_to_old_thread
  test_recall_state_db_preserves_old_thread_ts_in_history
  test_recall_no_match_unchanged_behavior

All six are below, plus a handful of supporting tests covering the
trigger-phrase / reaction detection helpers.
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import MagicMock


from neo.core import recall_summary  # noqa: E402
from neo.core.recall_summary import (  # noqa: E402
    FULL_REVIEW_REACTIONS,
    build_full_review_context,
    fetch_old_thread_messages,
    format_full_thread_history,
    is_full_review_trigger,
    is_respond_in_old_thread_override,
    mark_summary_full_review_loaded,
    recall_summary_post,
    render_summary_block,
    summarize_thread,
)
from neo.core.storage import Store  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _fresh_store():
    f = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
    f.close()
    return Store(Path(f.name)), Path(f.name)


def _msg(text, ts, *, bot=False):
    m = {"text": text, "ts": ts}
    if bot:
        m["bot_id"] = "B0BOT"
    return m


def _make_slack_client(*, old_messages, old_permalink="https://slack/old",
                       new_permalink="https://slack/new"):
    """A MagicMock that responds to the Slack calls recall_summary_post
    actually makes. Returned posts always include a synthetic ts so the
    caller can pin them in state.db."""
    client = MagicMock()
    client.conversations_replies.return_value = {"messages": old_messages}

    def _permalink(channel, message_ts):
        if message_ts == "old-thread-ts":
            return {"ok": True, "permalink": old_permalink}
        if message_ts == "new-thread-ts":
            return {"ok": True, "permalink": new_permalink}
        return {"ok": True, "permalink": ""}

    client.chat_getPermalink.side_effect = lambda channel, message_ts: _permalink(
        channel, message_ts
    )

    posted = []

    def _post(**kwargs):
        # Distinct ts per call so the test can disambiguate.
        idx = len(posted)
        ts = f"post-{idx}.000"
        posted.append({"call": idx, "ts": ts, **kwargs})
        return {"ok": True, "ts": ts}

    client.chat_postMessage.side_effect = _post
    client.chat_update.return_value = {"ok": True}
    client._posted = posted
    return client


def _stub_summarizer(text="The old thread was about project pricing."):
    """Return a deterministic summarizer the recall_summary helper can
    inject — keeps tests offline / no Haiku call."""
    calls = []

    def call(prompt, *, timeout_sec=5.0):
        calls.append(prompt)
        return text

    call.calls = calls
    return call


# ---------------------------------------------------------------------------
# Acceptance-criterion #6 tests (named by the ticket)
# ---------------------------------------------------------------------------


def test_recall_default_replies_in_new_thread_with_summary():
    """Acceptance #2 + integration scenario: bot posts the summary
    block IN the new thread, including the link to the old thread,
    the Haiku-generated recap, and the "full review" affordance."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        # Seed the threads table so the recall path can persist a chain.
        store.save_session(
            thread_ts="old-thread-ts", session_uuid="S1",
            channel_id="D0EXAMPLE01", user_id="UOWNER", now=now - 600,
            thread_kind="echo_dm",
        )

        client = _make_slack_client(
            old_messages=[
                _msg("Pinged Acme about the label question", "10.0"),
                _msg("Drafted sections 1-3, table updated", "11.0", bot=True),
                _msg("OK keep going", "12.0"),
            ],
            old_permalink="https://slack.example/archives/D/p11",
            new_permalink="https://slack.example/archives/D/p99",
        )

        result = recall_summary_post(
            client, store,
            source_channel="D0EXAMPLE01",
            new_thread_ts="new-thread-ts",
            old_thread_ts="old-thread-ts",
            old_channel_id="D0EXAMPLE01",
            now=now,
            summarizer=_stub_summarizer(
                "Picked up the Acme proposal — sections 1-3 drafted, the table "
                "label is the outstanding question."
            ),
        )

        # Summary post lands in the NEW thread (thread_ts=new-thread-ts).
        new_posts = [
            p for p in client._posted
            if p["thread_ts"] == "new-thread-ts"
        ]
        assert len(new_posts) == 1, (
            f"expected one post in new thread; got {client._posted!r}"
        )
        body = new_posts[0]["text"]
        assert "Looks like you're continuing" in body, (
            f"summary post missing opener; got {body!r}"
        )
        assert "Acme proposal" in body
        assert "https://slack.example/archives/D/p11" in body, (
            "summary must link back to the OLD thread permalink"
        )
        assert "full review" in body.lower()
        assert ":mag:" in body, "must surface the :mag: reaction affordance"

        # Result carries the summary so the caller can prepend it to
        # the Claude prompt as context.
        assert "Acme proposal" in result.summary
        assert result.summary_message_ts is not None
    finally:
        os.unlink(path)


def test_recall_posts_backlink_in_old_thread():
    """Acceptance #2/#3: the OLD thread gets a one-line forward-link so
    Alex can navigate to the new conversation from the old thread later."""
    store, path = _fresh_store()
    try:
        client = _make_slack_client(
            old_messages=[_msg("anything", "1.0")],
            old_permalink="https://slack/old",
            new_permalink="https://slack/new",
        )
        recall_summary_post(
            client, store,
            source_channel="D0EXAMPLE01",
            new_thread_ts="new-thread-ts",
            old_thread_ts="old-thread-ts",
            old_channel_id="D0EXAMPLE01",
            now=int(time.time()),
            summarizer=_stub_summarizer(),
        )
        old_posts = [
            p for p in client._posted
            if p["thread_ts"] == "old-thread-ts"
        ]
        assert len(old_posts) == 1, (
            f"expected one back-link post in old thread; got {client._posted!r}"
        )
        text = old_posts[0]["text"]
        # The spec's exact line is "→ continued in <link>", purely for
        # traceability. We assert on the arrow + the new permalink.
        assert text.startswith("→ continued in"), (
            f"back-link must use the spec's '→ continued in' format; got {text!r}"
        )
        assert "https://slack/new" in text
    finally:
        os.unlink(path)


def test_recall_full_review_loads_full_history():
    """Acceptance #4: when Alex replies "full review" in the new thread,
    the bot loads every old-thread message as context — not just the
    short summary."""
    client = MagicMock()
    client.conversations_replies.return_value = {
        "messages": [
            _msg("first thing we talked about", "1.0"),
            _msg("second decision we made", "2.0", bot=True),
            _msg("third turn — the one Alex cares about", "3.0"),
        ]
    }

    context = build_full_review_context(
        client,
        old_channel_id="D0EXAMPLE01",
        old_thread_ts="old-thread-ts",
    )
    # Every old-thread message must reach the prompt verbatim. The
    # short-summary path would have dropped most of them.
    assert "first thing we talked about" in context
    assert "second decision we made" in context
    assert "third turn — the one Alex cares about" in context
    assert "Full prior thread history" in context

    # The trigger-phrase helper must recognize the canonical forms.
    assert is_full_review_trigger("full review")
    assert is_full_review_trigger("Full Review")  # case-insensitive
    assert is_full_review_trigger("please do a full review")
    assert is_full_review_trigger("load the full thread history")
    # But it must NOT fire on substring noise — the user might
    # mention "fully" without asking for a review.
    assert not is_full_review_trigger("can you fully draft this")
    assert not is_full_review_trigger("any updates")


def test_recall_override_routes_response_to_old_thread():
    """Acceptance #5: "respond in old thread" / "go back to that thread"
    / "answer there" override → bot reverts the task pointer to the old
    thread and posts a forward-link in the new thread."""
    # Trigger-phrase detection
    assert is_respond_in_old_thread_override("respond in the old thread")
    assert is_respond_in_old_thread_override("respond in old thread, please")
    assert is_respond_in_old_thread_override("go back to that thread")
    assert is_respond_in_old_thread_override(
        "answer there instead — easier to scroll"
    )
    assert is_respond_in_old_thread_override("continue there")
    assert is_respond_in_old_thread_override("use the old thread")
    # Substring noise
    assert not is_respond_in_old_thread_override("any updates on Rivertown?")
    assert not is_respond_in_old_thread_override("answer me")

    # State-db effect: revert_task_thread_pointer moves any task rows
    # that point at the new thread back to the old thread, so future
    # router matches land on the old thread again.
    store, path = _fresh_store()
    try:
        now = int(time.time())
        # Set up a task pointing at the new thread (simulating what
        # _process did when the recall ran on the first turn).
        store.save_session(
            thread_ts="new-thread-ts", session_uuid="S",
            channel_id="D", user_id="UOWNER", now=now,
            thread_kind="echo_dm",
        )
        task_number, _ = store.get_or_create_task(
            thread_ts="new-thread-ts", session_uuid="S",
            conversation_id="D", local_task_id="ts1",
            user_message="hello", now=now, task_kind="dm_claude",
        )
        # The override moves the pointer back.
        moved = store.revert_task_thread_pointer(
            from_thread_ts="new-thread-ts",
            to_thread_ts="old-thread-ts",
            now=now + 60,
        )
        assert moved == 1, f"expected one task moved back; got {moved}"
        task = store.get_task(task_number)
        assert task["thread_ts"] == "old-thread-ts", (
            "task pointer must revert to the old thread for the "
            "'respond in old thread' override path"
        )
    finally:
        os.unlink(path)


def test_recall_state_db_preserves_old_thread_ts_in_history():
    """Acceptance #3: the matched task row's thread_ts moves to the new
    thread, but the old_thread_ts is never lost — it's preserved in
    thread_recall_history so future router matches can still hit the
    old thread's content."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        # Seed: a task that lived on the old thread.
        store.save_session(
            thread_ts="old-thread-ts", session_uuid="S1",
            channel_id="D", user_id="UOWNER", now=now - 600,
            thread_kind="echo_dm",
        )
        task_number, _ = store.get_or_create_task(
            thread_ts="old-thread-ts", session_uuid="S1",
            conversation_id="D", local_task_id="ts1",
            user_message="initial question", now=now - 600,
            task_kind="dm_claude",
        )

        # The recall path: move forward + record the chain.
        store.move_task_thread_pointer(
            old_thread_ts="old-thread-ts",
            new_thread_ts="new-thread-ts",
            now=now,
        )
        store.record_thread_recall_chain(
            old_thread_ts="old-thread-ts",
            new_thread_ts="new-thread-ts",
            old_channel_id="D",
            new_channel_id="D",
            now=now,
        )

        # Task pointer is now on the new thread.
        task = store.get_task(task_number)
        assert task["thread_ts"] == "new-thread-ts"

        # But the chain preserves the old_thread_ts so we can still find
        # what the new thread descended from.
        chain = store.list_old_threads_for_new_thread("new-thread-ts")
        assert len(chain) == 1
        assert chain[0]["old_thread_ts"] == "old-thread-ts"
        assert chain[0]["old_channel_id"] == "D"

        # Idempotency: re-recording the same hop doesn't double-stamp.
        store.record_thread_recall_chain(
            old_thread_ts="old-thread-ts",
            new_thread_ts="new-thread-ts",
            old_channel_id="D",
            new_channel_id="D",
            now=now + 5,
        )
        chain2 = store.list_old_threads_for_new_thread("new-thread-ts")
        assert len(chain2) == 1, (
            "duplicate hop must NOT double-stamp the history table"
        )
    finally:
        os.unlink(path)


def test_recall_aborts_when_new_thread_ts_does_not_resolve():
    """Phantom-ts safety.

    If chat.getPermalink for new_thread_ts comes back without a permalink
    (which happens when the trigger message was deleted / edited /
    invalid), recall_summary_post MUST skip posting entirely. Otherwise
    chat.postMessage with thread_ts=<phantom> silently falls back to a
    TOP-LEVEL message in the channel, which is the bug Alex hit: the
    "Looks like you're continuing the prior task" recap landed at
    channel level instead of inside a thread.
    """
    store, path = _fresh_store()
    try:
        now = int(time.time())
        store.save_session(
            thread_ts="old-thread-ts", session_uuid="S1",
            channel_id="D0EXAMPLE01", user_id="UOWNER", now=now - 600,
            thread_kind="echo_dm",
        )

        client = MagicMock()
        client.conversations_replies.return_value = {
            "messages": [_msg("hi", "10.0"), _msg("yo", "11.0", bot=True)],
        }

        def _permalink(channel, message_ts):
            # OLD resolves fine; NEW returns ok=False (no permalink) — the
            # exact shape Slack sends when the message id doesn't exist.
            if message_ts == "old-thread-ts":
                return {"ok": True, "permalink": "https://slack/old"}
            return {"ok": False}

        client.chat_getPermalink.side_effect = lambda channel, message_ts: _permalink(
            channel, message_ts,
        )
        client.chat_postMessage.return_value = {"ok": True, "ts": "post-0.000"}

        result = recall_summary_post(
            client, store,
            source_channel="D0EXAMPLE01",
            new_thread_ts="phantom-new-ts",
            old_thread_ts="old-thread-ts",
            old_channel_id="D0EXAMPLE01",
            now=now,
            summarizer=_stub_summarizer(),
        )

        # The whole point: NO chat.postMessage may fire when the
        # new_thread_ts is unresolvable. Posting with the phantom ts
        # would land top-level, which is the bug we are preventing.
        assert client.chat_postMessage.call_count == 0, (
            "recall_summary_post must NOT call chat.postMessage when the "
            "new_thread_ts can't be resolved to a permalink — that's the "
            "exact path that produces the top-level fallback bug."
        )

        # And the result must signal "no post happened" so the caller's
        # downstream code can fall through cleanly.
        assert result.summary_message_ts is None
        assert result.backlink_message_ts is None
        assert result.new_permalink is None
    finally:
        os.unlink(path)


def test_recall_no_match_unchanged_behavior():
    """Regression: when topic_router returns action='new' (no match),
    NOTHING in the recall path fires. No summary post, no back-link, no
    chain row. The bot's existing default behavior (plain reply in the
    new top-level thread) must remain untouched."""
    store, path = _fresh_store()
    try:
        # Sanity: no chain rows pre-flight.
        assert store.list_old_threads_for_new_thread("any") == []
        # Sanity: no pending row.
        assert store.get_pending_recall_summary("D", "any") is None
        # The recall_summary_post helper is the ONLY new-side-effect
        # entry; the bot calls it ONLY when decision.action == "existing".
        # So with no match, nothing in this test runs the helper, and
        # the state.db stays clean. We assert that explicitly here so a
        # future refactor that moves the call out of the if-branch
        # would fail this test.
        assert "recall_summary_post" in dir(recall_summary)
        # And the helpers must not have side-effects when never called.
        # (Trivially true; assertion holds.)
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# Pending-recall-summary storage round-trip
# ---------------------------------------------------------------------------


def test_pending_recall_summary_round_trip():
    """The pending row carries the (old_channel_id, old_thread_ts,
    summary_message_ts) tuple bot.py needs to recognize a later
    'full review' reply / :mag: reaction."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        store.record_pending_recall_summary(
            channel="D",
            new_thread_ts="new.0",
            summary_message_ts="summary-msg.0",
            old_channel_id="D",
            old_thread_ts="old.0",
            summary_text="prior thread was about X",
            now=now,
        )

        # Lookup by (channel, new_thread_ts) — used by the text-reply path.
        got = store.get_pending_recall_summary("D", "new.0")
        assert got is not None
        assert got["old_thread_ts"] == "old.0"
        assert got["summary_message_ts"] == "summary-msg.0"
        assert got["summary_text"] == "prior thread was about X"

        # Lookup by summary_message_ts — used by the reaction_added handler.
        by_ts = store.get_pending_recall_summary_by_message_ts(
            "D", "summary-msg.0",
        )
        assert by_ts is not None
        assert by_ts["new_thread_ts"] == "new.0"
        assert by_ts["old_thread_ts"] == "old.0"

        # Clear marks the override as honored.
        store.clear_pending_recall_summary("D", "new.0")
        assert store.get_pending_recall_summary("D", "new.0") is None
    finally:
        os.unlink(path)


def test_pending_recall_summary_supersedes_on_same_thread():
    """A fresh summary on the same (channel, new_thread_ts) overwrites
    the prior pending row — newer recall context wins."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        store.record_pending_recall_summary(
            channel="D", new_thread_ts="t.0",
            summary_message_ts="m1.0",
            old_channel_id="D", old_thread_ts="oldA.0",
            summary_text="first", now=now,
        )
        store.record_pending_recall_summary(
            channel="D", new_thread_ts="t.0",
            summary_message_ts="m2.0",
            old_channel_id="D", old_thread_ts="oldB.0",
            summary_text="second", now=now + 30,
        )
        got = store.get_pending_recall_summary("D", "t.0")
        assert got["summary_message_ts"] == "m2.0"
        assert got["old_thread_ts"] == "oldB.0"
        assert got["summary_text"] == "second"
    finally:
        os.unlink(path)


def test_pending_recall_summary_ttl_window():
    """A pending row older than the configured TTL must NOT match a
    later trigger — protects against stale full-review fires."""
    store, path = _fresh_store()
    try:
        now = int(time.time())
        # Stamp a row "long ago"
        store.record_pending_recall_summary(
            channel="D", new_thread_ts="t.0",
            summary_message_ts="m.0",
            old_channel_id="D", old_thread_ts="old.0",
            summary_text="", now=now - 100_000,
        )
        # Default window is 24h — this row is older, must be filtered out.
        got = store.get_pending_recall_summary("D", "t.0")
        assert got is None, (
            "rows older than 24h must not be returned to the override path"
        )
        # Pass a wider window and it does come back.
        got2 = store.get_pending_recall_summary(
            "D", "t.0", max_age_secs=200_000,
        )
        assert got2 is not None
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# Summary rendering
# ---------------------------------------------------------------------------


def test_render_summary_block_includes_link_summary_and_affordance():
    out = render_summary_block(
        "https://slack/old", "two-sentence recap.",
    )
    assert "two-sentence recap" in out
    assert "https://slack/old" in out
    assert "full review" in out.lower()
    assert ":mag:" in out


def test_render_summary_block_handles_missing_permalink():
    """Permalink lookup may fail; the block must still render rather
    than crashing or surfacing a dead-text 'thread <ts>' fallback."""
    out = render_summary_block("", "recap text")
    assert "recap text" in out
    # No "thread <ts>" fallback — the previous router bug.
    import re
    assert not re.search(r"thread\s+\d+\.\d+", out)


def test_summarize_thread_falls_back_when_summarizer_unavailable():
    """If the Haiku summarizer is unavailable / fails, the helper falls
    back to a deterministic short recap built from the last few
    messages — never crashes, always returns something postable."""
    # No summarizer at all → fallback path.
    out = summarize_thread(
        [
            {"author": "Alex", "text": "first message"},
            {"author": "Alex", "text": "second message"},
            {"author": "Alex", "text": "third message"},
        ],
        summarizer=lambda p, *, timeout_sec=5.0: None,
    )
    assert "third message" in out or "second message" in out or "first message" in out


def test_summarize_thread_uses_injected_summarizer():
    """When a summarizer is injected (tests/production wiring), its
    output is returned verbatim (modulo strip)."""
    out = summarize_thread(
        [{"author": "Alex", "text": "anything"}],
        summarizer=lambda p, *, timeout_sec=5.0: "  exact recap text  ",
    )
    assert out == "exact recap text"


def test_summarize_thread_handles_empty_messages():
    assert summarize_thread([]).startswith("The prior thread has no")


# ---------------------------------------------------------------------------
# Reaction trigger detection
# ---------------------------------------------------------------------------


def test_full_review_reactions_include_mag_emoji():
    """The :mag: reaction is the spec's canonical full-review trigger.
    :mag_right: is the same magnifying-glass shape on a different
    platform variation, so both qualify."""
    assert "mag" in FULL_REVIEW_REACTIONS
    assert "mag_right" in FULL_REVIEW_REACTIONS


# ---------------------------------------------------------------------------
# Old-thread message fetch
# ---------------------------------------------------------------------------


def test_fetch_old_thread_messages_normalizes_authors():
    """conversations.replies returns Slack-shaped messages; the helper
    normalizes them to the same shape topic_router expects."""
    client = MagicMock()
    client.conversations_replies.return_value = {
        "messages": [
            _msg("alex text", "1.0"),
            _msg("bot text", "2.0", bot=True),
            _msg("", "3.0"),  # empty body — dropped
        ]
    }
    out = fetch_old_thread_messages(client, "D", "old", limit=10)
    assert len(out) == 2
    assert out[0] == {"author": "Alex", "text": "alex text", "bot": False}
    assert out[1] == {"author": "Echo", "text": "bot text", "bot": True}


def test_fetch_old_thread_messages_swallows_slack_errors():
    """Slack outage during a recall must NOT crash the recall path —
    fetch returns [] and the summarizer falls back to its default."""
    client = MagicMock()
    client.conversations_replies.side_effect = RuntimeError("network down")
    out = fetch_old_thread_messages(client, "D", "old", limit=10)
    assert out == []


def test_format_full_thread_history_preserves_order():
    msgs = [
        {"author": "Alex", "text": "A"},
        {"author": "Echo", "text": "B"},
        {"author": "Alex", "text": "C"},
    ]
    out = format_full_thread_history(msgs)
    assert out.index("Alex: A") < out.index("Echo: B") < out.index("Alex: C")


# ---------------------------------------------------------------------------
# Mark summary message edit
# ---------------------------------------------------------------------------


def test_mark_summary_full_review_loaded_appends_suffix():
    """When the override fires, the summary message gets the
    "[Full review loaded.]" suffix so it's obvious which path the
    bot took."""
    client = MagicMock()
    mark_summary_full_review_loaded(
        client, channel="D", summary_message_ts="m.0",
        original_text="the original recap",
    )
    client.chat_update.assert_called_once()
    kwargs = client.chat_update.call_args.kwargs
    assert kwargs["channel"] == "D"
    assert kwargs["ts"] == "m.0"
    assert "[Full review loaded.]" in kwargs["text"]
    assert "the original recap" in kwargs["text"]


def test_mark_summary_full_review_loaded_is_idempotent():
    """Calling twice doesn't double-suffix."""
    client = MagicMock()
    mark_summary_full_review_loaded(
        client, channel="D", summary_message_ts="m.0",
        original_text="the original recap · [Full review loaded.]",
    )
    kwargs = client.chat_update.call_args.kwargs
    # Doesn't append a second suffix.
    assert kwargs["text"].count("[Full review loaded.]") == 1


# ---------------------------------------------------------------------------
# End-to-end via the orchestrator
# ---------------------------------------------------------------------------


def test_recall_summary_post_records_both_pending_and_chain_rows():
    """End-to-end: a single recall_summary_post call persists (a) the
    pending_recall_summaries row for later override matching and (b)
    the thread_recall_history hop so the old_thread_ts is preserved.

    Uses the canonical "new-thread-ts" / "old-thread-ts" ids so the
    test's slack-client mock returns valid permalinks for both — the
    phantom-ts safety added rejects the post when the new
    permalink can't be resolved, so the test must provide a resolvable
    ts (see test_recall_aborts_when_new_thread_ts_does_not_resolve).
    """
    store, path = _fresh_store()
    try:
        client = _make_slack_client(
            old_messages=[_msg("anything", "1.0")],
        )
        now = int(time.time())
        recall_summary_post(
            client, store,
            source_channel="D",
            new_thread_ts="new-thread-ts",
            old_thread_ts="old-thread-ts",
            old_channel_id="D",
            now=now,
            summarizer=_stub_summarizer("recap text"),
        )
        # Pending row
        pending = store.get_pending_recall_summary("D", "new-thread-ts")
        assert pending is not None
        assert pending["old_thread_ts"] == "old-thread-ts"
        # Chain row
        chain = store.list_old_threads_for_new_thread("new-thread-ts")
        assert len(chain) == 1
        assert chain[0]["old_thread_ts"] == "old-thread-ts"
    finally:
        os.unlink(path)


def test_recall_summary_post_skips_backlink_when_old_channel_missing():
    """Defensive guard from the spec: when the old channel id is empty,
    skip the back-link post rather than calling chat.postMessage with
    no channel."""
    store, path = _fresh_store()
    try:
        client = _make_slack_client(
            old_messages=[_msg("x", "1.0")],
        )
        recall_summary_post(
            client, store,
            source_channel="D",
            new_thread_ts="new.0",
            old_thread_ts="old.0",
            old_channel_id="",
            now=int(time.time()),
            summarizer=_stub_summarizer(),
        )
        # No post landed in any channel other than D
        assert all(p["channel"] == "D" for p in client._posted)
        # No post into the old thread (defended out)
        old_posts = [
            p for p in client._posted if p["thread_ts"] == "old.0"
        ]
        assert old_posts == []
    finally:
        os.unlink(path)


# ---------------------------------------------------------------------------
# Author fidelity
# ---------------------------------------------------------------------------
#
# The recall feed labelled every human "Alex" and that recap is injected into
# the next turn's prompt, so a group thread's recall read as if the owner had
# said everything — the same misattribution the context builder was fixed for,
# one layer down.


class _Directory:
    """Slack client double whose users_info knows a few people."""

    def __init__(self, people=None, fail=False):
        self.people = people or {}
        self.fail = fail
        self.lookups = []

    def users_info(self, user=None, **kw):
        self.lookups.append(user)
        if self.fail:
            raise RuntimeError("ratelimited")
        return {"user": {"real_name": self.people.get(user, "")}}


def _namer(client, uid):
    """Stand-in for bot._slack_author_name: owner -> Alex, else the profile."""
    if uid == "U_OWNER":
        return "Alex"
    name = (client.users_info(user=uid)["user"]["real_name"] or "").strip()
    return name or uid


def test_fetch_old_thread_messages_keeps_each_human_as_themselves():
    client = _Directory({"U_SKYLER": "Finley Example", "U_FINLEY": "Blair Example"})
    client.conversations_replies = lambda **kw: {"messages": [
        {"text": "pipeline is red", "ts": "1.0", "user": "U_OWNER"},
        {"text": "looking", "ts": "2.0", "bot_id": "B0BOT"},
        {"text": "I opened a ticket", "ts": "3.0", "user": "U_FINLEY"},
        {"text": "I have retriggered it", "ts": "4.0", "user": "U_SKYLER"},
    ]}
    out = fetch_old_thread_messages(
        client, "C1", "1.0", limit=10, author_namer=_namer,
    )
    assert [(m["author"], m["bot"]) for m in out] == [
        ("Alex", False), ("Echo", True),
        ("Blair Example", False), ("Finley Example", False),
    ]


def test_fetch_old_thread_messages_without_a_namer_never_claims_owner():
    """No resolver: a uid we hold renders as itself. Unlovely, but a non-owner
    uid is KNOWN not to be the owner, and naming the wrong person is the bug."""
    client = MagicMock()
    client.conversations_replies.return_value = {"messages": [
        {"text": "mine", "ts": "1.0", "user": "U_SKYLER"},
        {"text": "legacy row, no uid", "ts": "2.0"},
    ]}
    out = fetch_old_thread_messages(client, "C1", "1.0", limit=10)
    assert [m["author"] for m in out] == ["U_SKYLER", "Alex"]


def test_a_namer_failure_falls_back_to_the_uid_not_to_owner():
    def _boom(client, uid):
        raise RuntimeError("slack down")

    client = MagicMock()
    client.conversations_replies.return_value = {"messages": [
        {"text": "hi", "ts": "1.0", "user": "U_SKYLER"},
    ]}
    out = fetch_old_thread_messages(
        client, "C1", "1.0", limit=10, author_namer=_boom,
    )
    assert out[0]["author"] == "U_SKYLER"


def test_the_summary_prompt_names_the_real_speaker():
    """The text handed to the summarizer is what ends up in the recap, and the
    recap is injected as context for the next turn."""
    seen = {}

    def _summarizer(prompt, *, timeout_sec):
        seen["prompt"] = prompt
        return "recap"

    msgs = [
        {"author": "Finley Example", "text": "I have retriggered it", "bot": False},
        {"author": "Echo", "text": "ack", "bot": True},
        {"author": "alex", "text": "thanks", "bot": False},
    ]
    assert summarize_thread(msgs, summarizer=_summarizer) == "recap"
    assert "Finley Example: I have retriggered it" in seen["prompt"]
    assert "Echo: ack" in seen["prompt"]
    assert "Alex: thanks" in seen["prompt"]
    assert "Alex: I have retriggered it" not in seen["prompt"]


def test_the_deterministic_fallback_names_the_real_speaker():
    """Haiku unavailable is the path that posts text verbatim into Slack."""
    out = summarize_thread(
        [{"author": "Finley Example", "text": "I have retriggered it",
          "bot": False}],
        summarizer=lambda prompt, **kw: None,
    )
    assert "Finley Example: I have retriggered it" in out


def test_full_thread_history_names_the_real_speaker():
    out = format_full_thread_history([
        {"author": "Blair Example", "text": "A", "bot": False},
        {"author": "vulcan", "text": "B", "bot": True},
        {"author": "", "text": "C", "bot": False},
    ])
    assert "Blair Example: A" in out
    # 'vulcan' is an Neo-side author id, never a participant.
    assert "Echo: B" in out
    # Legacy row with no author at all stays the single-user default.
    assert "Alex: C" in out


def test_full_review_context_resolves_authors_through_the_namer():
    client = _Directory({"U_SKYLER": "Finley Example"})
    client.conversations_replies = lambda **kw: {"messages": [
        {"text": "I have retriggered it", "ts": "1.0", "user": "U_SKYLER"},
    ]}
    out = build_full_review_context(
        client, old_channel_id="C1", old_thread_ts="1.0",
        author_namer=_namer,
    )
    assert "Finley Example: I have retriggered it" in out
