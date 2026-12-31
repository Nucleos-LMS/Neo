"""Tests for the Send-to-Neo / Ask-Neo Slack shortcuts.

Ticket: the Slack message shortcut that sends a thread to Neo.

What we pin here:

  * ``send_to_neo`` message shortcut fetches the FULL thread (not
    just the clicked line) via ``conversations.replies``, posts a
    framing message into Alex's Neo DM channel prefixed with
    ``From #<channel-name>:``, and dispatches that text through the
    normal DM pipeline (Claude pipeline lands in the new DM thread).
  * ACL: a shortcut triggered by anyone other than Alex is silently
    dropped — no DM post, no dispatch, no log Slack can see.
  * Private-channel 403 fallback: when ``conversations.replies``
    raises (e.g. ``not_in_channel``), the handler falls back to the
    single message's text already on the payload.
  * ``ask_neo`` global shortcut opens a modal with the expected
    block / action ids via ``views.open``.
  * ``view_submission`` for the ask modal posts the entered text as a
    fresh DM and runs the dispatch path.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest


from neo.channels import message_shortcut as ms  # noqa: E402


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    """Per-test env. We DON'T touch os.environ at module-import time
    because pytest collects this module before others (e.g.
    test_heartbeat_prober reads NEO_DM_CHANNEL at bot.py import,
    so a leaked override here would corrupt those tests)."""
    monkeypatch.setenv("NEO_SLACK_PRIMARY_USER_ID", "UEXAMPLE01")
    monkeypatch.setenv("NEO_DM_CHANNEL", "D_OWNER_DM")


ALEX = "UEXAMPLE01"
RANDO = "U_RANDO_42"
SOURCE_CHANNEL_ID = "C_SOURCE"
SOURCE_CHANNEL_NAME = "blair-bot-share"
DM_CHANNEL = "D_OWNER_DM"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _message_shortcut_payload(
    *,
    user: str = ALEX,
    msg_text: str = "anchor",
    msg_ts: str = "1234567890.000100",
    thread_ts: str | None = "1234567890.000050",
    channel_name: str = SOURCE_CHANNEL_NAME,
    channel_id: str = SOURCE_CHANNEL_ID,
) -> dict:
    """Build a payload that mirrors Slack's message_action shape."""
    msg: dict = {"text": msg_text, "ts": msg_ts}
    if thread_ts is not None:
        msg["thread_ts"] = thread_ts
    return {
        "type": "message_action",
        "callback_id": ms.MESSAGE_SHORTCUT_CALLBACK_ID,
        "trigger_id": "trig.xyz",
        "user": {"id": user, "name": "alex"},
        "channel": {"id": channel_id, "name": channel_name},
        "message": msg,
    }


def _build_client(
    *,
    replies: list[dict] | Exception | None = None,
    post_ts: str = "1700000000.000001",
):
    """Slack client double. ``replies`` controls conversations_replies:
    a list of dicts returns them as ``messages``; an Exception raises;
    None returns an empty thread."""
    client = MagicMock()
    if isinstance(replies, Exception):
        client.conversations_replies.side_effect = replies
    else:
        client.conversations_replies.return_value = {
            "ok": True, "messages": list(replies or []),
        }
    client.chat_postMessage.return_value = {
        "ok": True, "ts": post_ts, "channel": DM_CHANNEL,
    }
    client.views_open.return_value = {"ok": True}
    return client


# ---------------------------------------------------------------------------
# 1. send_to_neo — full-thread dispatch
# ---------------------------------------------------------------------------


