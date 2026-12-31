"""Orchestrator for @neo share-thread / add-person requests.

Flow:
1. Parse triggers via `share_intent.parse_share_intent`.
2. Resolve target_set = {initiator, ...targets, bot_user}.
3. If initiator != the super admin → park an approval + card for the super admin and STOP;
   the tap resumes at step 4 (D2/S5 — nothing blocks on a human).
4. Look up an existing channel for that set via
   `find_channel_for_members` (share-1 dependency — falls back to None
   when the index isn't populated yet, which just routes through the
   "create new" branch).
5. Post a prompt with one button per choice in the source thread.
6. Park state in `store.set_pending_share_decision`.
7. When the person who asked (or the super admin) presses a button,
   `answer_share_press` executes the chosen branch and clears state. Typing
   `1` does nothing any more: text can be written by a program that holds
   somebody's Slack access, a press can not.
8. Sweeper `expire_pending_shares` cleans up shares the super admin didn't decide
   within the configured timeout (default 10 min) and posts a
   "cancelled — the super admin didn't respond" reply.
"""
from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Callable

from neo.channels.share_intent import slack_channel_name

from neo.core.branding import owner_label as _owner_label


def _owner() -> str:
    """The approving owner's display name; "the owner" when unconfigured."""
    return _owner_label(default="the owner")


log = logging.getLogger("neo.share_handler")


def _share_thread_tool_handler(
    *,
    event: dict,
    client: Any,
    store: Any,
    target_user_ids: list[str] | None = None,
    **_kw: Any,
) -> str:
    """Tool-call entry point registered with claude_tools.

    Wraps `handle_share_request` so Claude can invoke it via the
    `[TOOL_CALL: share_thread {...}]` marker. The implementation is
    `handle_share_request` itself — same code path, different signature.
    `initiator` is taken from the source event's `user` (whoever sent the
    Slack message that triggered this Claude run).
    """
    initiator = event.get("user") or _primary_user_id()
    targets = [u for u in (target_user_ids or []) if isinstance(u, str) and u]
    return handle_share_request(
        event, client, store,
        target_user_ids=targets, initiator=initiator,
    )


def _register_tools() -> None:
    """Side-effect-on-import: register share_thread with claude_tools.

    Wrapped in a function so it can be re-run from tests (the registry
    is module-level state and unittest fixtures may want to refresh it).
    """
    try:
        from neo.core.claude_tools import ToolSpec, register_tool  # type: ignore
    except ImportError:
        # claude_tools is part of this package — should always be
        # importable in production. Silent fall-through keeps unit tests
        # that only import share_handler in isolation working.
        return
    register_tool(ToolSpec(
        name="share_thread",
        description=(
            "Share / forward the CURRENT Slack thread with one or more "
            "other Slack users (look them up via "
            "mcp__claude_ai_Slack__slack_search_users when names aren't "
            "obvious user_ids). Only invoke when the requester explicitly asks to "
            "add, share with, loop in, include, or forward to specific "
            "people — never speculatively."
        ),
        arg_schema='{"target_user_ids": ["<slack user id>", "<slack user id>"]}',
        example='[TOOL_CALL: share_thread {"target_user_ids": ["<slack user id>"]}]',
        handler=_share_thread_tool_handler,
    ))


_register_tools()


