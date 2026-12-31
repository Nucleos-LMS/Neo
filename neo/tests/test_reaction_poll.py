"""Regression tests for the reaction_added-poll fallback (originally
reaction-added-poll-fallback, extended by
reaction-poll-multi-user-and-older-messages).

Socket-mode silently drops ~1-3% of events; for reaction_added that means
Alex's :wastebasket: trash-react on a stale bot post or his :mag: full-
review react on a recall-summary message goes nowhere. Both intents have
explicit side-effects (chat.delete / arm full-history reload) and there
is no other path that recovers a dropped one — dm-poll only watches
top-level messages, not reactions.

Pins the contract:
  1. The poller scans public + private + mpim + im channels Neo
     is in. ``is_member`` gates public/private/mpim — never auto-joins.
  2. Channel-list refresh every 30 min so new invites get picked up
     without a bot restart.
  3. The scan filters to **bot-authored messages** (user==bot or
     bot_id present) within a wide bot-authored lookback window
     (default 7 days). Reactions on user-authored messages have no
     Neo-controlled side-effect and are skipped cheaply. The
     wider window is what makes a :wastebasket: added today to a
     bot post from yesterday actually surface — the previous
     last_ts-as-floor implementation lost those.
  4. Only reactions in DELETE_REACTIONS ∪ FULL_REVIEW_REACTIONS by
     allowlisted users trigger a dispatch — ambient :thumbsup: from
     anyone else is ignored. **Exception:** DELETE_REACTIONS in a
     shared (non-DM) channel drop the allowlist gate so anyone in
     the channel can :wastebasket: a bot post they want gone.
     FULL_REVIEW :mag: reactions always stay allowlisted (Alex-only)
     because they reroute his personal full-history flow.
  5. Shared dedup ledger gates dispatch so socket-mode + this poll
     can't both fire on the same reaction. The dedup key is the
     composite (channel, user, reaction, item_ts) — Slack rejects
     duplicate emoji from the same user on the same message, so this
     triple is collision-free.
  6. main() boots the poller before SocketModeHandler.start().
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock
def _bot_source() -> str:
    return (Path(__file__).resolve().parents[2] / "neo/channels/slack/bot.py").read_text()


BOT_USER_ID = "UEXAMPLEBOT"  # matches default in bot.py
ALEX = "UEXAMPLE01"
PUBLIC_CH = "C0EXAMPLEAC"
BOT_MSG_TS = "1779222500.000200"


def _fake_history_resp(messages):
    return {"ok": True, "messages": list(messages), "has_more": False}


def _claim_fn_factory(processed: set[tuple]):
    """Mirror the dedup contract: first call to a (channel, item_ts,
    user, reaction) key returns True (claim succeeds); subsequent calls
    return False (already claimed). Mirrors _claim_reaction_event's
    fail-on-second-attempt semantics."""
    def _claim(channel_id, item_ts, user, reaction, ingest_path):
        key = (channel_id, item_ts, user, reaction)
        if key in processed:
            return False
        processed.add(key)
        return True
    return _claim


def _allowed_factory(allowed: set[str]):
    def _allow(u: str) -> bool:
        return u in allowed
    return _allow


# ----- Functional tests against _reaction_poll_scan_channel ----------------


def test_reaction_poll_picks_up_dropped_trash_reaction():
    """Mock conversations.history returning a Neo post that Alex
    has :wastebasket:'d but whose reaction_added socket-mode dropped.
    process_fn must be invoked with a synthetic reaction_added event
    that has the same shape socket-mode would have delivered."""
    from neo.channels.slack import bot as bot_mod
    msg = {
        "ts": BOT_MSG_TS,
        "user": BOT_USER_ID,
        "bot_id": "B0XXXXXXXXX",
        "text": "Drafted email to Drew — review and approve?",
        "reactions": [
            {"name": "wastebasket", "users": [ALEX], "count": 1},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    new_last_ts, dispatch_count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX}),
    )

    assert dispatch_count == 1, (
        "Alex's :wastebasket: react on a bot post must trigger exactly "
        "one dispatch — otherwise the dropped reaction stays dropped."
    )
    assert len(dispatched) == 1
    evt = dispatched[0]
    # Shape must match what slack_bolt would deliver for reaction_added,
    # because on_reaction_added reads event["user"], event["reaction"],
    # event["item"]["channel"], event["item"]["ts"].
    assert evt["type"] == "reaction_added"
    assert evt["user"] == ALEX
    assert evt["reaction"] == "wastebasket"
    assert evt["item"]["type"] == "message"
    assert evt["item"]["channel"] == PUBLIC_CH
    assert evt["item"]["ts"] == BOT_MSG_TS
    # Item author propagated so on_reaction_added's delete branch sees
    # the bot-authored signal without a second conversations.history.
    assert evt["item_user"] == BOT_USER_ID
    # And the ingest_path marker tells on_reaction_added's dedup claim
    # to label the row "reaction_poll" if the poll's claim hadn't
    # already locked the key first.
    assert evt["_ingest_path"] == "reaction_poll"
    # Cursor must advance past the polled message.
    assert new_last_ts == float(BOT_MSG_TS)


def test_reaction_poll_picks_up_full_review_mag_reaction():
    """:mag: / :mag_right: on a recall-summary message arms the full-
    history reload for the next reply. Socket-mode dropping that
    reaction means Alex's next reply runs without the full thread
    context — a silent regression. The poll must surface it too."""
    from neo.channels.slack import bot as bot_mod
    msg = {
        "ts": BOT_MSG_TS,
        "user": BOT_USER_ID,
        "bot_id": "B0XXXXXXXXX",
        "text": "Recall summary: 3 prior threads with Drew…",
        "reactions": [
            {"name": "mag", "users": [ALEX], "count": 1},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="im",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX}),
    )
    assert count == 1
    assert dispatched[0]["reaction"] == "mag"


def test_reaction_poll_skips_non_trigger_reactions():
    """Random :thumbsup: / :eyes: / :heart: must NOT trigger dispatch.
    The whole point of the trigger set filter is to keep ambient
    channel emoji chatter from spamming on_reaction_added."""
    from neo.channels.slack import bot as bot_mod
    msg = {
        "ts": BOT_MSG_TS,
        "user": BOT_USER_ID,
        "bot_id": "B0XXXXXXXXX",
        "text": "great work team",
        "reactions": [
            {"name": "thumbsup", "users": [ALEX], "count": 1},
            {"name": "eyes", "users": [ALEX, "U99999999"], "count": 2},
            {"name": "heart", "users": ["U99999999"], "count": 1},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX}),
    )
    assert count == 0, (
        "non-trigger reactions must not dispatch; got " f"{dispatched!r}"
    )


def test_reaction_poll_dispatches_non_allowlisted_wastebasket_in_shared():
    """reaction-poll-multi-user-and-older-messages contract flip:
    a coworker who reacts with :wastebasket: on a Neo post in a
    SHARED channel (public/private/mpim) MUST trigger a dispatch.
    The bot-authored check in handle_delete_neo_post is the
    safety boundary — anyone may :wastebasket: a bot post they want
    gone, no one may delete a user post regardless of how they react.
    """
    from neo.channels.slack import bot as bot_mod
    intruder = "U_INTRUDER_999"
    msg = {
        "ts": BOT_MSG_TS,
        "user": BOT_USER_ID,
        "bot_id": "B0XXXXXXXXX",
        "text": "Draft for review",
        "reactions": [
            {"name": "wastebasket", "users": [intruder], "count": 1},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX}),  # intruder NOT in this set
    )
    assert count == 1, (
        "shared-channel :wastebasket: from any reactor must dispatch "
        "now; the user-allowlist is no longer the gate (bot-authored "
        f"check is). got {dispatched!r}"
    )
    assert dispatched[0]["user"] == intruder
    assert dispatched[0]["reaction"] == "wastebasket"


def test_reaction_poll_keeps_allowlist_for_full_review_in_shared():
    """Full-review :mag: / :mag_right: reactions reroute Alex's
    personal full-history reload flow. Even in a shared channel only
    Alex may trigger them — a coworker's :mag: must be silently
    ignored."""
    from neo.channels.slack import bot as bot_mod
    intruder = "U_INTRUDER_999"
    msg = {
        "ts": BOT_MSG_TS,
        "user": BOT_USER_ID,
        "bot_id": "B0XXXXXXXXX",
        "text": "Recall summary",
        "reactions": [
            {"name": "mag", "users": [intruder], "count": 1},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX}),
    )
    assert count == 0, (
        "full-review :mag: from non-Alex must still be dropped — "
        "that side-effect is personal to Alex, the shared-channel "
        f"allowlist-drop only applies to DELETE_REACTIONS. got {dispatched!r}"
    )


def test_reaction_poll_keeps_allowlist_in_dm():
    """DMs (channel_type='im') keep the strict allowlist for every
    reaction kind. A coworker can't normally even be in Alex's DM
    with the bot, but if Slack ever delivers such an event the gate
    is still the right defense-in-depth."""
    from neo.channels.slack import bot as bot_mod
    intruder = "U_INTRUDER_999"
    msg = {
        "ts": BOT_MSG_TS,
        "user": BOT_USER_ID,
        "bot_id": "B0XXXXXXXXX",
        "text": "Draft for review",
        "reactions": [
            {"name": "wastebasket", "users": [intruder], "count": 1},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id="D9999",
        channel_type="im",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX}),
    )
    assert count == 0, (
        "DM (im) channels keep the allowlist strict — coworker's "
        ":wastebasket: there must not dispatch even though it's a "
        f"DELETE_REACTION. got {dispatched!r}"
    )


def test_reaction_poll_respects_dedup():
    """When the shared ledger reports the (channel, user, reaction,
    item_ts) tuple was already claimed (e.g. socket-mode delivered the
    reaction during the 60s since we last polled), the poll must skip
    dispatch silently. Acceptance criterion: dedup ledger prevents
    double-dispatch when socket-mode DOES deliver the same reaction."""
    from neo.channels.slack import bot as bot_mod
    msg = {
        "ts": BOT_MSG_TS,
        "user": BOT_USER_ID,
        "bot_id": "B0XXXXXXXXX",
        "text": "Stale draft to clean up",
        "reactions": [
            {"name": "wastebasket", "users": [ALEX], "count": 1},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    # Pre-seed the ledger as if socket-mode already claimed this row.
    seen = {(PUBLIC_CH, BOT_MSG_TS, ALEX, "wastebasket")}
    claim_fn = _claim_fn_factory(seen)

    dispatched: list[dict] = []
    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=claim_fn,
        allowed_fn=_allowed_factory({ALEX}),
    )
    assert count == 0, (
        "dedup ledger said this (channel, user, reaction, item_ts) "
        "was already claimed — second dispatch would re-fire the "
        "delete / full-review side-effect a second time"
    )


def test_reaction_poll_dedup_key_is_collision_free_per_user_emoji():
    """Two DIFFERENT (user, reaction) pairs on the SAME message must
    produce DIFFERENT ledger rows — both can/should dispatch. The
    composite key isolates per-user-per-emoji so Alex's :wastebasket:
    doesn't bleed into someone else's (filtered out, but the key still
    has to differ)."""
    from neo.channels.slack import bot as bot_mod
    k1 = bot_mod._reaction_dedup_key(
        item_ts=BOT_MSG_TS, user=ALEX, reaction="wastebasket",
    )
    k2 = bot_mod._reaction_dedup_key(
        item_ts=BOT_MSG_TS, user=ALEX, reaction="x",
    )
    k3 = bot_mod._reaction_dedup_key(
        item_ts=BOT_MSG_TS, user="U_OTHER", reaction="wastebasket",
    )
    assert k1 != k2 and k1 != k3 and k2 != k3
    # And the key must NOT collide with a regular message ts — leading
    # "r:" prefix is the namespace marker so a future migration that
    # mixes ledger key namespaces stays separable.
    assert k1.startswith("r:")


def test_reaction_poll_multiple_users_same_emoji_all_dispatch_in_shared():
    """Slack collapses N users who used the same emoji into one
    reactions entry with users=[...]. In a SHARED channel with the
    allowlist-drop for DELETE_REACTIONS active, every reactor on a
    :wastebasket: gets a dispatch — regardless of allowlist
    membership. (Bot-authored check in handle_delete_neo_post
    is the safety boundary.)"""
    from neo.channels.slack import bot as bot_mod
    second_owner = "U_OWNER_ALT"
    msg = {
        "ts": BOT_MSG_TS,
        "user": BOT_USER_ID,
        "bot_id": "B0XXXXXXXXX",
        "text": "Stale draft",
        "reactions": [
            {"name": "wastebasket", "users": [ALEX, second_owner, "U_STRANGER"],
             "count": 3},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX, second_owner}),
    )
    assert count == 3, (
        "shared-channel :wastebasket: dispatches per-reactor regardless "
        "of allowlist now; bot-authored check is the deeper gate"
    )
    reactor_ids = sorted(e["user"] for e in dispatched)
    assert reactor_ids == sorted([ALEX, second_owner, "U_STRANGER"])


def test_reaction_poll_multiple_users_full_review_only_allowlisted_dispatch():
    """For FULL_REVIEW reactions in a shared channel, the allowlist
    DOES still apply — only Alex-type allowlisted reactors get
    dispatched."""
    from neo.channels.slack import bot as bot_mod
    second_owner = "U_OWNER_ALT"
    msg = {
        "ts": BOT_MSG_TS,
        "user": BOT_USER_ID,
        "bot_id": "B0XXXXXXXXX",
        "text": "Recall summary",
        "reactions": [
            {"name": "mag", "users": [ALEX, second_owner, "U_STRANGER"],
             "count": 3},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX, second_owner}),
    )
    assert count == 2
    reactor_ids = sorted(e["user"] for e in dispatched)
    assert reactor_ids == sorted([ALEX, second_owner])


def test_reaction_poll_skips_messages_without_reactions():
    """Plain channel chatter with no reactions whatsoever must short-
    circuit cheaply (no claim_fn calls, no allowed_fn calls). Otherwise
    the poller would burn CPU on the 95%+ of messages that don't
    matter to it."""
    from neo.channels.slack import bot as bot_mod
    msgs = [
        {"ts": "1779222400.000001", "user": ALEX, "text": "good morning"},
        {"ts": "1779222400.000002", "user": ALEX, "text": "any updates?"},
    ]
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp(msgs)

    claim_calls: list = []
    def _spy_claim(*args, **kwargs):
        claim_calls.append((args, kwargs))
        return True

    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=lambda evt: None,
        claim_fn=_spy_claim,
        allowed_fn=_allowed_factory({ALEX}),
    )
    assert count == 0
    assert claim_calls == [], (
        "messages with no reactions must not even consult the dedup "
        "ledger; got "
        f"{claim_calls!r}"
    )


def test_reaction_poll_advances_cursor_even_when_nothing_dispatched():
    """If a tick sees fresh messages but no qualifying reactions on
    them, last_ts must still advance — otherwise every subsequent tick
    re-scans the same window."""
    from neo.channels.slack import bot as bot_mod
    msgs = [
        {"ts": "1779222400.000001", "user": ALEX, "text": "morning",
         "reactions": [{"name": "wave", "users": [BOT_USER_ID], "count": 1}]},
        {"ts": "1779222400.000002", "user": ALEX, "text": "any updates?"},
    ]
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp(msgs)

    new_last_ts, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=lambda evt: None,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX}),
    )
    assert count == 0
    assert new_last_ts >= 1779222400.000002


def test_reaction_poll_refreshes_channel_list():
    """Acceptance criterion: simulate adding the bot to a new channel
    mid-session → ``_list_reaction_poll_channels`` must pick it up on
    the next refresh. Also asserts ``is_member=False`` public/private
    rows are excluded (no proactive auto-joining), but im rows are
    always included (the bot owns its DMs by definition)."""
    from neo.channels.slack import bot as bot_mod
    initial_resp = {
        "ok": True,
        "channels": [
            {"id": "C111", "is_member": True, "is_private": False},
            {"id": "C222", "is_member": False, "is_private": False},
            # An im channel — no is_member required; we own it.
            {"id": "D999", "is_im": True},
        ],
        "response_metadata": {"next_cursor": ""},
    }
    refreshed_resp = {
        "ok": True,
        "channels": [
            {"id": "C111", "is_member": True, "is_private": False},
            {"id": "C222", "is_member": True, "is_private": True},
            {"id": "C333", "is_member": True, "is_private": False},
            {"id": "D999", "is_im": True},
        ],
        "response_metadata": {"next_cursor": ""},
    }
    client = MagicMock()
    client.conversations_list.side_effect = [initial_resp, refreshed_resp]

    first = bot_mod._list_reaction_poll_channels(client)
    first_ids = {c["id"] for c in first}
    assert first_ids == {"C111", "D999"}, (
        f"first call excludes is_member=False (C222); got {first!r}"
    )
    assert next(c for c in first if c["id"] == "D999")["type"] == "im"

    second = bot_mod._list_reaction_poll_channels(client)
    second_ids = {c["id"] for c in second}
    assert second_ids == {"C111", "C222", "C333", "D999"}, (
        f"second call surfaces newly-invited C222 + C333; got {second!r}"
    )
    c222 = next(c for c in second if c["id"] == "C222")
    assert c222["type"] == "private_channel"


def test_list_reaction_poll_channels_requests_all_four_types():
    """im / mpim coverage is the difference between this poller and
    _list_app_mention_channels — recall_summary :mag: triggers live in
    DMs, and dm-poll doesn't surface reactions. So if conversations_list
    isn't asked for im+mpim too, a dropped :mag: would have no
    fallback path."""
    from neo.channels.slack import bot as bot_mod
    client = MagicMock()
    client.conversations_list.return_value = {
        "ok": True, "channels": [],
        "response_metadata": {"next_cursor": ""},
    }
    bot_mod._list_reaction_poll_channels(client)
    call_kwargs = client.conversations_list.call_args.kwargs
    assert call_kwargs["types"] == "public_channel,private_channel,mpim,im"
    assert call_kwargs.get("exclude_archived") is True


def test_reaction_trigger_set_covers_delete_and_full_review():
    """Pin the union so a future tweak that drops one of the sets
    (e.g. removing :no_entry_sign: from DELETE_REACTIONS) surfaces in
    review with a test failure rather than silently dropping the
    poll's coverage."""
    from neo.channels.slack import bot as bot_mod
    trig = bot_mod._reaction_trigger_set()
    # Delete reactions covered:
    assert "wastebasket" in trig
    assert "x" in trig
    assert "no_entry_sign" in trig
    # Full-review reactions covered:
    assert "mag" in trig
    assert "mag_right" in trig