def test_send_to_neo_shortcut_dispatches_thread(monkeypatch):
    """Spec: payload with thread_ts → conversations.replies pulled,
    full thread text posted into Alex's DM, dispatch invoked with the
    framed body."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    thread_msgs = [
        {"user": "U_FINLEY", "ts": "1234567890.000050",
         "text": "kicking off the analysis"},
        {"user": ALEX, "ts": "1234567890.000080",
         "text": "great, will review tonight"},
        {"user": "U_FINLEY", "ts": "1234567890.000100",
         "text": "thx — flagging the Q1 number"},
    ]
    client = _build_client(replies=thread_msgs)
    captured: list[tuple] = []

    def _dispatch(event, c):
        captured.append((event, c))

    ok = ms.handle_send_to_neo_shortcut(
        _message_shortcut_payload(),
        client,
        dispatch=_dispatch,
    )
    assert ok is True

    # conversations.replies called with the right channel + parent ts.
    client.conversations_replies.assert_called_once()
    call = client.conversations_replies.call_args
    assert call.kwargs.get("channel") == SOURCE_CHANNEL_ID
    assert call.kwargs.get("ts") == "1234567890.000050"

    # DM framing message was posted to Alex's DM.
    posts = client.chat_postMessage.call_args_list
    assert len(posts) >= 1
    first_post = posts[0]
    assert first_post.kwargs.get("channel") == DM_CHANNEL
    framing_text = first_post.kwargs.get("text") or ""
    # Channel prefix.
    assert f"From #{SOURCE_CHANNEL_NAME}:" in framing_text
    # All three thread messages reach the DM body — not just the
    # clicked-line text.
    assert "kicking off the analysis" in framing_text
    assert "will review tonight" in framing_text
    assert "flagging the Q1 number" in framing_text

    # Dispatch (the slow-Claude entry point) was invoked once.
    assert len(captured) == 1
    event, _client = captured[0]
    assert event["channel"] == DM_CHANNEL
    assert event["channel_type"] == "im"
    assert event["user"] == ALEX
    # The dispatched event's text carries the same framed body Claude
    # will run against.
    assert f"From #{SOURCE_CHANNEL_NAME}:" in event["text"]
    assert "flagging the Q1 number" in event["text"]


def test_send_to_neo_shortcut_dispatches_thread_uses_runner(monkeypatch):
    """Tightens the dispatch contract: the dispatch fn we hand the
    shortcut is the same call site that production wires to
    bot._process (which in turn calls runner.run). We pin this by
    asserting our dispatch hook receives the full thread text — the
    one input runner.run cares about.
    """
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    thread_msgs = [
        {"user": "U_FINLEY", "ts": "1.0", "text": "blair line"},
        {"user": ALEX, "ts": "2.0", "text": "alex line"},
    ]
    client = _build_client(replies=thread_msgs)

    runner_calls: list[str] = []

    def _dispatch_simulating_runner(event, c):
        # Production bot._process unpacks event['text'] and hands it
        # to runner.run as the prompt. Simulate that pinch-point.
        runner_calls.append(event["text"])

    ok = ms.handle_send_to_neo_shortcut(
        _message_shortcut_payload(),
        client,
        dispatch=_dispatch_simulating_runner,
    )
    assert ok is True
    assert len(runner_calls) == 1
    prompt = runner_calls[0]
    assert "blair line" in prompt
    assert "alex line" in prompt


# ---------------------------------------------------------------------------
# 2. ACL — silent drop
# ---------------------------------------------------------------------------


def test_send_to_neo_acl_blocks_non_avery(monkeypatch):
    """Random Slack user fires the shortcut → no DM, no dispatch, no
    conversations.replies call. Silent drop."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    client = _build_client(replies=[
        {"user": "U_FINLEY", "ts": "1.0", "text": "shouldn't be pulled"},
    ])
    dispatched: list = []

    ok = ms.handle_send_to_neo_shortcut(
        _message_shortcut_payload(user=RANDO),
        client,
        dispatch=lambda *a, **kw: dispatched.append(a),
    )

    assert ok is False
    assert client.conversations_replies.call_count == 0
    assert client.chat_postMessage.call_count == 0
    assert dispatched == []


# ---------------------------------------------------------------------------
# 3. Private-channel 403 — fall back to single message
# ---------------------------------------------------------------------------