def _default_create_channel(
    client: Any,
    *,
    name: str,
    member_ids: set,
    initiator: str,
    forward: bool,
    source_channel: str,
    source_thread: str,
    store: Any,
) -> dict:
    """Actually create a private channel via Slack API + invite members
    + (optionally) forward source thread context.

    Returns {"channel_id": "...", "channel_name": "..."} on success,
    or {} on failure. The handler logs the API error so we can debug.
    """
    bot_user = _bot_user_id()
    try:
        resp = client.conversations_create(name=name, is_private=True)
        ch = resp.get("channel", {})
        channel_id = ch.get("id")
        if not channel_id:
            log.error("conversations.create returned no channel id: %s", resp)
            return {}
        # Invite everyone except the bot (it's already in as creator)
        to_invite = [u for u in member_ids if u != bot_user]
        if to_invite:
            try:
                _safe_invite(
                    client, channel=channel_id, users=",".join(to_invite),
                )
            except ChannelArchivedError:
                # A brand-new channel can't be archived — but if Slack
                # surfaces this we want it loud rather than swallowed.
                raise
            except Exception as e:
                log.warning(
                    "conversations.invite partial failure (channel=%s users=%s): %s",
                    channel_id, to_invite, e,
                )
        # Forward source thread on `forward=True`
        if forward:
            try:
                from neo.channels.thread_forward import forward_thread as _ft  # type: ignore
                from neo.core.privacy_posture import classify_channel as _classify  # type: ignore
                posture = _classify(list(member_ids), client)
                _ft(
                    source_channel=source_channel,
                    source_thread_ts=source_thread,
                    target_channel=channel_id,
                    posture=posture,
                    client=client,
                )
            except Exception:
                log.exception("forward_thread failed; channel created but not forwarded")
        # Update local index so the channel is reusable next share
        try:
            from neo.channels.channel_membership import index_channel  # type: ignore
            index_channel(
                store, channel_id, "private_channel", name, set(member_ids),
            )
        except Exception:
            log.exception("channel-membership index update failed")
        return {"channel_id": channel_id, "channel_name": name}
    except Exception as e:
        log.exception("conversations.create failed for name=%s: %s", name, e)
        return {}


# Default 10-minute pending-state timeout. Matches the ticket's acceptance
# criterion ("Pending-share state is cleaned up on timeout (default 10 min)").
PENDING_SHARE_TIMEOUT_SECS = 10 * 60

# Veto poll defaults — short by Slack standards because the super admin is reactive.


# Map shorthand keywords to the canonical decision option (1/2/3) for each
# branch. Forward/link/cancel for the "channel already exists" case;
# new/freshstart/cancel for the "create new channel" case. Keyed by lower-
# cased first token of the reply.
_REUSE_KEYWORDS = {
    "1": "forward", "forward": "forward",
    "2": "link", "link": "link",
    "3": "cancel", "cancel": "cancel",
}
_CREATE_KEYWORDS = {
    "1": "create_forward", "forward": "create_forward", "new": "create_forward",
    "2": "create_only", "fresh": "create_only", "freshstart": "create_only",
    "3": "cancel", "cancel": "cancel",
}


def _primary_user_id() -> str:
    """The super admin's Slack user id (org_people.slack_primary_user_id:
    env, else the configured data owners). '' when unconfigured."""
    from neo.domain import org_people
    return org_people.slack_primary_user_id()


def _bot_user_id() -> str | None:
    """Neo's Slack user id (or None if unset — handler still works,
    we just won't add the bot to the target_set explicitly)."""
    return (
        os.environ.get("NEO_SLACK_BOT_USER_ID")
        or os.environ.get("SLACK_BOT_USER_ID")
        or None
    )


def _resolve_user_names(client: Any, user_ids: list[str]) -> list[str]:
    """Best-effort `users.info` lookup for display names.

    Falls back to the raw user_id if the API call fails (tests inject a
    fake client without `users_info` — that's fine, we just see Uxxx in
    the prompt). Always returns one name per input id.
    """
    names: list[str] = []
    users_info = getattr(client, "users_info", None)
    for uid in user_ids:
        nm: str | None = None
        if callable(users_info):
            try:
                resp = users_info(user=uid)
                # slack_sdk responses act like dicts AND have .get("user")
                user_obj = (resp or {}).get("user") if isinstance(resp, dict) else (
                    resp.get("user") if resp is not None else None
                )
                if user_obj:
                    profile = user_obj.get("profile") or {}
                    nm = (
                        profile.get("display_name")
                        or profile.get("real_name")
                        or user_obj.get("name")
                    )
            except Exception:  # pragma: no cover — defensive
                nm = None
        names.append((nm or uid).strip() or uid)
    return names