# ----- Dedup-ledger wiring on on_reaction_added ----------------------------


def test_claim_reaction_event_blocks_second_caller(monkeypatch):
    """Pin the claim contract directly: first call to (ch, ts, u, r)
    succeeds, second call returns False. Mirrors what the production
    store.claim_event does atomically via INSERT OR IGNORE."""
    from neo.channels.slack import bot as bot_mod
    seen: dict = {}

    class _FakeStore:
        def claim_event(self, *, channel_id, event_ts, ingest_path, now):
            key = (channel_id, event_ts)
            if key in seen:
                row = seen[key]
                return {
                    "channel_id": row[0], "event_ts": row[1],
                    "ingest_path": row[2], "processed_at": row[3],
                }
            seen[key] = (channel_id, event_ts, ingest_path, now)
            return None

    monkeypatch.setattr(bot_mod, "store", _FakeStore())

    first = bot_mod._claim_reaction_event(
        channel_id=PUBLIC_CH, item_ts=BOT_MSG_TS,
        user=ALEX, reaction="wastebasket",
        ingest_path="socket_mode",
    )
    assert first is True, "first claim must succeed"

    second = bot_mod._claim_reaction_event(
        channel_id=PUBLIC_CH, item_ts=BOT_MSG_TS,
        user=ALEX, reaction="wastebasket",
        ingest_path="reaction_poll",
    )
    assert second is False, (
        "second claim on the same (channel, user, reaction, item_ts) "
        "must report 'already claimed' so the caller skips dispatch"
    )

    # And a DIFFERENT reaction on the same message must NOT be blocked
    # by the first claim — the composite key must isolate per emoji.
    other = bot_mod._claim_reaction_event(
        channel_id=PUBLIC_CH, item_ts=BOT_MSG_TS,
        user=ALEX, reaction="x",
        ingest_path="socket_mode",
    )
    assert other is True