def test_send_to_neo_falls_back_on_403(monkeypatch):
    """When conversations.replies raises (e.g. private channel the
    bot isn't in), we still process the shortcut using the single
    message's text from the payload itself."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    client = _build_client(replies=RuntimeError("not_in_channel"))
    dispatched: list[dict] = []

    payload = _message_shortcut_payload(
        msg_text="single-line context from a private channel",
    )
    ok = ms.handle_send_to_neo_shortcut(
        payload, client, dispatch=lambda event, *_: dispatched.append(event),
    )

    assert ok is True
    # The thread-fetch was attempted (and failed) — fallback path
    # depends on that attempt.
    assert client.conversations_replies.call_count == 1
    # DM framing post used the single message's text.
    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert f"From #{SOURCE_CHANNEL_NAME}:" in framing
    assert "single-line context from a private channel" in framing
    # Dispatch saw the same fallback text.
    assert len(dispatched) == 1
    assert "single-line context from a private channel" in dispatched[0]["text"]


# ---------------------------------------------------------------------------
# 4. ask_neo global shortcut — opens modal
# ---------------------------------------------------------------------------


def test_ask_neo_global_shortcut_opens_modal(monkeypatch):
    """Global shortcut → views.open with our modal structure."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    client = _build_client()
    payload = {
        "type": "shortcut",
        "callback_id": ms.GLOBAL_SHORTCUT_CALLBACK_ID,
        "trigger_id": "trig.aaa",
        "user": {"id": ALEX},
    }

    ok = ms.handle_ask_neo_shortcut(payload, client)
    assert ok is True

    client.views_open.assert_called_once()
    kwargs = client.views_open.call_args.kwargs
    assert kwargs.get("trigger_id") == "trig.aaa"
    view = kwargs.get("view") or {}
    assert view.get("type") == "modal"
    assert view.get("callback_id") == ms.ASK_MODAL_CALLBACK_ID
    # The block + action ids are load-bearing — extract_modal_input
    # reads them. Pin them here so a refactor that breaks the contract
    # surfaces immediately.
    blocks = view.get("blocks") or []
    assert any(b.get("block_id") == ms.ASK_MODAL_BLOCK_ID for b in blocks)
    elem = blocks[0].get("element", {})
    assert elem.get("action_id") == ms.ASK_MODAL_ACTION_ID
    assert elem.get("multiline") is True


def test_ask_neo_global_shortcut_acl_blocks_non_avery(monkeypatch):
    """Same ACL: a coworker firing the global shortcut sees nothing."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    client = _build_client()
    payload = {
        "trigger_id": "trig.bbb",
        "user": {"id": RANDO},
    }

    ok = ms.handle_ask_neo_shortcut(payload, client)
    assert ok is False
    assert client.views_open.call_count == 0


# ---------------------------------------------------------------------------
# 5. ask_neo view_submission — dispatches as DM
# ---------------------------------------------------------------------------


def test_ask_neo_view_submission_dispatches(monkeypatch):
    """The submission payload's text is posted into Alex's DM and
    feeds the dispatch pipeline like a fresh DM."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    client = _build_client(post_ts="1700000099.000111")
    captured: list[tuple] = []

    payload = {
        "type": "view_submission",
        "user": {"id": ALEX},
        "view": {
            "callback_id": ms.ASK_MODAL_CALLBACK_ID,
            "state": {
                "values": {
                    ms.ASK_MODAL_BLOCK_ID: {
                        ms.ASK_MODAL_ACTION_ID: {
                            "type": "plain_text_input",
                            "value": "summarize my Tuesday agenda",
                        },
                    },
                },
            },
        },
    }

    ok = ms.handle_ask_neo_submission(
        payload, client,
        dispatch=lambda event, c: captured.append((event, c)),
    )
    assert ok is True

    posts = client.chat_postMessage.call_args_list
    assert len(posts) == 1
    assert posts[0].kwargs.get("channel") == DM_CHANNEL
    assert posts[0].kwargs.get("text") == "summarize my Tuesday agenda"

    assert len(captured) == 1
    event, _ = captured[0]
    assert event["channel"] == DM_CHANNEL
    assert event["channel_type"] == "im"
    assert event["user"] == ALEX
    assert event["text"] == "summarize my Tuesday agenda"
    assert event["ts"] == "1700000099.000111"