def _find_channel_for_members_safe(
    store: Any, target_set: set[str], client: Any = None,
) -> dict | None:
    """Call into share-1's `find_channel_for_members` if it's available.

    Share-1 isn't implemented yet on this branch — when it lands, this
    function will resolve the import and return real cached channels.
    Until then, we always return None and the handler routes into the
    "create new channel" branch, which is the safe default.

    A store method `get_channel_by_member_hash` (also from share-1) is
    used opportunistically if present.

    When `client` is passed, share-6's is_archived double-check runs:
    a candidate that's been archived in Slack since we indexed it is
    skipped (and evicted from the local index) instead of forwarding
    a thread into a tomb.
    """
    try:
        from neo.channels.channel_membership import find_channel_for_members  # type: ignore
    except ImportError:
        return None
    try:
        return find_channel_for_members(store, set(target_set), slack_client=client)
    except Exception:  # pragma: no cover — defensive
        return None


class ChannelArchivedError(RuntimeError):
    """Raised when a Slack write hits an archived channel.

    The Slack SDK surfaces this as a generic SlackApiError whose
    `response["error"]` is `"channel_is_archived"`. Until share-6, that
    error was caught by broad `except Exception` blocks in the share
    flow and the bot would post a "Forwarded into <#archived>"
    confirmation while nothing actually landed in the target channel.

    Anywhere we write into a channel we don't fully trust — share-flow
    forwards, post-create invites, the source-thread confirmation —
    `_post` / `_safe_invite` now translate the underlying error into
    this dedicated class. Callers that want to surface a clean message
    can catch it explicitly; any broad `except Exception` will still
    catch but the dedicated type makes the silent-success regression
    impossible to reintroduce by accident.
    """


def _is_channel_archived_error(exc: BaseException) -> bool:
    """True if `exc` looks like Slack's channel_is_archived error.

    We don't import slack_sdk at module level (the test doubles don't
    have it), so duck-type instead: inspect a `.response` attribute
    that quacks like a dict, then fall back to scanning str(exc).
    """
    response = getattr(exc, "response", None)
    if response is not None:
        try:
            data = response.data if hasattr(response, "data") else response
            err = (data or {}).get("error") if isinstance(data, dict) else ""
        except Exception:  # pragma: no cover — defensive
            err = ""
        if err == "channel_is_archived":
            return True
    return "channel_is_archived" in (str(exc) or "")


def _post(client: Any, *, channel: str, thread_ts: str, text: str,
          blocks: list | None = None) -> str:
    """Thin wrapper so tests can use a fake client with chat_postMessage.

    Re-raises `channel_is_archived` Slack errors as
    `ChannelArchivedError` (share-6) so the share-flow's outer
    try/finally + dispatch_tool_calls' broad `except Exception` log
    them loudly instead of letting the bot post a "Forwarded into
    <#archived>" confirmation while nothing actually lands in the
    target.

    Returns the new message's ts ("" when Slack did not say).
    """
    post = getattr(client, "chat_postMessage", None)
    if not callable(post):  # pragma: no cover — defensive
        return ""
    try:
        resp = post(channel=channel, thread_ts=thread_ts, text=text,
                    **({"blocks": blocks} if blocks else {}))
    except Exception as e:
        if _is_channel_archived_error(e):
            raise ChannelArchivedError(
                f"chat.postMessage into {channel}: channel_is_archived"
            ) from e
        raise
    try:
        return str(resp.get("ts") or "")
    except AttributeError:
        return ""


def _safe_invite(client: Any, *, channel: str, users: str) -> None:
    """conversations.invite that re-raises channel_is_archived loudly.

    Other invite failures (already_in_channel, missing_scope, etc.) are
    logged + swallowed by the caller — those are expected on retry.
    """
    invite = getattr(client, "conversations_invite", None)
    if not callable(invite):  # pragma: no cover — defensive
        return
    try:
        invite(channel=channel, users=users)
    except Exception as e:
        if _is_channel_archived_error(e):
            raise ChannelArchivedError(
                f"conversations.invite into {channel}: channel_is_archived"
            ) from e
        raise