def test_claim_reaction_event_fails_open_on_storage_error(monkeypatch):
    """If the store hiccups (DB locked, disk full, …) the claim must
    fail OPEN — better to risk a duplicate dispatch than silently swallow
    a real :wastebasket: that Alex is waiting on. The wider dedup ledger
    contract documents this fail-open behavior (see _try_claim_event)."""
    from neo.channels.slack import bot as bot_mod
    class _BrokenStore:
        def claim_event(self, **_kwargs):
            raise RuntimeError("DB locked")

    monkeypatch.setattr(bot_mod, "store", _BrokenStore())

    out = bot_mod._claim_reaction_event(
        channel_id=PUBLIC_CH, item_ts=BOT_MSG_TS,
        user=ALEX, reaction="wastebasket",
        ingest_path="socket_mode",
    )
    assert out is True, (
        "storage error must fail OPEN so a real reaction still gets a "
        "chance to dispatch — silent swallow would be worse than dup"
    )


# ----- Wiring assertions on bot.py source ---------------------------------
#
# Static checks for boot wiring + the dedup ingest path token. Same
# pattern as test_app_mention_poll.py / test_dm_poll_dedup.py — we don't
# spin up slack_bolt, we just grep the source.

def test_reaction_poll_uses_dedup_ledger_with_correct_ingest_path():
    """The poll path must call _claim_reaction_event with
    ingest_path='reaction_poll' so log greps can distinguish poll-
    delivered reactions from socket-mode-delivered ones."""
    src = _bot_source()
    scan_idx = src.find("def _reaction_poll_scan_channel(")
    assert scan_idx > 0, "bot.py must define _reaction_poll_scan_channel"
    end_idx = src.find("\ndef ", scan_idx + 1)
    body = src[scan_idx:end_idx] if end_idx > 0 else src[scan_idx:]
    assert '"reaction_poll"' in body or "'reaction_poll'" in body, (
        "the poll path must label its dedup-ledger claims with "
        "ingest_path='reaction_poll' so telemetry can tell which ingest "
        "path delivered each reaction"
    )
    assert "claim_fn" in body, (
        "the scan function must accept/inject the dedup claim fn so "
        "tests can drive it deterministically"
    )