def test_ask_neo_view_submission_acl_blocks_non_avery(monkeypatch):
    """Non-Alex view_submission → no DM, no dispatch."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    client = _build_client()
    captured: list = []

    payload = {
        "user": {"id": RANDO},
        "view": {
            "state": {
                "values": {
                    ms.ASK_MODAL_BLOCK_ID: {
                        ms.ASK_MODAL_ACTION_ID: {"value": "hi"},
                    },
                },
            },
        },
    }
    ok = ms.handle_ask_neo_submission(
        payload, client,
        dispatch=lambda *a, **kw: captured.append(a),
    )
    assert ok is False
    assert client.chat_postMessage.call_count == 0
    assert captured == []


# ---------------------------------------------------------------------------
# 6. Manifest sanity — the callback ids the bot listens on match the
#    ids the Slack workspace will deliver. A drift here = a dead menu
#    entry.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 7. DM / mpim / channel prefix resolution
#    (bug: shortcut-forward-prefix-and-prompt — Drew
#    forward landed in the DM with "From #directmessage:" instead of
#    "From DM with Drew Example:")
# ---------------------------------------------------------------------------


DREW = "U_HARPER"
BRIAR = "U_BRIAR"
BOT = "U_NEOBOT"


def _dm_payload(channel_id: str, *, msg_text: str = "Briar wants the project update — can you help?"):
    return {
        "type": "message_action",
        "callback_id": ms.MESSAGE_SHORTCUT_CALLBACK_ID,
        "trigger_id": "trig.dm",
        "user": {"id": ALEX, "name": "alex"},
        # DM channels have no `name` in the payload — Slack returns
        # the placeholder string "directmessage" historically, which is
        # what was leaking into the prefix before this fix.
        "channel": {"id": channel_id, "name": "directmessage"},
        "message": {"text": msg_text, "ts": "1715000000.000100"},
    }


def _dm_client(
    *,
    members: list[str],
    user_profiles: dict[str, dict],
    replies: list[dict] | None = None,
    post_ts: str = "1715099999.000111",
):
    """DM-aware Slack client double. Wires conversations_members +
    users_info so the resolver can build a DM display name."""
    client = MagicMock()
    client.conversations_members.return_value = {"ok": True, "members": list(members)}

    def _users_info(user: str):
        prof = user_profiles.get(user) or {}
        return {"ok": True, "user": {"id": user, "profile": prof, "name": user}}

    client.users_info.side_effect = lambda **kw: _users_info(kw.get("user", ""))
    client.conversations_replies.return_value = {
        "ok": True, "messages": list(replies or []),
    }
    client.chat_postMessage.return_value = {
        "ok": True, "ts": post_ts, "channel": DM_CHANNEL,
    }
    return client


def test_dm_prefix_resolves_member_name(monkeypatch):
    """1:1 DM with Drew → prefix is "From DM with Drew Example:"
    and the dispatched event carries `forwarded_from="Drew Example"`
    so the prompt can pin the sender's name."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)
    client = _dm_client(
        members=[ALEX, DREW, BOT],
        user_profiles={
            DREW: {"display_name": "Drew Example", "real_name": "Drew Example"},
        },
        replies=[{"user": DREW, "text": "Briar asked for the project update"}],
    )
    captured: list[dict] = []

    ok = ms.handle_send_to_neo_shortcut(
        _dm_payload("D_HARPER"),
        client,
        dispatch=lambda event, *_: captured.append(event),
    )
    assert ok is True

    # The framing DM post used the resolved member name, NOT the raw
    # Slack `name` ("directmessage") that triggered the original bug.
    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert "From DM with Drew Example:" in framing
    assert "directmessage" not in framing
    # And the dispatched event carries the structured hint.
    assert len(captured) == 1
    assert captured[0]["forwarded_from"] == "Drew Example"


def test_mpim_prefix_resolves_members(monkeypatch):
    """mpim with Alex + Drew + Briar + bot → prefix is
    "From group DM with Drew, Briar:" with both non-Alex, non-bot
    member display names joined by ", ". No single `forwarded_from`
    (there isn't a single sender for a group DM)."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)
    client = _dm_client(
        members=[ALEX, DREW, BRIAR, BOT],
        user_profiles={
            DREW: {"display_name": "Drew"},
            BRIAR: {"display_name": "Briar"},
        },
        replies=[{"user": DREW, "text": "let's sync on the rollout"}],
    )
    captured: list[dict] = []

    ok = ms.handle_send_to_neo_shortcut(
        _dm_payload("G_MPIM_NCV"),
        client,
        dispatch=lambda event, *_: captured.append(event),
    )
    assert ok is True
    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert "From group DM with Drew, Briar:" in framing
    assert len(captured) == 1
    # No single sender → no resolved hint passed through.
    assert captured[0]["forwarded_from"] is None


def test_public_channel_prefix_unchanged(monkeypatch):
    """Public channel id starts with C and has a name → keep the
    legacy "From #channel-name:" prefix. No conversations.members /
    users.info round-trips for the public channel path."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)
    client = _build_client(replies=[
        {"user": "U_FINLEY", "text": "kicking off the analysis"},
    ])
    captured: list[dict] = []

    ok = ms.handle_send_to_neo_shortcut(
        _message_shortcut_payload(),
        client,
        dispatch=lambda event, *_: captured.append(event),
    )
    assert ok is True
    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert f"From #{SOURCE_CHANNEL_NAME}:" in framing
    # The public-channel path doesn't touch the DM-resolver API.
    assert client.conversations_members.call_count == 0
    assert client.users_info.call_count == 0
    # And no sender hint, because channels don't have one.
    assert captured[0]["forwarded_from"] is None