def build_reuse_prompt(
    existing: dict, target_user_ids: list[str], names: list[str],
) -> str:
    label = existing.get("channel_name") or existing.get("channel_id") or "?"
    return (
        f"Found existing channel `{label}` with this group.\n"
        f"1. Forward this thread's context there + continue\n"
        f"2. Share link only (read-only)\n"
        f"3. Don't forward, just continue here"
    )


def build_create_prompt(target_user_ids: list[str], names: list[str]) -> str:
    name_blob = " + ".join(names) if names else "the requested people"
    return (
        f"No matching channel found.\n"
        f"1. Create private channel for you + {name_blob} and forward "
        f"this thread's context\n"
        f"2. Create the channel, no forward (start fresh)\n"
        f"3. Cancel"
    )


SHARE_PICK_ACTIONS = tuple(f"neo_share_pick_{n}" for n in "123")
_PICK_LABELS = {
    "forward": "Forward it there", "link": "Share a link only",
    "create_forward": "Create and forward", "create_only": "Create, start fresh",
    "cancel": "Cancel",
}


def _pick_blocks(prompt: str, existing_channel_id: str | None) -> list[dict]:
    table = _REUSE_KEYWORDS if existing_channel_id else _CREATE_KEYWORDS
    return [
        {"type": "section", "text": {"type": "mrkdwn", "text": prompt}},
        {"type": "actions", "elements": [
            {"type": "button", "action_id": act, "value": table[n],
             "text": {"type": "plain_text", "text": f"{n}. {_PICK_LABELS[table[n]]}"}}
            for n, act in zip("123", SHARE_PICK_ACTIONS)]},
    ]


SHARE_APPROVE_ACTION = "echo_share_approve"
SHARE_DENY_ACTION = "echo_share_deny"


def request_share_approval(
    client: Any,
    store: Any,
    *,
    initiator: str,
    target_user_ids: list[str],
    source_channel: str,
    source_thread: str,
    now: int | None = None,
) -> str:
    """Ask the owner to approve a non-owner's share request — WITHOUT WAITING.

    This replaces ``dm_owner_for_share_veto`` (D2/S5), which posted into a DM
    and then blocked the turn's worker thread for up to 60 seconds polling
    ``reactions.get`` for a ✅. Three things were wrong with that beyond the
    blocking: approval was an EMOJI (whoever could react in that DM was the
    approver — no host-verified identity anywhere in the path), silence
    denied, and the whole decision lived only in that thread's memory, so a
    restart lost it.

    Now it is an approval ROW plus a card with real buttons. The row is the
    record; the tap is resolved host-side against the owner; nothing blocks.

    Returns the request id, or "" if the ask could not be made at all (in
    which case the caller must NOT tell anyone an approval is pending).
    """
    import uuid

    owner_id = _primary_user_id()
    from neo.domain import org_people
    dm_channel = org_people.slack_primary_dm() or owner_id
    if not dm_channel:
        log.warning("share approval: nowhere to ask the owner")
        return ""

    request_id = uuid.uuid4().hex
    ts_now = int(now if now is not None else time.time())
    targets_blob = ", ".join(f"<@{u}>" for u in target_user_ids) or "(no one)"
    try:
        import json as _json

        store.create_pending_approval(
            request_id=request_id, channel_id=source_channel,
            thread_ts=source_thread, requester_id=initiator,
            owner_id=owner_id,
            request_text=f"share thread with {targets_blob}",
            held_reply="", now=ts_now, surface="slack_share",
            post_ctx_json=_json.dumps({
                "initiator": initiator,
                "target_user_ids": list(target_user_ids),
                "source_channel": source_channel,
                "source_thread": source_thread,
            }),
        )
    except Exception:
        log.warning("share approval: could not park the request", exc_info=True)
        return ""

    blocks = [
        {"type": "section", "text": {"type": "mrkdwn", "text": (
            f":raising_hand: *Share request* — <@{initiator}> wants to share "
            f"thread `{source_channel}/{source_thread}` with {targets_blob}."
        )}},
        {"type": "actions", "elements": [
            {"type": "button", "style": "primary", "action_id": SHARE_APPROVE_ACTION,
             "text": {"type": "plain_text", "text": "Approve"},
             "value": request_id},
            {"type": "button", "style": "danger", "action_id": SHARE_DENY_ACTION,
             "text": {"type": "plain_text", "text": "Deny"},
             "value": request_id},
        ]},
    ]
    try:
        from neo.domain.app_plugins.slack import transmit as slack_transmit

        slack_transmit.post(
            channel=dm_channel,
            text=f"Share request from <@{initiator}>",
            blocks=blocks, armed_by=_requester_email(store, initiator),
            payload_ref=request_id,
        )
    except Exception:
        log.warning("share approval: could not post the card req=%s",
                    request_id, exc_info=True)
        # The row is parked and the owner can still approve from the app; the
        # caller's "I've asked" is therefore still true.
    return request_id