def test_on_reaction_added_consults_dedup_ledger():
    """The socket-mode reaction handler must also stamp the shared
    ledger — otherwise the poll would have no signal that socket-mode
    already delivered the reaction, and would fire a duplicate side-
    effect 60-120s later."""
    src = _bot_source()
    fn_idx = src.find("def on_reaction_added(")
    assert fn_idx > 0
    end_idx = src.find("\n@app.event", fn_idx + 1)
    if end_idx < 0:
        end_idx = src.find("\ndef on_mention(", fn_idx + 1)
    assert end_idx > fn_idx
    body = src[fn_idx:end_idx]
    assert "_claim_reaction_event(" in body, (
        "on_reaction_added must call _claim_reaction_event before "
        "running the delete / full-review side-effect — without it the "
        "ledger never records socket-mode deliveries and the poll "
        "double-fires every reaction"
    )


def test_reaction_poller_starts_at_main_boot():
    """_start_reaction_poller must be wired into main() BEFORE
    SocketModeHandler.start() (which blocks) — otherwise the poll
    never runs."""
    src = _bot_source()
    main_start = src.find("def main():")
    assert main_start > 0
    main_end = src.find("\nif __name__", main_start)
    main_body = src[main_start:main_end]
    poller_pos = main_body.find("_start_reaction_poller")
    handler_pos = main_body.find("SocketModeHandler")
    assert poller_pos > 0, (
        "main() must call _start_reaction_poller — otherwise the "
        "fallback never runs and the ticket's failure mode persists"
    )
    assert poller_pos < handler_pos, (
        "_start_reaction_poller must be called BEFORE "
        "SocketModeHandler.start() (which blocks the main thread)"
    )