def test_forwarded_from_hint_in_prompt_context(monkeypatch):
    """Spec: `forwarded_from` field populated in the dict that the
    shortcut hands off to dispatch (= the dict bot._process unpacks
    before calling runner.run). Without this, the prompt-side hint
    has no input."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)
    client = _dm_client(
        members=[ALEX, DREW, BOT],
        user_profiles={DREW: {"display_name": "Drew Example"}},
        replies=[{"user": DREW, "text": "ping"}],
    )
    captured: list[dict] = []

    ms.handle_send_to_neo_shortcut(
        _dm_payload("D_HARPER"),
        client,
        dispatch=lambda event, *_: captured.append(event),
    )
    assert "forwarded_from" in captured[0]
    assert captured[0]["forwarded_from"] == "Drew Example"


def test_manifest_lists_shortcut_callback_ids():
    # The manifest a human pastes is rendered from the shipped template (S3:
    # the old hand-synced manifest JSON is gone).
    import json
    from neo.domain import app_setup
    manifest = json.loads(app_setup.render_manifest(
        "slack", "https://neo.example.org", fmt="json"))
    shortcuts = (manifest.get("features") or {}).get("shortcuts") or []
    callback_ids = {s.get("callback_id") for s in shortcuts}
    assert ms.MESSAGE_SHORTCUT_CALLBACK_ID in callback_ids
    assert ms.GLOBAL_SHORTCUT_CALLBACK_ID in callback_ids
    # Interactivity MUST be on for shortcuts to dispatch.
    interactivity = (manifest.get("settings") or {}).get("interactivity") or {}
    assert interactivity.get("is_enabled") is True


def test_shortcut_callback_ids_carry_the_neo_name():
    # External contract renamed with the legacy purge: the Slack app's
    # shortcuts are registered under these ids (the cutover runbook re-pastes
    # the manifest), so they must not drift back.
    assert ms.MESSAGE_SHORTCUT_CALLBACK_ID == "send_to_neo"
    assert ms.GLOBAL_SHORTCUT_CALLBACK_ID == "ask_neo"
    assert ms.ASK_MODAL_CALLBACK_ID == "ask_neo_modal"
    assert ms.DELETE_SHORTCUT_CALLBACK_ID == "delete_neo_post"


# ---------------------------------------------------------------------------
# 8. Enrichment blocks: ## Sender, ## Channel, ## Surrounding context (±24h)
#    (bug: shortcut-forward-richer-context — forwarded
#    third-person quote left Claude with no surrounding context to act on)
# ---------------------------------------------------------------------------


def _enriched_client(
    *,
    history: list[dict] | Exception | None = None,
    history_pages: list[dict] | None = None,
    info_channel: dict | None = None,
    members: list[str] | None = None,
    user_profiles: dict[str, dict] | None = None,
    replies: list[dict] | None = None,
    post_ts: str = "1715099999.000111",
):
    """Slack client double wired with the additional APIs the enriched
    shortcut now reaches for: conversations.history,
    conversations.info, users.info, conversations.members.

    ``history`` returns a single page; ``history_pages`` returns a
    list of pre-built response dicts in order (one per call). Pass an
    Exception to ``history`` to make conversations_history raise.
    """
    client = MagicMock()
    if isinstance(history, Exception):
        client.conversations_history.side_effect = history
    elif history_pages is not None:
        client.conversations_history.side_effect = list(history_pages)
    elif history is not None:
        client.conversations_history.return_value = {
            "ok": True, "messages": list(history), "has_more": False,
        }
    # If none of the above, leave conversations_history as a default
    # MagicMock — our code is defensive against non-dict returns.

    if info_channel is not None:
        client.conversations_info.return_value = {
            "ok": True, "channel": dict(info_channel),
        }

    if members is not None:
        client.conversations_members.return_value = {
            "ok": True, "members": list(members),
        }

    profiles = user_profiles or {}

    def _users_info(user: str):
        prof = profiles.get(user) or {}
        return {
            "ok": True,
            "user": {
                "id": user, "profile": dict(prof), "name": user,
                "is_bot": bool(prof.get("_is_bot", False)),
            },
        }

    client.users_info.side_effect = lambda **kw: _users_info(kw.get("user", ""))

    client.conversations_replies.return_value = {
        "ok": True, "messages": list(replies or []),
    }
    client.chat_postMessage.return_value = {
        "ok": True, "ts": post_ts, "channel": DM_CHANNEL,
    }
    return client


def _channel_payload(
    *,
    channel_id: str,
    channel_name: str,
    msg_text: str = "anchor",
    msg_ts: str = "1715005000.000000",
    msg_user: str = DREW,
):
    return {
        "type": "message_action",
        "callback_id": ms.MESSAGE_SHORTCUT_CALLBACK_ID,
        "trigger_id": "trig.enrich",
        "user": {"id": ALEX, "name": "alex"},
        "channel": {"id": channel_id, "name": channel_name},
        "message": {"text": msg_text, "ts": msg_ts, "user": msg_user},
    }


def test_surrounding_context_pulled_for_channel(monkeypatch):
    """Spec: shortcut fires on a channel message → conversations.history
    pulled with a ±24h window, all surrounding messages appear in the
    dispatched body in chronological order, with the >>> THIS IS THE
    FORWARDED MESSAGE <<< marker on the clicked anchor."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)
    anchor_ts = "1715005000.000000"
    # Slack returns newest-first; the handler must sort chronologically.
    history_msgs = [
        {"user": DREW, "ts": "1715008000.000000", "text": "ok thanks"},
        {"user": ALEX, "ts": "1715006000.000000", "text": "got it"},
        {"user": DREW, "ts": anchor_ts, "text": "anchor message"},
        {"user": DREW, "ts": "1715004000.000000", "text": "earlier ask"},
        {"user": ALEX, "ts": "1715002000.000000", "text": "much earlier"},
    ]
    client = _enriched_client(
        history=history_msgs,
        info_channel={
            "id": "C_TEST", "name": "test-channel",
            "is_channel": True, "num_members": 5,
        },
        user_profiles={
            DREW: {"display_name": "Drew"},
            ALEX: {"display_name": "Alex"},
        },
        replies=[{"user": DREW, "ts": anchor_ts, "text": "anchor message"}],
    )
    captured: list[dict] = []

    ok = ms.handle_send_to_neo_shortcut(
        _channel_payload(
            channel_id="C_TEST", channel_name="test-channel",
            msg_ts=anchor_ts,
        ),
        client,
        dispatch=lambda event, *_: captured.append(event),
    )
    assert ok is True

    # conversations.history was called with the symmetric ±24h window.
    client.conversations_history.assert_called()
    hist_kwargs = client.conversations_history.call_args.kwargs
    assert hist_kwargs["channel"] == "C_TEST"
    anchor_f = float(anchor_ts)
    assert float(hist_kwargs["oldest"]) == anchor_f - 86400
    assert float(hist_kwargs["latest"]) == anchor_f + 86400
    assert hist_kwargs["inclusive"] is True

    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert "## Surrounding context (±24h)" in framing
    assert ">>> THIS IS THE FORWARDED MESSAGE <<<" in framing
    for text in ("ok thanks", "got it", "anchor message", "earlier ask",
                 "much earlier"):
        assert text in framing
    # Chronological order within the surrounding-context block.
    sc = framing[framing.find("## Surrounding context"):]
    assert sc.find("much earlier") < sc.find("earlier ask") \
        < sc.find("anchor message") < sc.find("got it") \
        < sc.find("ok thanks")
    # The dispatched event carries the same enriched text.
    assert "## Surrounding context (±24h)" in captured[0]["text"]