def _requester_email(store: Any, slack_user_id: str) -> str | None:
    """The initiator's canonical email, for attribution on the ask."""
    try:
        from neo.core import identity  # type: ignore

        return identity.resolve_identity(slack_user_id=slack_user_id, store=store)
    except Exception:  # noqa: BLE001
        return None


def continue_share_after_approval(client: Any, store: Any, ctx: dict,
                                  *, now: int | None = None) -> str:
    """The half of the share flow that runs ONCE A HUMAN HAS APPROVED.

    Split out of ``handle_share_request`` so the approved path and the
    owner's own (never-asked) path run the same code: resolve the target
    names, find an existing channel for that member set, post the numbered
    prompt in the source thread, and park the pending decision.
    """
    initiator = str(ctx.get("initiator") or "")
    target_user_ids = [u for u in (ctx.get("target_user_ids") or []) if u]
    source_channel = str(ctx.get("source_channel") or "")
    source_thread = str(ctx.get("source_thread") or "")
    ts_now = int(now if now is not None else time.time())

    bot_user = _bot_user_id()
    target_set: set[str] = {initiator, *target_user_ids}
    if bot_user:
        target_set.add(bot_user)

    names = _resolve_user_names(client, target_user_ids)
    existing = _find_channel_for_members_safe(store, target_set, client=client)
    if existing:
        prompt = build_reuse_prompt(existing, target_user_ids, names)
        existing_channel_id = existing.get("channel_id")
        result = "proposed_reuse"
    else:
        prompt = build_create_prompt(target_user_ids, names)
        existing_channel_id = None
        result = "proposed_create"

    prompt_ts = _post(client, channel=source_channel, thread_ts=source_thread,
                      text=prompt, blocks=_pick_blocks(prompt, existing_channel_id))
    store.set_pending_share_decision(
        channel=source_channel,
        thread_ts=source_thread,
        target_set=sorted(target_set),
        existing_channel_id=existing_channel_id,
        initiator=initiator,
        created_at=ts_now,
        prompt_ts=prompt_ts,
    )
    return result


def handle_share_request(
    event: dict,
    client: Any,
    store: Any,
    *,
    target_user_ids: list[str],
    initiator: str,
    now: int | None = None,
) -> str:
    """Top-level entry — call this when `parse_share_intent` returned ids.

    Returns one of: "proposed_reuse", "proposed_create", "pending_approval",
    "vetoed", "no_targets". Side effects: posts the numbered prompt in the
    source thread and parks state via `store.set_pending_share_decision` —
    or, for a non-owner initiator, parks an approval and stops until a human
    taps it (``veto_kwargs`` is gone with the poll it tuned).
    """
    source_channel = event["channel"]
    source_thread = event.get("thread_ts") or event["ts"]
    now = int(now if now is not None else time.time())

    if not target_user_ids:
        _post(
            client, channel=source_channel, thread_ts=source_thread,
            text="I didn't catch who to share with — try `@neo add @name`.",
        )
        return "no_targets"

    if initiator != _primary_user_id():
        # ASK, DON'T WAIT (D2/S5). The ask is a card the owner taps; the turn
        # ends here. ``continue_share_after_approval`` runs on the tap.
        request_id = request_share_approval(
            client, store, initiator=initiator,
            target_user_ids=target_user_ids,
            source_channel=source_channel, source_thread=source_thread,
            now=now,
        )
        _post(
            client, channel=source_channel, thread_ts=source_thread,
            text=(f"Asked {_owner()} to approve this — I'll follow up here."
                  if request_id
                  else f"I couldn't reach {_owner()} to approve this share."),
        )
        return "pending_approval" if request_id else "vetoed"

    return continue_share_after_approval(
        client, store,
        {"initiator": initiator, "target_user_ids": target_user_ids,
         "source_channel": source_channel, "source_thread": source_thread},
        now=now,
    )