def test_reaction_poll_module_constants_match_ticket_spec():
    """Pin the intervals so a future tweak to an over-aggressive value
    surfaces in review."""
    from neo.channels.slack import bot as bot_mod
    assert bot_mod._REACTION_POLL_INTERVAL_SEC == 60.0
    assert bot_mod._REACTION_POLL_REFRESH_SEC == 1800.0
    assert bot_mod._REACTION_POLL_COLD_LOOKBACK_SEC == 300.0
    assert bot_mod._REACTION_POLL_STEADY_LOOKBACK_SEC == 120.0
    # reaction-poll-multi-user-and-older-messages: the bot-authored
    # scan needs a wider window than the original 5-min cold / 2-min
    # steady floors. 7 days covers Alex's typical scroll-back-and-trash
    # pattern; if a future tweak shrinks this, the older-message bug
    # comes back.
    assert bot_mod._REACTION_POLL_BOT_AUTHORED_LOOKBACK_SEC == 7 * 86400.0


def test_reaction_poller_runs_loop_in_daemon_thread():
    """The poller's background loop must run in a daemon thread so
    process shutdown isn't blocked by it (same pattern as dm-poll +
    app-mention-poll + socket-watchdog)."""
    src = _bot_source()
    fn_start = src.find("def _start_reaction_poller(")
    assert fn_start > 0
    fn_end = src.find("\ndef ", fn_start + 1)
    body = src[fn_start:fn_end] if fn_end > 0 else src[fn_start:]
    assert "daemon=True" in body, (
        "_start_reaction_poller must spawn its loop as daemon=True"
    )
    assert ".start()" in body