def test_surrounding_context_skipped_for_bot_dm(monkeypatch):
    """Shortcut fires from inside Alex's 1:1 DM with the bot (no other
    members) → handler skips conversations.history. Empty/recursive
    context would just bloat the prompt."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)
    client = _enriched_client(
        info_channel={"id": "D_BOT", "is_im": True},
        members=[ALEX, BOT],
        user_profiles={ALEX: {"display_name": "Alex"}},
        replies=[{"user": ALEX, "ts": "1.0", "text": "hi"}],
    )

    payload = {
        "type": "message_action",
        "callback_id": ms.MESSAGE_SHORTCUT_CALLBACK_ID,
        "trigger_id": "trig.botdm",
        "user": {"id": ALEX, "name": "alex"},
        "channel": {"id": "D_BOT", "name": "directmessage"},
        "message": {"text": "hi", "ts": "1.0", "user": ALEX},
    }
    ms.handle_send_to_neo_shortcut(
        payload, client, dispatch=lambda *a, **kw: None,
    )

    assert client.conversations_history.call_count == 0
    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert "## Surrounding context" not in framing


def test_sender_block_includes_email(monkeypatch):
    """users.info returns profile.email → "- Email: <addr>" line lands
    in the dispatched DM body alongside display name + user id."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)
    client = _enriched_client(
        info_channel={"id": "C_TEST", "name": "test", "is_channel": True},
        user_profiles={
            DREW: {
                "display_name": "Drew Example",
                "real_name": "Drew Example",
                "email": "drew@example.com",
            },
        },
        replies=[{"user": DREW, "ts": "1.0", "text": "ask"}],
    )
    ms.handle_send_to_neo_shortcut(
        _channel_payload(channel_id="C_TEST", channel_name="test",
                         msg_ts="1.0", msg_text="ask"),
        client,
        dispatch=lambda *a, **kw: None,
    )
    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert "## Sender" in framing
    assert "- Display name: Drew Example" in framing
    assert "- Real name: Drew Example" in framing
    assert "- Email: drew@example.com" in framing
    assert f"- User ID: {DREW}" in framing
    assert "- Bot/human: human" in framing