_FIRST_WORD_RE = re.compile(r"^[a-z0-9]+", re.IGNORECASE)


def _decision_keyword(text: str, existing_channel_id: str | None) -> str | None:
    """Return the canonical decision keyword for this reply, or None.

    Examples (with existing_channel_id set):
      "1" → "forward", "forward please" → "forward",
      "2" → "link", "3" → "cancel", "anything else" → None
    """
    if not text:
        return None
    stripped = text.strip().lower()
    m = _FIRST_WORD_RE.match(stripped)
    if not m:
        return None
    token = m.group(0)
    table = _REUSE_KEYWORDS if existing_channel_id else _CREATE_KEYWORDS
    return table.get(token)


def consume_share_decision_reply(event: dict, client: Any, store: Any) -> bool:
    """A typed `1`/`2`/`3` under an open share prompt: say where to press.

    It never acts. Returns True when it answered, so the text is not also run
    as a request; False when there is no open prompt here, or it is not this
    person's to answer.
    """
    channel = event.get("channel")
    thread_ts = event.get("thread_ts") or event.get("ts")
    if not channel or not thread_ts:
        return False
    pending = store.get_pending_share_decision(channel=channel, thread_ts=thread_ts)
    if not pending or event.get("user") not in _may_answer(pending):
        return False
    if _decision_keyword(event.get("text") or "",
                         pending.get("existing_channel_id")) is None:
        return False
    _post(client, channel=channel, thread_ts=thread_ts,
          text="Please press one of the buttons on the question above. "
               "Typing the number does nothing.")
    return True


def _may_answer(pending: dict) -> set[str]:
    return {u for u in (pending.get("initiator"), _primary_user_id()) if u}