# ----- reaction-poll-multi-user-and-older-messages acceptance tests --------
#
# These pin the two new contract points: bot-authored-message scan
# covers reacts on older posts, and shared-channel DELETE_REACTIONS
# drop the user allowlist.


def test_reaction_poll_picks_up_react_on_older_bot_message():
    """Acceptance criterion #1: a :wastebasket: added today to a bot
    post that's several days OLDER than any prior cursor must still
    dispatch. Previously the cursor advanced past the message and the
    history call (oldest=last_ts) never returned it again, so the
    react was lost. The fix uses a wide ``lookback_floor`` and lets
    the dedup ledger suppress repeat dispatches.
    """
    from neo.channels.slack import bot as bot_mod
    older_ts = "1779000000.000100"  # ~hours/days before "last_ts" cursor
    cursor_ts = 1779200000.0
    msg = {
        "ts": older_ts,
        "user": BOT_USER_ID,
        "bot_id": "B0XXXXXXXXX",
        "text": "Stale draft from yesterday",
        "reactions": [
            {"name": "wastebasket", "users": [ALEX], "count": 1},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    dispatched: list[dict] = []
    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=cursor_ts,  # cursor already past the old message ts
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX}),
        lookback_floor=cursor_ts - (7 * 86400),  # 7-day production window
    )
    assert count == 1, (
        "react on an older bot post (ts < last_ts cursor) must still "
        "dispatch under the bot-authored-with-wide-lookback contract; "
        f"got {dispatched!r}"
    )
    assert dispatched[0]["item"]["ts"] == older_ts
    # The history call must have used the WIDE floor, not last_ts.
    call_kwargs = client.conversations_history.call_args.kwargs
    assert float(call_kwargs["oldest"]) < cursor_ts, (
        "the scan must call conversations.history with a floor wider "
        "than last_ts so older bot posts are visible; got oldest="
        f"{call_kwargs.get('oldest')!r} vs last_ts={cursor_ts}"
    )