def test_sender_block_omits_email_when_missing(monkeypatch):
    """users.info returns no email → the "- Email:" line is absent
    entirely. Must NOT render "Email: None" / "Email: " — both would
    waste prompt tokens and pollute the structured block."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)
    client = _enriched_client(
        info_channel={"id": "C_TEST", "name": "test", "is_channel": True},
        user_profiles={DREW: {"display_name": "Drew Example"}},
        replies=[{"user": DREW, "ts": "1.0", "text": "ask"}],
    )
    ms.handle_send_to_neo_shortcut(
        _channel_payload(channel_id="C_TEST", channel_name="test",
                         msg_ts="1.0", msg_text="ask"),
        client,
        dispatch=lambda *a, **kw: None,
    )
    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert "## Sender" in framing
    assert "- Email:" not in framing
    assert "Email: None" not in framing


def test_channel_block_for_mpim(monkeypatch):
    """mpim with Alex + Drew + Briar + bot → Channel block lists
    the 2 non-Alex, non-bot member names + a member count."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)
    client = _enriched_client(
        info_channel={
            "id": "G_MPIM", "name": "mpdm-alex--drew--briar-1",
            "is_mpim": True, "num_members": 4,
        },
        members=[ALEX, DREW, BRIAR, BOT],
        user_profiles={
            DREW: {"display_name": "Drew"},
            BRIAR: {"display_name": "Briar"},
        },
        replies=[{"user": DREW, "ts": "1.0", "text": "hi"}],
    )
    ms.handle_send_to_neo_shortcut(
        _channel_payload(channel_id="G_MPIM",
                         channel_name="mpdm-alex--drew--briar-1",
                         msg_ts="1.0", msg_text="hi", msg_user=DREW),
        client,
        dispatch=lambda *a, **kw: None,
    )
    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert "## Channel" in framing
    assert "- Type: mpim" in framing
    assert "- Member count: 4" in framing
    assert "- Other members:" in framing
    assert "  - Drew" in framing
    assert "  - Briar" in framing