def answer_share_press(
    client: Any,
    store: Any,
    *,
    channel: str,
    prompt_ts: str,
    user_id: str,
    decision: str,
    edited: bool = False,
    forward_thread: Callable[..., None] | None = None,
    create_channel: Callable[..., dict] | None = None,
    post_permalink: Callable[..., None] | None = None,
) -> str:
    """Do what the pressed button says. "" when it counted, else why not.

    Who pressed, and on which message, is what Slack stamped on the
    interaction. The message must be the one this prompt posted, unedited.

    Hooks (`forward_thread`, `create_channel`, `post_permalink`) are
    optional callbacks — when unset, default implementations are used
    that hit Slack directly via the `client`. Tests inject fakes.
    """
    pending = None if edited else store.pending_share_by_prompt(
        channel=channel, prompt_ts=prompt_ts)
    if not pending:
        return "This share question is no longer open. Please ask again."
    if not user_id or user_id not in _may_answer(pending):
        return "Only the person who asked can choose here."
    table = _REUSE_KEYWORDS if pending.get("existing_channel_id") else _CREATE_KEYWORDS
    if decision not in table.values():
        return "That is not one of the choices."
    if not store.claim_pending_share(channel=channel, prompt_ts=prompt_ts):
        return "This share question was already answered."
    thread_ts = pending["thread_ts"]
    # Bind store to the default create_channel so callers don't have to
    # plumb it through.
    if create_channel is None:
        def create_channel(*, name, member_ids, initiator, forward,
                            source_channel, source_thread):
            return _default_create_channel(
                client, name=name, member_ids=member_ids,
                initiator=initiator, forward=forward,
                source_channel=source_channel,
                source_thread=source_thread, store=store,
            )

    target_set = list(pending.get("target_set") or [])
    existing_channel_id = pending.get("existing_channel_id")
    initiator = pending.get("initiator")

    if decision == "forward":
        if forward_thread:
            forward_thread(
                source_channel=channel, source_thread=thread_ts,
                target_channel_id=existing_channel_id,
                target_set=target_set,
            )
        _post(client, channel=channel, thread_ts=thread_ts,
              text=f"Forwarded this thread into <#{existing_channel_id}>.")
    elif decision == "link":
        if post_permalink:
            post_permalink(
                source_channel=channel, source_thread=thread_ts,
                target_channel_id=existing_channel_id,
                target_set=target_set,
            )
        _post(client, channel=channel, thread_ts=thread_ts,
              text=f"Shared a link to this thread in <#{existing_channel_id}>.")
    elif decision == "create_forward":
        new_ch: dict = {}
        # Second-chance dedup: between prompt-post and user-pick-1,
        # another share request for the same set may have created
        # the channel. Re-check before creating a duplicate.
        # Owner-harper-bot got duplicated to
        # harper-owner-bot-test because two share
        # requests with the same set fired within seconds.
        existing_now = _find_channel_for_members_safe(
            store, set(target_set), client=client,
        )
        if existing_now and existing_now.get("channel_id"):
            ch_id = existing_now["channel_id"]
            log.info(
                "create_forward: skipping create — found existing "
                "channel %s with same member set, reusing instead",
                ch_id,
            )
            if forward_thread:
                forward_thread(
                    source_channel=channel, source_thread=thread_ts,
                    target_channel_id=ch_id, target_set=target_set,
                )
            _post(client, channel=channel, thread_ts=thread_ts,
                  text=f"Found existing channel <#{ch_id}> with that "
                       f"group — forwarded this thread there.")
            return ""
        if create_channel:
            # Channel name format: owner-harper-bot lowercased,
            # hyphenated, Slack-safe (^[a-z0-9-_]{1,80}$).
            names = _resolve_user_names(client, [
                uid for uid in target_set if uid not in (_bot_user_id(),)
            ])
            names.append("bot")
            ch_name = slack_channel_name(names)
            new_ch = create_channel(
                name=ch_name, member_ids=target_set,
                initiator=initiator, forward=True,
                source_channel=channel, source_thread=thread_ts,
            ) or {}
        new_id = (new_ch or {}).get("channel_id") or "new-channel"
        _post(client, channel=channel, thread_ts=thread_ts,
              text=f"Created <#{new_id}> and forwarded this thread.")
    elif decision == "create_only":
        new_ch = {}
        if create_channel:
            names = _resolve_user_names(client, [
                uid for uid in target_set if uid not in (_bot_user_id(),)
            ])
            names.append("bot")
            ch_name = slack_channel_name(names)
            new_ch = create_channel(
                name=ch_name, member_ids=target_set,
                initiator=initiator, forward=False,
                source_channel=channel, source_thread=thread_ts,
            ) or {}
        new_id = (new_ch or {}).get("channel_id") or "new-channel"
        _post(client, channel=channel, thread_ts=thread_ts,
              text=f"Created <#{new_id}> — fresh start, no forward.")
    elif decision == "cancel":
        _post(client, channel=channel, thread_ts=thread_ts,
              text="Cancelled — nothing shared.")
    return ""


def expire_pending_shares(
    client: Any,
    store: Any,
    *,
    now: int | None = None,
    timeout_secs: int = PENDING_SHARE_TIMEOUT_SECS,
) -> int:
    """Sweep + clear pending shares older than `timeout_secs`.

    For each expired entry, post a "cancelled — the super admin didn't respond"
    reply in the source thread (per the ticket Notes) and delete the
    pending row. Returns count expired.
    """
    now = int(now if now is not None else time.time())
    expired = store.list_expired_pending_shares(now=now, timeout_secs=timeout_secs)
    for row in expired:
        try:
            _post(
                client,
                channel=row["channel"],
                thread_ts=row["thread_ts"],
                text=f"share request cancelled — {_owner()} didn't respond.",
            )
        except Exception:  # pragma: no cover — defensive
            pass
        store.clear_pending_share_decision(
            channel=row["channel"], thread_ts=row["thread_ts"],
        )
    return len(expired)
