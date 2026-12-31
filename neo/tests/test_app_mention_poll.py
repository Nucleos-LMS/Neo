"""Regression tests for the app_mention-poll fallback
(ticket: app-mention-poll-fallback).

The failure this covers: someone @mentions Neo in a public channel and
socket-mode silently drops the ``app_mention`` event, so no ``incoming`` log
fires and Neo never replies.
dm-poll only covers im / mpim / private_channel and would not catch a
dropped public-channel mention.

Pins the contract:
  1. The poller scans public + private channels Neo is a member of
     (``is_member`` true) — never auto-joins anything new.
  2. Channel-discovery refresh happens every 30 min so new invites get
     picked up without a restart.
  3. Only messages containing ``<@BOT_USER_ID>`` in text are dispatched
     — ambient channel chatter is left alone.
  4. Bot's own messages (bot_id / subtype=bot_message / user==bot) are
     never re-dispatched.
  5. The shared dedup ledger from dm-poll-dedup-with-socket-mode gates
     dispatch so socket-mode + this poll can't both fire on the same
     mention.
  6. main() boots the poller before SocketModeHandler.start().
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock



def _bot_source() -> str:
    return (Path(__file__).resolve().parents[2] / "neo/channels/slack/bot.py").read_text()


# ----- Functional tests against _app_mention_poll_scan_channel ------------


BOT_USER_ID = "UEXAMPLEBOT"  # matches default in bot.py
PUBLIC_CH = "C0EXAMPLEAC"    # Drew/Alex/bot shared channel from the ticket
DREW = "U0EXAMPLEAB"


def _fake_history_resp(messages):
    """Build a conversations.history-shaped dict for the mock client."""
    return {"ok": True, "messages": list(messages), "has_more": False}


def _claim_fn_factory(processed: set[tuple[str, str]]):
    """Build a stub ``_try_claim_event`` that mirrors the production
    contract: returns True when the (channel, ts) is unseen (caller
    proceeds), False when already claimed (caller skips). The closure
    keeps state so successive calls in one test interact correctly.
    """
    def _claim(event, *, ingest_path: str) -> bool:
        key = (event.get("channel", ""), event.get("ts", ""))
        if key in processed:
            return False
        processed.add(key)
        return True
    return _claim


def test_app_mention_poll_picks_up_dropped_mention():
    """Mock conversations.history returning Drew's mention →
    process_fn must be invoked with a synthetic event carrying the
    channel id, channel_type, text, user, and ts. This is the exact
    failure mode the ticket calls out: socket-mode dropped the
    app_mention, the poll picks it up, ``incoming`` log fires from
    ``_process``."""
    from neo.channels.slack import bot as bot_mod
    msg = {
        "ts": "1700006000.006100",
        "user": DREW,
        "text": f"<@{BOT_USER_ID}> can you please pull "
                "the Acme report?",
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    new_last_ts, dispatch_count = bot_mod._app_mention_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
    )

    assert dispatch_count == 1, (
        "the mention must trigger exactly one dispatch — otherwise the "
        "ticket's acceptance criterion (an `incoming` log within 60-120s) "
        "isn't satisfied"
    )
    assert len(dispatched) == 1
    evt = dispatched[0]
    # Synthetic event must look enough like a real Slack message event
    # that _process can handle it (it reads channel, channel_type, ts,
    # user, text via _extract_text_from_event).
    assert evt["channel"] == PUBLIC_CH
    assert evt["channel_type"] == "public_channel"
    assert evt["ts"] == "1700006000.006100"
    assert evt["user"] == DREW
    assert f"<@{BOT_USER_ID}>" in evt["text"]
    # Cursor must advance so the next tick doesn't re-process this ts.
    assert new_last_ts == float(msg["ts"])
    # And conversations.history was called with the right oldest cursor.
    call_kwargs = client.conversations_history.call_args.kwargs
    assert call_kwargs["channel"] == PUBLIC_CH
    assert call_kwargs["oldest"] == "0.0"


def test_app_mention_poll_skips_bot_self_messages():
    """Neo's own posts (bot_id stamped, subtype=bot_message, OR
    user==BOT_USER_ID) must never re-trigger the poll. Otherwise every
    reply the bot posts that happens to echo its own user id (the
    @-mention header common in shortcut-forwarded threads) would loop
    the poller back into _process. Acceptance criterion: poll
    skips_bot_self_messages."""
    from neo.channels.slack import bot as bot_mod
    self_messages = [
        # bot_id stamped (the most common shape for slack_bolt posts)
        {
            "ts": "1779222000.000001",
            "user": BOT_USER_ID,
            "bot_id": "B0XXXXXXXXX",
            "text": f"hey <@{BOT_USER_ID}> reply text echoing the handle",
            "type": "message",
        },
        # subtype=bot_message variant
        {
            "ts": "1779222000.000002",
            "user": "USYSTEMBOT",
            "subtype": "bot_message",
            "text": f"<@{BOT_USER_ID}> system-style post",
            "type": "message",
        },
        # user == bot user id (defensive — covers the case where bot_id
        # is missing but the author is still us, e.g. a manual user-token
        # post or a test fixture).
        {
            "ts": "1779222000.000003",
            "user": BOT_USER_ID,
            "text": f"<@{BOT_USER_ID}> reply from us",
            "type": "message",
        },
    ]
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp(self_messages)

    dispatched: list[dict] = []
    new_last_ts, dispatch_count = bot_mod._app_mention_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
    )
    assert dispatch_count == 0, (
        "bot's own messages must never re-trigger dispatch; got "
        f"{dispatched!r}"
    )
    assert dispatched == []
    # But the scan still advances the cursor past these ts so we don't
    # re-scan them every tick.
    assert new_last_ts >= 1779222000.000003


def test_app_mention_poll_respects_dedup():
    """When the shared dedup ledger reports the (channel, ts) was
    already processed (e.g. socket-mode delivered the same mention
    in the 60s since we last polled), the poll must skip dispatch
    silently. Acceptance criterion: dedup ledger prevents
    double-dispatch when socket-mode DOES deliver the same mention."""
    from neo.channels.slack import bot as bot_mod
    msg = {
        "ts": "1700006000.006100",
        "user": DREW,
        "text": f"<@{BOT_USER_ID}> please look at that doc",
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    # Pre-seed the ledger as if socket-mode already claimed this row.
    seen = {(PUBLIC_CH, msg["ts"])}
    claim_fn = _claim_fn_factory(seen)

    dispatched: list[dict] = []
    _, dispatch_count = bot_mod._app_mention_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=claim_fn,
    )
    assert dispatch_count == 0, (
        "dedup ledger said this (channel, ts) was already claimed — "
        "second dispatch would produce the duplicate-spawn bug the "
        "sibling dm-poll-dedup ticket already fixed"
    )
    assert dispatched == []


def test_app_mention_poll_dispatches_only_when_bot_mentioned():
    """Mentions of OTHER users in a channel Neo watches must not
    trigger dispatch. Without this filter the poll would re-fire on
    every channel message, defeating the purpose of `app_mention`
    being narrower than `message`."""
    from neo.channels.slack import bot as bot_mod
    msgs = [
        # @mention of a different user — ignore
        {
            "ts": "1779222400.000001",
            "user": DREW,
            "text": "<@U99999999> heads up on the doc",
            "type": "message",
        },
        # plain channel chatter — ignore
        {
            "ts": "1779222400.000002",
            "user": DREW,
            "text": "good morning everyone",
            "type": "message",
        },
        # actual bot mention — dispatch
        {
            "ts": "1779222400.000003",
            "user": DREW,
            "text": f"<@{BOT_USER_ID}> hi",
            "type": "message",
        },
    ]
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp(msgs)

    dispatched: list[dict] = []
    _, count = bot_mod._app_mention_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
    )
    assert count == 1
    assert dispatched[0]["ts"] == "1779222400.000003"


def test_app_mention_poll_refreshes_channel_list():
    """Acceptance criterion 4: simulate adding the bot to a new channel
    mid-session → ``_list_app_mention_channels`` must pick it up on the
    next refresh. Verified by calling the discovery function twice with
    a client whose ``conversations_list`` return value changes between
    calls (mimicking the bot being invited to a new channel after the
    first listing). Also asserts that ``is_member=False`` rows are
    excluded so the bot doesn't 'discover' channels it hasn't been
    invited to (acceptance criterion 2: no proactive auto-joining)."""
    from neo.channels.slack import bot as bot_mod
    initial_resp = {
        "ok": True,
        "channels": [
            {"id": "C111", "is_member": True, "is_private": False},
            # Bot has NOT been invited — must be ignored.
            {"id": "C222", "is_member": False, "is_private": False},
        ],
        "response_metadata": {"next_cursor": ""},
    }
    refreshed_resp = {
        "ok": True,
        "channels": [
            {"id": "C111", "is_member": True, "is_private": False},
            # New invite — was is_member=False, now True.
            {"id": "C222", "is_member": True, "is_private": True},
            {"id": "C333", "is_member": True, "is_private": False},
        ],
        "response_metadata": {"next_cursor": ""},
    }
    client = MagicMock()
    client.conversations_list.side_effect = [initial_resp, refreshed_resp]

    first = bot_mod._list_app_mention_channels(client)
    assert first == [
        {"id": "C111", "type": "public_channel"},
    ], (
        "first call must include only is_member=True channels; "
        "is_member=False (C222) must be excluded per acceptance "
        f"criterion 2 — got {first!r}"
    )

    second = bot_mod._list_app_mention_channels(client)
    second_ids = {c["id"] for c in second}
    assert second_ids == {"C111", "C222", "C333"}, (
        "second call must surface C222 (newly invited) and C333 "
        f"(brand-new channel) — got {second!r}"
    )
    # C222 is now flagged private — type must reflect that so the
    # synthetic event channel_type matches what socket-mode would deliver.
    c222 = next(c for c in second if c["id"] == "C222")
    assert c222["type"] == "private_channel"


def test_app_mention_poll_advances_cursor_even_when_no_dispatch():
    """If a poll tick sees fresh messages that don't qualify for
    dispatch (no bot mention, bot-self post, etc.), the returned
    last_ts must still advance — otherwise every subsequent tick
    re-scans the same set indefinitely until a real mention lands."""
    from neo.channels.slack import bot as bot_mod
    msgs = [
        {"ts": "1779222400.000001", "user": DREW, "text": "hi alex"},
        {"ts": "1779222400.000002", "user": DREW, "text": "what time?"},
    ]
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp(msgs)

    new_last_ts, count = bot_mod._app_mention_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=lambda evt: None,
        claim_fn=_claim_fn_factory(set()),
    )
    assert count == 0
    assert new_last_ts >= 1779222400.000002, (
        "cursor must advance past the last seen ts even when nothing "
        "qualified for dispatch, so subsequent ticks scan fresh ground"
    )


def test_app_mention_poll_synthetic_event_carries_files_subtype():
    """If the polled message has attached files, the synthetic event
    must be stamped subtype=file_share so _process's downstream
    on_message filter (which only allows `thread_broadcast` /
    `file_share` subtypes) lets it through. This matches the dm-poll
    file-share handling."""
    from neo.channels.slack import bot as bot_mod
    msg = {
        "ts": "1779222400.000001",
        "user": DREW,
        "text": f"<@{BOT_USER_ID}> look at this",
        "files": [{"id": "F1", "mimetype": "image/png"}],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    bot_mod._app_mention_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
    )
    assert len(dispatched) == 1
    assert dispatched[0]["subtype"] == "file_share"


# ----- Wiring assertions on bot.py source ---------------------------------
#
# Static checks for boot wiring + the dedup ingest path token. Done as
# source-text reads (matching the pattern in test_dm_poll_dedup.py and
# test_socket_watchdog.py) so we don't have to spin up slack_bolt.

def test_poller_uses_dedup_ledger_with_correct_ingest_path():
    """The poll path must call _try_claim_event with
    ingest_path='app_mention_poll' so log greps can distinguish
    poll-delivered mentions from socket-mode-delivered ones."""
    src = _bot_source()
    scan_idx = src.find("def _app_mention_poll_scan_channel(")
    assert scan_idx > 0, "bot.py must define _app_mention_poll_scan_channel"
    end_idx = src.find("\ndef ", scan_idx + 1)
    body = src[scan_idx:end_idx] if end_idx > 0 else src[scan_idx:]
    assert '"app_mention_poll"' in body or "'app_mention_poll'" in body, (
        "the poll path must label its dedup-ledger claims with "
        "ingest_path='app_mention_poll' so telemetry can tell which "
        "ingest path delivered each mention"
    )
    assert "claim_fn" in body, (
        "the scan function must accept/inject the dedup claim fn so "
        "tests can drive it deterministically"
    )


def test_app_mention_poller_starts_at_main_boot():
    """_start_app_mention_poller must be wired into main() BEFORE
    SocketModeHandler.start() (which blocks) — otherwise the poll
    never runs."""
    src = _bot_source()
    main_start = src.find("def main():")
    assert main_start > 0
    main_end = src.find("\nif __name__", main_start)
    main_body = src[main_start:main_end]
    poller_pos = main_body.find("_start_app_mention_poller")
    handler_pos = main_body.find("SocketModeHandler")
    assert poller_pos > 0, (
        "main() must call _start_app_mention_poller — otherwise the "
        "fallback never runs and the ticket's failure mode persists"
    )
    assert poller_pos < handler_pos, (
        "_start_app_mention_poller must be called BEFORE "
        "SocketModeHandler.start() (which blocks the main thread)"
    )


def test_app_mention_poll_module_constants_match_ticket_spec():
    """Ticket spec: poll interval 60s, channel-list refresh every 30
    min. Pin these so a future tweak to a too-aggressive interval
    surfaces in review."""
    from neo.channels.slack import bot as bot_mod
    assert bot_mod._APP_MENTION_POLL_INTERVAL_SEC == 60.0
    assert bot_mod._APP_MENTION_POLL_REFRESH_SEC == 1800.0
    # Cold lookback widened to 30 min: a deploy gap can
    # exceed the old 5 min window, dropping a mention that arrived during the
    # restart. 30 min covers a slow deploy and stays under the 1h dedup prune.
    # Steady-state stays 2 min (overlaps the previous 60s tick).
    assert bot_mod._APP_MENTION_POLL_COLD_LOOKBACK_SEC == 1800.0
    assert bot_mod._APP_MENTION_POLL_STEADY_LOOKBACK_SEC == 120.0


def test_list_app_mention_channels_requests_public_and_private_only():
    """Acceptance criterion 2: discovery scans public_channel +
    private_channel. im / mpim are handled by dm-poll; including them
    here would just duplicate the work."""
    from neo.channels.slack import bot as bot_mod
    client = MagicMock()
    client.conversations_list.return_value = {
        "ok": True, "channels": [],
        "response_metadata": {"next_cursor": ""},
    }
    bot_mod._list_app_mention_channels(client)
    call_kwargs = client.conversations_list.call_args.kwargs
    assert call_kwargs["types"] == "public_channel,private_channel"
    assert call_kwargs.get("exclude_archived") is True


def test_app_mention_poller_runs_loop_in_daemon_thread():
    """The poller's background loop must run in a daemon thread so
    process shutdown isn't blocked by it (same pattern as dm-poll +
    socket-watchdog)."""
    src = _bot_source()
    fn_start = src.find("def _start_app_mention_poller(")
    assert fn_start > 0
    fn_end = src.find("\ndef ", fn_start + 1)
    body = src[fn_start:fn_end] if fn_end > 0 else src[fn_start:]
    assert "daemon=True" in body, (
        "_start_app_mention_poller must spawn its loop as daemon=True"
    )
    assert ".start()" in body