def test_reaction_poll_skips_user_authored_messages():
    """Reactions on USER-authored messages have no Neo side-
    effect (we can't delete a user's post, full-review only makes
    sense on a recall-summary post Neo wrote). The scan must
    skip them cheaply BEFORE consulting the dedup ledger."""
    from neo.channels.slack import bot as bot_mod
    # User-authored message — no bot_id, user != BOT_USER_ID.
    msg = {
        "ts": "1779222400.000010",
        "user": ALEX,
        "text": "morning team",
        "reactions": [
            {"name": "wastebasket", "users": [ALEX], "count": 1},
        ],
        "type": "message",
    }
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([msg])

    claim_calls: list = []

    def _spy_claim(*args, **kwargs):
        claim_calls.append((args, kwargs))
        return True

    dispatched: list[dict] = []
    _, count = bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=0.0,
        bot_user_id=BOT_USER_ID,
        process_fn=dispatched.append,
        claim_fn=_spy_claim,
        allowed_fn=_allowed_factory({ALEX}),
    )
    assert count == 0, (
        "reactions on user-authored messages must not dispatch; "
        f"got {dispatched!r}"
    )
    assert claim_calls == [], (
        "the bot-authored filter must short-circuit BEFORE the dedup "
        f"ledger is touched; got {claim_calls!r}"
    )


def test_reaction_poll_lookback_floor_falls_back_to_last_ts_when_unset():
    """For callers that don't pass an explicit ``lookback_floor`` —
    the existing test fixtures, the default for unit tests — the
    function falls back to using ``last_ts`` as the floor so the
    cursor-advance contract from the original poll still holds."""
    from neo.channels.slack import bot as bot_mod
    client = MagicMock()
    client.conversations_history.return_value = _fake_history_resp([])

    bot_mod._reaction_poll_scan_channel(
        client,
        channel_id=PUBLIC_CH,
        channel_type="public_channel",
        last_ts=12345.0,
        bot_user_id=BOT_USER_ID,
        process_fn=lambda _evt: None,
        claim_fn=_claim_fn_factory(set()),
        allowed_fn=_allowed_factory({ALEX}),
        # NOTE: no lookback_floor — falls back to last_ts.
    )
    call_kwargs = client.conversations_history.call_args.kwargs
    assert float(call_kwargs["oldest"]) == 12345.0


def test_is_shared_reaction_channel_classifies_correctly():
    """_is_shared_reaction_channel must accept both channel IDs
    (``C…``/``G…``/``D…``) and channel_type strings, returning False
    only for 1:1 DMs. This is what the allowlist-drop branches on in
    both the poll scan and on_reaction_added."""
    from neo.channels.slack import bot as bot_mod
    # Channel ID forms.
    assert bot_mod._is_shared_reaction_channel("C0EXAMPLEAC") is True
    assert bot_mod._is_shared_reaction_channel("G0123456789") is True
    assert bot_mod._is_shared_reaction_channel("D0123456789") is False
    # Channel type strings.
    assert bot_mod._is_shared_reaction_channel("public_channel") is True
    assert bot_mod._is_shared_reaction_channel("private_channel") is True
    assert bot_mod._is_shared_reaction_channel("mpim") is True
    assert bot_mod._is_shared_reaction_channel("im") is False
    # Empty / unknown — defensive: must not crash, default to "not
    # shared" so the allowlist stays strict when we can't tell.
    assert bot_mod._is_shared_reaction_channel("") is False


# ----- handle_delete_neo_post.enforce_user_allowlist param ------------


def test_handle_delete_neo_post_accepts_non_avery_when_allowlist_disabled():
    """Reaction handler in a shared channel passes
    ``enforce_user_allowlist=False``; the handler must accept a non-
    Alex user_id as long as the bot-authored check still passes.

    ``message_bot_id`` set is enough to satisfy the bot-authored
    check on its own — Slack stamps app posts with bot_id, so we
    don't need SLACK_BOT_USER_ID configured for the test to be
    representative of production traffic.
    """
    from neo.channels.message_shortcut import handle_delete_neo_post

    deleted: list[dict] = []

    class _StubClient:
        def chat_delete(self, **kwargs):
            deleted.append(kwargs)
            return {"ok": True}

    out = handle_delete_neo_post(
        channel_id=PUBLIC_CH,
        message_ts=BOT_MSG_TS,
        user_id="U_HARPER",  # NOT Alex
        client=_StubClient(),
        message_bot_id="B0XXXXXXXXX",
        message_user_id=BOT_USER_ID,
        enforce_user_allowlist=False,
    )
    assert out is True, (
        "with allowlist disabled and bot-authored check passing, the "
        "delete must proceed"
    )
    assert len(deleted) == 1
    assert deleted[0]["channel"] == PUBLIC_CH
    assert deleted[0]["ts"] == BOT_MSG_TS