def test_channel_block_caps_member_list(monkeypatch):
    """Private channel with 15 non-Alex, non-bot members → first 10
    listed, then "+5 more". Prevents prompt bloat on big channels."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)
    other_uids = [f"U_MEM{i:02d}" for i in range(15)]
    profiles = {uid: {"display_name": f"Member{i}"}
                for i, uid in enumerate(other_uids)}
    client = _enriched_client(
        info_channel={
            "id": "C_PRIV", "name": "private-room",
            "is_channel": True, "is_private": True, "num_members": 17,
        },
        members=[ALEX, BOT] + other_uids,
        user_profiles=profiles,
        replies=[{"user": other_uids[0], "ts": "1.0", "text": "hi"}],
    )
    ms.handle_send_to_neo_shortcut(
        _channel_payload(channel_id="C_PRIV", channel_name="private-room",
                         msg_ts="1.0", msg_text="hi",
                         msg_user=other_uids[0]),
        client,
        dispatch=lambda *a, **kw: None,
    )
    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    assert "## Channel" in framing
    assert "- Type: private_channel" in framing
    # First 10 listed.
    for i in range(10):
        assert f"  - Member{i}" in framing
    # Overflow marker — exactly 5 unlisted.
    assert "  - +5 more" in framing
    # 11th+ NOT enumerated by name.
    for i in range(10, 15):
        assert f"  - Member{i}\n" not in framing


def test_history_pagination(monkeypatch):
    """conversations.history returns has_more=True with a next_cursor →
    handler pages forward until has_more=False (or hits the 200-message
    cap). Each page's cursor reaches the next call."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)

    pages = [
        {
            "ok": True,
            "messages": [
                {"user": DREW, "ts": f"100.{i:02d}",
                 "text": f"page1_{i}"} for i in range(50)
            ],
            "has_more": True,
            "response_metadata": {"next_cursor": "CURSOR2"},
        },
        {
            "ok": True,
            "messages": [
                {"user": DREW, "ts": f"101.{i:02d}",
                 "text": f"page2_{i}"} for i in range(50)
            ],
            "has_more": True,
            "response_metadata": {"next_cursor": "CURSOR3"},
        },
        {
            "ok": True,
            "messages": [
                {"user": DREW, "ts": f"102.{i:02d}",
                 "text": f"page3_{i}"} for i in range(50)
            ],
            "has_more": False,
        },
    ]
    client = _enriched_client(
        history_pages=pages,
        info_channel={"id": "C_PAGE", "name": "paged",
                      "is_channel": True, "num_members": 8},
        user_profiles={DREW: {"display_name": "Drew"}},
        replies=[{"user": DREW, "ts": "100.00", "text": "page1_0"}],
    )

    ms.handle_send_to_neo_shortcut(
        _channel_payload(channel_id="C_PAGE", channel_name="paged",
                         msg_ts="100.00", msg_text="page1_0"),
        client,
        dispatch=lambda *a, **kw: None,
    )

    # 3 pages requested, in order, with the right cursor each time.
    assert client.conversations_history.call_count == 3
    calls = client.conversations_history.call_args_list
    assert "cursor" not in calls[0].kwargs
    assert calls[1].kwargs.get("cursor") == "CURSOR2"
    assert calls[2].kwargs.get("cursor") == "CURSOR3"

    framing = client.chat_postMessage.call_args_list[0].kwargs["text"]
    # All three pages reached the prompt.
    assert "page1_0" in framing
    assert "page2_0" in framing
    assert "page3_0" in framing


def test_history_pagination_respects_200_cap(monkeypatch):
    """Defensive check: even if Slack keeps paging with has_more=True,
    the handler stops after SURROUNDING_CAP messages have been
    collected, so the prompt can't run away."""
    monkeypatch.setenv("NEO_DM_CHANNEL", DM_CHANNEL)
    monkeypatch.setenv("SLACK_BOT_USER_ID", BOT)

    # Build a side-effect that always returns 50 fresh messages with
    # has_more=True. Forces the cap to be the stopper.
    counter = {"n": 0}

    def _always_more(**kw):
        i = counter["n"]
        counter["n"] += 1
        base = 200000 + i * 50
        return {
            "ok": True,
            "messages": [
                {"user": DREW, "ts": f"{base + j}.0",
                 "text": f"p{i}_m{j}"} for j in range(50)
            ],
            "has_more": True,
            "response_metadata": {"next_cursor": f"C{i + 1}"},
        }

    client = _enriched_client(
        info_channel={"id": "C_CAP", "name": "cap",
                      "is_channel": True, "num_members": 4},
        user_profiles={DREW: {"display_name": "Drew"}},
        replies=[{"user": DREW, "ts": "1.0", "text": "anchor"}],
    )
    client.conversations_history.side_effect = _always_more

    ms.handle_send_to_neo_shortcut(
        _channel_payload(channel_id="C_CAP", channel_name="cap",
                         msg_ts="1.0", msg_text="anchor"),
        client,
        dispatch=lambda *a, **kw: None,
    )

    # 200 cap with 50-per-page → at most 4 pages before we stop.
    # (Allow up to 5 to permit one over-fetch that's then trimmed.)
    assert client.conversations_history.call_count <= 5