def test_handle_delete_neo_post_still_blocks_non_bot_message_with_allowlist_disabled():
    """The bot-authored check is the safety boundary; even with the
    user-allowlist disabled, a non-bot message must NOT be deletable.
    """
    from neo.channels.message_shortcut import handle_delete_neo_post

    deleted: list[dict] = []

    class _StubClient:
        def chat_delete(self, **kwargs):
            deleted.append(kwargs)
            return {"ok": True}

    # User-authored message (no bot_id, user != bot_user_id).
    out = handle_delete_neo_post(
        channel_id=PUBLIC_CH,
        message_ts=BOT_MSG_TS,
        user_id="U_HARPER",
        client=_StubClient(),
        message_bot_id=None,
        message_user_id="U_RANDOM_USER",
        enforce_user_allowlist=False,
    )
    assert out is False, (
        "even with allowlist disabled, deleting a non-bot post must "
        "refuse — bot-authored check is the real safety boundary"
    )
    assert deleted == [], "chat.delete must NOT be called for user posts"


def test_handle_delete_neo_post_default_still_enforces_allowlist():
    """Back-compat: callers that don't pass the new kwarg
    (the message-shortcut path) still get Alex-only gating."""
    from neo.channels.message_shortcut import handle_delete_neo_post

    class _StubClient:
        def chat_delete(self, **kwargs):
            raise AssertionError("must not call chat.delete")

    out = handle_delete_neo_post(
        channel_id=PUBLIC_CH,
        message_ts=BOT_MSG_TS,
        user_id="U_HARPER",  # NOT Alex
        client=_StubClient(),
        message_bot_id="B0XXXXXXXXX",
        message_user_id=BOT_USER_ID,
        # no enforce_user_allowlist — default True
    )
    assert out is False, (
        "default allowlist-enforced behavior must reject non-Alex "
        "callers (preserves the message-shortcut contract)"
    )


# ----- on_reaction_added source-level wiring for shared-channel drop -------


def test_on_reaction_added_drops_allowlist_for_delete_in_shared_channel():
    """Static check: on_reaction_added must branch on a shared-channel
    flag for DELETE_REACTIONS so non-Alex :wastebasket: in a public
    channel can dispatch. Without this branch the socket-mode path
    re-introduces the multi-user gap that
    reaction-poll-multi-user-and-older-messages was filed to close.
    """
    src = _bot_source()
    fn_idx = src.find("def on_reaction_added(")
    assert fn_idx > 0
    end_idx = src.find("\n@app.event", fn_idx + 1)
    if end_idx < 0:
        end_idx = src.find("\ndef on_mention(", fn_idx + 1)
    assert end_idx > fn_idx
    body = src[fn_idx:end_idx]
    assert "_is_shared_reaction_channel" in body, (
        "on_reaction_added must consult _is_shared_reaction_channel "
        "to decide whether DELETE_REACTIONS skip the user allowlist; "
        "the multi-user fix relies on that branch"
    )
    assert "enforce_user_allowlist" in body, (
        "on_reaction_added must pass enforce_user_allowlist to "
        "handle_delete_neo_post so the deeper handler also "
        "respects the shared-channel allowlist-drop"
    )


def test_reaction_poll_scan_accepts_lookback_floor_kwarg():
    """Static + signature check: the scan function must expose
    ``lookback_floor`` so the production poller can widen the floor
    beyond ``last_ts``. Without this kwarg the older-message bug
    silently regresses on the next refactor."""
    import inspect
    from neo.channels.slack import bot as bot_mod
    sig = inspect.signature(bot_mod._reaction_poll_scan_channel)
    assert "lookback_floor" in sig.parameters, (
        "_reaction_poll_scan_channel must accept lookback_floor so "
        "the bot-authored wide-window scan stays wired"
    )


def test_start_reaction_poller_passes_bot_authored_lookback():
    """The production poller in ``_start_reaction_poller`` must hand
    ``_REACTION_POLL_BOT_AUTHORED_LOOKBACK_SEC`` (or a derived value)
    in as ``lookback_floor`` — otherwise the wider window is wired
    but never used."""
    src = _bot_source()
    fn_start = src.find("def _start_reaction_poller(")
    assert fn_start > 0
    fn_end = src.find("\ndef ", fn_start + 1)
    body = src[fn_start:fn_end] if fn_end > 0 else src[fn_start:]
    assert "_REACTION_POLL_BOT_AUTHORED_LOOKBACK_SEC" in body, (
        "_start_reaction_poller must reference the bot-authored "
        "lookback constant so the wide window is actually applied"
    )
    assert "lookback_floor=" in body, (
        "_start_reaction_poller must pass lookback_floor= into "
        "_reaction_poll_scan_channel"
    )
