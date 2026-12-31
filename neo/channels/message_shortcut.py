"""Message + global shortcut handlers for Neo.

Slack's desktop "Forward message" UI hides bots (treats them as Apps
rather than People), so the super admin's mobile habit of forwarding a thread to
Neo doesn't work the same way on desktop. The canonical Slack fix
is a **message_action shortcut** that any app can register — one click
on the message's "More actions" menu POSTs the message + channel +
thread_ts to the bot, identically across desktop, mobile, and web.

This module owns the business logic for two shortcuts wired in bot.py:

  * ``send_to_neo`` (message shortcut) — fired from a message's
    "More actions" menu. Pulls the full thread via
    ``conversations.replies`` (parent + replies, because the super admin's mental
    model is "send this conversation", not "send this single line"),
    quotes it into a fresh DM in the super admin's Neo DM channel prefixed
    with ``From #<channel-name>:``, then dispatches through the normal
    DM path so the answer lands in the new DM thread (the source
    channel stays untouched).
  * ``ask_neo`` (global shortcut) — opens a modal with a single
    multi-line text input. On submission the text is posted as a fresh
    DM and dispatched like any other inbound DM.

ACL: both shortcuts must verify the firing user is the super admin (the workspace-
wide shortcut menu can't be hidden per-user). Non-the super admin triggers get a
silent drop — no reply, no log surfaceable via Slack metadata.

The handlers in bot.py are thin: they ``ack()`` immediately to stay
under Slack's 3s budget, then run these functions in a worker thread.
"""
from __future__ import annotations

import logging
import os
from typing import Any, Callable, Optional
from neo.core.branding import assistant_name as _brand

log = logging.getLogger("neo.message_shortcut")


# Slack callback IDs — kept here so tests + the manifest can import the
# canonical strings rather than literal-stringing them.
MESSAGE_SHORTCUT_CALLBACK_ID = "send_to_neo"
GLOBAL_SHORTCUT_CALLBACK_ID = "ask_neo"
ASK_MODAL_CALLBACK_ID = "ask_neo_modal"
ASK_MODAL_BLOCK_ID = "ask_block"
ASK_MODAL_ACTION_ID = "ask_input"
DELETE_SHORTCUT_CALLBACK_ID = "delete_neo_post"
# Reactions that trigger delete-self when added to a Neo post by the super admin.
# Slack normalizes emoji names without colons. `wastebasket` is the canonical
# trash icon; `x` and `no_entry_sign` are accepted aliases for muscle-memory.
DELETE_REACTIONS = frozenset(("wastebasket", "x", "no_entry_sign"))


def handle_delete_neo_post(
    *,
    channel_id: str,
    message_ts: str,
    user_id: str,
    client: Any,
    message_bot_id: Optional[str] = None,
    message_user_id: Optional[str] = None,
    enforce_user_allowlist: bool = True,
) -> bool:
    """Delete a Neo-authored message via ``chat.delete``. Guarded:

    1. By default, the triggering user MUST be on the allowlist (owner decision).
       Other users silently ignored — same contract as
       ``handle_send_to_neo``. Callers may pass
       ``enforce_user_allowlist=False`` to skip this gate; the
       reaction-poll path uses that escape hatch for :wastebasket: in
       shared (multi-user) channels, where the bot-authored check is
       the real safety boundary (anyone in the channel may delete a
       bot post they don't want shown, but never a user-authored one).
    2. The target message MUST be authored by the bot itself. We check
       both the message's ``bot_id`` (Slack sets this for app posts)
       AND the message's ``user`` field against ``NEO_SLACK_BOT_USER_ID``.
       Deleting a non-bot post would require admin scopes we don't grant.

    Returns True on successful delete, False on any deny / failure.
    Logs structurally so each invocation shows up in the journal with
    the trigger source (reaction vs shortcut).
    """
    if enforce_user_allowlist and not is_allowed_user(user_id):
        log.warning(
            "delete_neo_post: silently denied user=%s (not the owner)",
            user_id,
        )
        return False
    if not channel_id or not message_ts:
        log.warning(
            "delete_neo_post: missing channel=%r or ts=%r — drop",
            channel_id, message_ts,
        )
        return False
    bot_uid = _neo_user_id()
    # If the caller already pulled bot_id/user from the message, trust
    # it. Otherwise we'd need a conversations.history lookup — skip for
    # the common path (Slack's reaction payload + shortcut payload both
    # include the message's bot_id and user).
    looks_like_bot = False
    if message_bot_id:  # presence of bot_id strongly implies app post
        looks_like_bot = True
    if message_user_id and bot_uid and message_user_id == bot_uid:
        looks_like_bot = True
    if not looks_like_bot:
        log.warning(
            "delete_neo_post: target %s/%s not Neo-authored "
            "(bot_id=%r user=%r bot_uid=%r) — refusing",
            channel_id, message_ts, message_bot_id, message_user_id, bot_uid,
        )
        return False
    try:
        client.chat_delete(channel=channel_id, ts=message_ts)
        log.info(
            "delete_neo_post: deleted %s/%s on behalf of %s",
            channel_id, message_ts, user_id,
        )
        return True
    except Exception as e:
        log.warning(
            "delete_neo_post: chat.delete failed for %s/%s: %s",
            channel_id, message_ts, e,
        )
        return False


def _primary_user_id() -> str:
    """the super admin's Slack user id. Mirrors share_handler._primary_user_id so the
    two stay in lockstep without a cross-import."""
    from neo.domain import org_people
    return org_people.slack_primary_user_id()


def _neo_dm_channel() -> str:
    """The DM channel id where Neo reads + writes the super admin's tasks.
    Defaults match share_handler / triage."""
    from neo.domain import org_people
    return org_people.slack_primary_dm()


def is_allowed_user(user_id: str) -> bool:
    """ACL: only the super admin may trigger Neo shortcuts.

    The shortcut menu shows up for every user in the workspace; Slack
    has no per-user hide knob, so this is the only thing preventing a
    coworker from yanking the super admin's thread into Neo's pipeline.
    """
    if not user_id:
        return False
    return user_id == _primary_user_id()


def _neo_user_id() -> str:
    """Bot's own Slack user_id. Used to filter the bot out of DM-member
    lookups AND to confirm that a message being deleted via the
    wastebasket-reaction handler was authored by Neo itself.

    This function had been reading SLACK_BOT_USER_ID
    while the rest of the codebase + .env define the var as
    NEO_SLACK_BOT_USER_ID. The mismatch caused the looks_like_bot guard in
    handle_delete_neo_post to always reject (bot_uid=''),
    so every trash-reaction delete request was refused. We now read
    NEO_SLACK_BOT_USER_ID (the canonical name) with SLACK_BOT_USER_ID as a
    defensive fallback, mirroring share_handler.py's resolution order.

    Falls back to "" — but in practice the env var IS set in
    the instance env file (the Slack channel unit's EnvironmentFile=) so
    this never returns empty in production.
    """
    return (
        os.environ.get("NEO_SLACK_BOT_USER_ID")
        or os.environ.get("SLACK_BOT_USER_ID", "")
    )


def _user_display_name(user_info: dict[str, Any] | None) -> str:
    """Pull the best human-readable name from a ``users.info`` response.

    Prefers ``profile.display_name`` (the user's chosen handle) over
    ``profile.real_name`` over ``name``. Returns "" if nothing usable.
    ``user_info`` is the inner ``user`` dict from ``users.info``.
    """
    if not user_info:
        return ""
    profile = user_info.get("profile") or {}
    for key in ("display_name", "real_name"):
        val = (profile.get(key) or "").strip()
        if val:
            return val
    return (user_info.get("name") or "").strip()


def _resolve_channel_context(
    channel: dict[str, Any] | None,
    client: Any,
    *,
    name_cache: dict[str, str] | None = None,
) -> tuple[str, str | None]:
    """Resolve a channel/DM reference into (display_text, sender_name).

    Returns:
      display_text: the human-readable channel reference used in the
        DM prefix (``#general``, ``DM with Harper``,
        ``group DM with a member, a member``, etc).
      sender_name: the resolved other-party display name for 1:1 DMs.
        Used as the structured ``forwarded_from`` hint passed to the
        Claude run. ``None`` for public channels and group DMs (no
        single sender to attribute).

    Strategy:
      * Public channels (id starts with ``C``): keep the existing
        ``#<name>`` behavior. No API calls.
      * 1:1 DMs (id starts with ``D``): call ``conversations.members``,
        filter out the super admin + the bot, resolve the remaining id via
        ``users.info``, format as ``DM with <Display Name>``.
      * Multi-person DMs (id starts with ``G``, aka mpim): same member
        lookup, but join all non-the super admin, non-bot names with ``, ``,
        formatted as ``group DM with <Name 1>, <Name 2>``.
      * Anything else: fall back to ``#<name>`` if present, else
        ``channel-<id>`` so the prefix is always non-empty.

    ``name_cache`` is an optional dict for caching user_id -> display
    name lookups across this resolution. Callers may pass a fresh dict
    per shortcut invocation so we don't double-hit Slack inside one
    handler call.
    """
    if name_cache is None:
        name_cache = {}
    if not channel:
        return "(unknown channel)", None

    cid = (channel.get("id") or "").strip()
    cname = (channel.get("name") or "").strip()

    # Public / private named channel — keep the legacy prefix.
    if cid.startswith("C"):
        if cname:
            return f"#{cname}", None
        return f"channel-{cid}" if cid else "(unknown channel)", None

    # DM or mpim — resolve members.
    if cid.startswith("D") or cid.startswith("G"):
        try:
            members_resp = client.conversations_members(channel=cid)
        except Exception as e:
            log.info(
                "shortcut: conversations.members failed for %s (%s) — "
                "falling back to generic prefix",
                cid, e,
            )
            members_resp = None

        members = list((members_resp or {}).get("members") or [])
        primary_uid = _primary_user_id()
        bot_id = _neo_user_id()
        others = [m for m in members if m and m != primary_uid and m != bot_id]

        names: list[str] = []
        for uid in others:
            if uid in name_cache:
                resolved = name_cache[uid]
            else:
                try:
                    ui_resp = client.users_info(user=uid)
                except Exception as e:
                    log.info(
                        "shortcut: users.info failed for %s (%s)", uid, e,
                    )
                    ui_resp = None
                ui = (ui_resp or {}).get("user") or {}
                resolved = _user_display_name(ui) or uid
                name_cache[uid] = resolved
            if resolved:
                names.append(resolved)

        if cid.startswith("D"):
            # 1:1 DM. Exactly one "other" expected.
            if names:
                display = f"DM with {names[0]}"
                return display, names[0]
            # Couldn't resolve — degrade gracefully but DON'T leak the
            # raw "directmessage" placeholder Slack sometimes returns.
            return "DM", None

        # mpim group DM.
        if names:
            joined = ", ".join(names)
            return f"group DM with {joined}", None
        return "group DM", None

    # Unknown channel type — last-resort fallback.
    if cname:
        return f"#{cname}", None
    return (f"channel-{cid}" if cid else "(unknown channel)"), None


def _channel_display(
    channel: dict[str, Any] | None, client: Any = None,
) -> str:
    """Back-compat wrapper. Returns just the display portion of
    :func:`_resolve_channel_context`. Kept so any in-tree callers (and
    older tests) don't break, but new code should use
    :func:`_resolve_channel_context` to also pick up the resolved
    sender name for the ``forwarded_from`` hint.
    """
    display, _ = _resolve_channel_context(channel, client)
    return display


def _format_thread_message(msg: dict[str, Any]) -> str:
    """Render one thread message as ``<author>: <text>`` for the DM
    body. ``msg`` is a single entry returned by
    ``conversations.replies``.
    """
    text = (msg.get("text") or "").strip()
    user = msg.get("user") or msg.get("username") or ""
    if msg.get("bot_id") or msg.get("subtype") == "bot_message":
        author = msg.get("username") or "bot"
    elif user:
        author = f"<@{user}>"
    else:
        author = "unknown"
    if not text:
        return f"{author}: (no text)"
    return f"{author}: {text}"


# ---------------------------------------------------------------------------
# Enrichment blocks (ticket: shortcut-forward-richer-context).
#
# The original Send-to-Neo shortcut forwarded only the clicked
# message's text. When a member forwarded a quote whose text was
# third-person ("their review cycle"), Claude couldn't infer the right
# action because it had no surrounding ±24h context, no resolved sender
# identity, and no channel context. The three blocks below ride along
# with every dispatched shortcut so Claude can default to action-mode.
# ---------------------------------------------------------------------------

# Limits chosen per ticket spec. SURROUNDING_CAP keeps the prompt small;
# HISTORY_PAGE_LIMIT matches Slack's recommended page size; the window
# is symmetric so an actively-replied thread captures upcoming responses
# too.
SURROUNDING_CAP = 200
HISTORY_PAGE_LIMIT = 50
WINDOW_SECONDS = 86400
MESSAGE_TRUNCATE_CHARS = 200
MEMBER_LIST_CAP = 10


def _as_response_dict(resp: Any) -> dict[str, Any]:
    """Return ``resp`` as a dict if it looks like a Slack API response,
    else ``{}``. Tolerates the MagicMock-from-test case where calling
    a wrapped method returns a MagicMock instead of a dict — without
    this guard the .get chain silently returns more MagicMocks and the
    block-formatting code emits ``"<MagicMock id=...>"`` into the prompt.
    """
    if isinstance(resp, dict):
        return resp
    return {}


def _resolve_user_info(
    client: Any, user_id: str, cache: dict[str, dict | None],
) -> dict | None:
    """Cache-aware ``users.info`` resolver. Returns the inner ``user``
    dict or ``None`` if Slack didn't return one. Cache is per-shortcut
    so we don't double-hit Slack for the same id across sender,
    channel-members, and history-author resolution paths.
    """
    if not user_id:
        return None
    if user_id in cache:
        return cache[user_id]
    try:
        resp = client.users_info(user=user_id)
    except Exception as e:
        log.info("shortcut: users.info failed for %s (%s)", user_id, e)
        cache[user_id] = None
        return None
    user = _as_response_dict(resp).get("user")
    if not isinstance(user, dict):
        cache[user_id] = None
        return None
    cache[user_id] = user
    return user


def _build_sender_block(
    message: dict[str, Any],
    client: Any,
    user_info_cache: dict[str, dict | None],
) -> str | None:
    """Build the ``## Sender`` block from the clicked message's author.

    Omits the ``- Email:`` line entirely when Slack didn't return one
    (per spec — no "Email: None" placeholder). Returns ``None`` when
    we can't resolve a sender at all (e.g. the shortcut payload has no
    ``user`` field on the message).
    """
    user_id = (message.get("user") or "").strip()
    if not user_id:
        return None
    info = _resolve_user_info(client, user_id, user_info_cache) or {}
    profile = info.get("profile") if isinstance(info.get("profile"), dict) else {}
    profile = profile or {}

    display = (profile.get("display_name") or "").strip() or (info.get("name") or "").strip()
    real_name = (profile.get("real_name") or "").strip()
    email = (profile.get("email") or "").strip()
    is_bot = bool(info.get("is_bot"))

    lines = ["## Sender"]
    if display:
        lines.append(f"- Display name: {display}")
    if real_name:
        lines.append(f"- Real name: {real_name}")
    if email:
        lines.append(f"- Email: {email}")
    lines.append(f"- User ID: {user_id}")
    lines.append(f"- Bot/human: {'bot' if is_bot else 'human'}")
    return "\n".join(lines)


def _channel_type_from_info(
    info: dict[str, Any], cid: str,
) -> str:
    """Map ``conversations.info`` flags (or id prefix fallback) onto the
    canonical type strings used in the prompt block."""
    if info.get("is_im"):
        return "im"
    if info.get("is_mpim"):
        return "mpim"
    if info.get("is_private") and info.get("is_channel"):
        return "private_channel"
    if info.get("is_group") and not info.get("is_mpim"):
        # Legacy private groups (pre-Slack-unified-channels) without the
        # is_channel flag — surface them as private_channel for prompt
        # purposes.
        return "private_channel"
    if info.get("is_channel"):
        return "public_channel"
    if cid.startswith("D"):
        return "im"
    if cid.startswith("G"):
        return "mpim"
    if cid.startswith("C"):
        return "public_channel"
    return "unknown"


def _build_channel_block(
    channel: dict[str, Any],
    *,
    client: Any,
    channel_display: str,
    name_cache: dict[str, str],
    user_info_cache: dict[str, dict | None],
    members_cache: dict[str, list[str]],
) -> str | None:
    """Build the ``## Channel`` block via ``conversations.info``.

    For mpim / private_channel types, also enumerate other-member
    display names (capped at MEMBER_LIST_CAP with "+N more" overflow).
    Public-channel paths intentionally skip the member-list expansion
    to avoid leaking large channel rosters into the prompt.
    """
    cid = (channel.get("id") or "").strip()
    if not cid:
        return None

    try:
        info_resp = client.conversations_info(channel=cid)
    except Exception as e:
        log.info("shortcut: conversations.info failed for %s (%s)", cid, e)
        info_resp = None
    info = _as_response_dict(info_resp).get("channel") or {}
    if not isinstance(info, dict):
        info = {}

    ch_type = _channel_type_from_info(info, cid)
    purpose_raw = info.get("purpose") if isinstance(info.get("purpose"), dict) else {}
    topic_raw = info.get("topic") if isinstance(info.get("topic"), dict) else {}
    purpose = (purpose_raw or {}).get("value") or ""
    topic = (topic_raw or {}).get("value") or ""
    num_members = info.get("num_members")

    # Channel name: prefer conversations.info ``name`` for channels, the
    # already-resolved friendly display for DM / mpim.
    if ch_type in ("im", "mpim"):
        name = channel_display
    else:
        raw_name = (info.get("name") or channel.get("name") or "").strip()
        name = f"#{raw_name}" if raw_name and not raw_name.startswith("#") else (raw_name or "")

    lines = ["## Channel", f"- Type: {ch_type}"]
    if name:
        lines.append(f"- Name: {name}")
    # Purpose/topic only make sense for named channels — DM/mpim have
    # neither field on conversations.info.
    if ch_type in ("public_channel", "private_channel"):
        if purpose:
            lines.append(f"- Purpose: {purpose}")
        if topic:
            lines.append(f"- Topic: {topic}")
    if isinstance(num_members, int) and num_members > 0:
        lines.append(f"- Member count: {num_members}")

    if ch_type in ("mpim", "private_channel"):
        members = _get_channel_members(client, cid, members_cache)
        primary_uid = _primary_user_id()
        bot_id = _neo_user_id()
        others = [m for m in members if m and m != primary_uid and m != bot_id]
        names: list[str] = []
        for uid in others:
            if uid in name_cache:
                names.append(name_cache[uid])
                continue
            ui = _resolve_user_info(client, uid, user_info_cache)
            resolved = _user_display_name(ui) or uid
            name_cache[uid] = resolved
            names.append(resolved)
        if names:
            lines.append("- Other members:")
            for n in names[:MEMBER_LIST_CAP]:
                lines.append(f"  - {n}")
            overflow = len(names) - MEMBER_LIST_CAP
            if overflow > 0:
                lines.append(f"  - +{overflow} more")

    return "\n".join(lines)


def _get_channel_members(
    client: Any, channel_id: str, cache: dict[str, list[str]],
) -> list[str]:
    """Cached ``conversations.members`` fetch. Returns [] on any
    failure so callers can fall through gracefully."""
    if channel_id in cache:
        return cache[channel_id]
    try:
        resp = client.conversations_members(channel=channel_id)
    except Exception as e:
        log.info(
            "shortcut: conversations.members failed for %s (%s)",
            channel_id, e,
        )
        cache[channel_id] = []
        return []
    members = _as_response_dict(resp).get("members") or []
    if not isinstance(members, list):
        members = []
    cache[channel_id] = members
    return members


def _is_bot_only_dm(
    channel: dict[str, Any], client: Any, members_cache: dict[str, list[str]],
) -> bool:
    """Return True if the channel is a 1:1 DM whose only members are
    The super admin + the Neo user. Surrounding-context fetch is skipped in
    that case because the only "surrounding chatter" would be other
    Neo threads — useless and noisy.
    """
    cid = (channel or {}).get("id", "")
    if not cid.startswith("D"):
        return False
    members = _get_channel_members(client, cid, members_cache)
    if not members:
        return False
    primary_uid = _primary_user_id()
    bot_id = _neo_user_id()
    if not bot_id:
        # Without a known bot id we can't confidently classify a DM as
        # "bot-only" — err on the side of fetching context.
        return False
    member_set = {m for m in members if m}
    return member_set <= {primary_uid, bot_id} and bot_id in member_set


def _fetch_surrounding_history(
    client: Any, channel_id: str, anchor_ts: str,
) -> list[dict[str, Any]]:
    """Pull ±24h of channel messages around ``anchor_ts``. Pages until
    has_more=False, the cursor runs out, or SURROUNDING_CAP is reached.

    Returns chronologically-ordered messages (oldest first). Returns
    [] on any failure — callers omit the surrounding-context block
    rather than emitting an empty header.
    """
    if not channel_id or not anchor_ts:
        return []
    try:
        anchor_f = float(anchor_ts)
    except (TypeError, ValueError):
        return []
    oldest = anchor_f - WINDOW_SECONDS
    latest = anchor_f + WINDOW_SECONDS

    collected: list[dict[str, Any]] = []
    cursor: str | None = None
    pages = 0
    # Hard page ceiling to defend against runaway cursor loops if Slack
    # ever returns has_more=True without advancing the cursor.
    while len(collected) < SURROUNDING_CAP and pages < 20:
        kwargs: dict[str, Any] = dict(
            channel=channel_id,
            oldest=str(oldest),
            latest=str(latest),
            inclusive=True,
            limit=HISTORY_PAGE_LIMIT,
        )
        if cursor:
            kwargs["cursor"] = cursor
        try:
            resp = client.conversations_history(**kwargs)
        except Exception as e:
            log.info(
                "shortcut: conversations.history failed for %s (%s)",
                channel_id, e,
            )
            break
        pages += 1
        resp_d = _as_response_dict(resp)
        if not resp_d:
            break
        msgs = resp_d.get("messages") or []
        if not isinstance(msgs, list):
            break
        collected.extend(m for m in msgs if isinstance(m, dict))
        has_more = bool(resp_d.get("has_more"))
        metadata = resp_d.get("response_metadata") or {}
        next_cursor = ""
        if isinstance(metadata, dict):
            next_cursor = (metadata.get("next_cursor") or "").strip()
        if not has_more or not next_cursor:
            break
        cursor = next_cursor

    collected = collected[:SURROUNDING_CAP]

    def _ts(m: dict[str, Any]) -> float:
        try:
            return float(m.get("ts") or 0.0)
        except (TypeError, ValueError):
            return 0.0

    collected.sort(key=_ts)
    return collected


def _format_history_line(
    msg: dict[str, Any],
    anchor_ts: str,
    client: Any,
    name_cache: dict[str, str],
    user_info_cache: dict[str, dict | None],
) -> str:
    """Render one ``conversations.history`` message as a single transcript
    line. The clicked anchor gets the >>> THIS IS THE FORWARDED
    MESSAGE <<< marker so Claude knows which line to anchor reasoning to.
    """
    text = (msg.get("text") or "").strip()
    if len(text) > MESSAGE_TRUNCATE_CHARS:
        text = text[:MESSAGE_TRUNCATE_CHARS] + "…"
    user_id = (msg.get("user") or "").strip()
    is_bot_msg = bool(msg.get("bot_id") or msg.get("subtype") == "bot_message")
    if is_bot_msg:
        author = (msg.get("username") or "bot")
    elif user_id:
        if user_id in name_cache:
            author = name_cache[user_id]
        else:
            ui = _resolve_user_info(client, user_id, user_info_cache)
            author = _user_display_name(ui) or f"<@{user_id}>"
            name_cache[user_id] = author
    else:
        author = "unknown"
    body = f"{author}: {text or '(no text)'}"
    if (msg.get("ts") or "") == anchor_ts:
        return f">>> THIS IS THE FORWARDED MESSAGE <<< {body}"
    return body


def _build_surrounding_context_block(
    channel: dict[str, Any],
    anchor_ts: str,
    *,
    client: Any,
    name_cache: dict[str, str],
    user_info_cache: dict[str, dict | None],
    members_cache: dict[str, list[str]],
) -> str | None:
    """Build the ``## Surrounding context (±24h)`` block, or return
    None when the fetch should be skipped (bot-only DM) or yielded no
    messages.
    """
    cid = (channel or {}).get("id", "")
    if not cid or not anchor_ts:
        return None
    if _is_bot_only_dm(channel, client, members_cache):
        return None
    msgs = _fetch_surrounding_history(client, cid, anchor_ts)
    if not msgs:
        return None
    lines = ["## Surrounding context (±24h)"]
    for m in msgs:
        lines.append(
            _format_history_line(m, anchor_ts, client, name_cache, user_info_cache),
        )
    return "\n".join(lines)


def _fetch_thread_text(
    client: Any,
    *,
    channel: str,
    thread_ts: str,
    fallback_text: str,
) -> str:
    """Return the thread's full transcript as plain text, or
    ``fallback_text`` if Slack refuses (private channel the bot isn't
    in, etc).

    The 403 fallback is the spec'd recovery path — private channels
    where Neo isn't a member yield ``not_in_channel`` /
    ``channel_not_found``, but the clicked message's text is always
    available in the shortcut payload itself.
    """
    if not thread_ts:
        return fallback_text or ""
    try:
        resp = client.conversations_replies(
            channel=channel, ts=thread_ts, limit=200,
        )
    except Exception as e:
        log.info(
            "shortcut: conversations.replies failed for %s/%s (%s) — "
            "falling back to single-message text",
            channel, thread_ts, e,
        )
        return fallback_text or ""
    msgs = (resp or {}).get("messages") or []
    if not msgs:
        return fallback_text or ""
    return "\n".join(_format_thread_message(m) for m in msgs)


def build_send_to_neo_dm_text(
    *,
    channel: dict[str, Any] | None,
    body: str,
    client: Any = None,
) -> tuple[str, str | None]:
    """Compose the DM body that gets posted into the super admin's Neo DM,
    and return the resolved forwarded-sender name alongside it.

    Format: ``From <ref>:\\n<body>``, where ``<ref>`` is one of:
      * ``#<channel-name>`` for public channels (unchanged legacy form).
      * ``DM with <Display Name>`` for 1:1 DMs.
      * ``group DM with <Name 1>, <Name 2>`` for mpim group DMs.

    Returns a ``(dm_text, forwarded_from)`` tuple. ``forwarded_from`` is
    the resolved other-party display name for 1:1 DMs, ``None`` for
    channels and group DMs (no single sender to attribute). The handler
    passes this through to the Claude run as a structured hint.
    """
    display, forwarded_from = _resolve_channel_context(channel, client)
    prefix = f"From {display}:"
    body = (body or "").strip()
    if not body:
        return prefix, forwarded_from
    return f"{prefix}\n{body}", forwarded_from


def handle_send_to_neo_shortcut(
    payload: dict[str, Any],
    client: Any,
    *,
    dispatch: Callable[[dict[str, Any], Any], None],
    dm_channel: Optional[str] = None,
) -> bool:
    """Execute the ``send_to_neo`` message shortcut.

    Args:
      payload: the shortcut payload (Slack delivers it as ``shortcut``
        in Bolt's listener args, or as ``body`` — both shapes work
        here; we pull ``user``, ``message``, ``channel`` directly).
      client: a slack_sdk-style WebClient (for the thread fetch + DM
        post).
      dispatch: function ``(event, client)`` that runs the normal
        DM pipeline. Production wires this to ``bot._process``; tests
        inject a recording stub.
      dm_channel: override for the destination DM channel. Defaults to
        the NEO_DM_CHANNEL env var.

    Returns ``True`` if the shortcut was processed end-to-end,
    ``False`` if it was silently dropped (ACL fail, missing payload,
    etc.). Boolean return is for tests + logging — Slack itself doesn't
    care because ``ack()`` is already done by the time this fires.
    """
    user = (payload.get("user") or {}).get("id", "")
    if not is_allowed_user(user):
        # Silent drop. Matches on_message's contract: no reply, no
        # log surfaceable via Slack metadata. We log locally for the
        # operator but never call back to Slack.
        log.warning(
            "send_to_neo: silently denied user=%s (not the owner)", user,
        )
        return False

    target_dm = dm_channel or _neo_dm_channel()
    if not target_dm:
        log.warning(
            "send_to_neo: NEO_DM_CHANNEL not configured; dropping",
        )
        return False

    message = payload.get("message") or {}
    channel = payload.get("channel") or {}
    source_channel_id = channel.get("id") or ""
    msg_text = (message.get("text") or "").strip()
    thread_ts = message.get("thread_ts") or message.get("ts") or ""
    anchor_ts = (message.get("ts") or "").strip()

    # Pull the full thread if possible; fall back to the clicked
    # message's text on any error (private channel 403, etc).
    body = _fetch_thread_text(
        client,
        channel=source_channel_id,
        thread_ts=thread_ts,
        fallback_text=msg_text,
    )

    # Shared per-shortcut caches so the prefix-resolver, sender block,
    # channel block, and history-author lookups don't double-hit Slack
    # for the same user / channel ids.
    name_cache: dict[str, str] = {}
    user_info_cache: dict[str, dict | None] = {}
    members_cache: dict[str, list[str]] = {}

    display, forwarded_from = _resolve_channel_context(
        channel, client, name_cache=name_cache,
    )
    prefix = f"From {display}:"
    base_body = body.strip() if isinstance(body, str) else ""
    head = f"{prefix}\n{base_body}" if base_body else prefix

    sender_block = _build_sender_block(message, client, user_info_cache)
    channel_block = _build_channel_block(
        channel,
        client=client,
        channel_display=display,
        name_cache=name_cache,
        user_info_cache=user_info_cache,
        members_cache=members_cache,
    )
    surrounding_block = _build_surrounding_context_block(
        channel,
        anchor_ts,
        client=client,
        name_cache=name_cache,
        user_info_cache=user_info_cache,
        members_cache=members_cache,
    )

    parts = [head]
    for block in (sender_block, channel_block, surrounding_block):
        if block:
            parts.append(block)
    dm_text = "\n\n".join(parts)
    log.info(
        "send_to_neo: blocks sender=%s channel=%s surrounding=%s "
        "msg.user=%r channel.id=%r anchor_ts=%r dm_text_len=%d",
        "yes" if sender_block else "NO",
        "yes" if channel_block else "NO",
        "yes" if surrounding_block else "NO",
        (message.get("user") or "")[:24],
        (channel.get("id") or "")[:24],
        anchor_ts[:24],
        len(dm_text),
    )

    # Post the framing message into the Neo DM so the super admin has a
    # visible anchor and the resulting Claude reply has a fresh thread
    # to live under. The posted ts becomes the new thread_ts.
    try:
        resp = client.chat_postMessage(channel=target_dm, text=dm_text)
    except Exception:
        log.exception(
            "send_to_neo: failed to post DM framing message to %s",
            target_dm,
        )
        return False

    new_ts = (resp or {}).get("ts") if isinstance(resp, dict) else None
    if not new_ts:
        getter = getattr(resp, "get", None)
        if callable(getter):
            new_ts = getter("ts")
    if not new_ts:
        log.warning(
            "send_to_neo: chat_postMessage returned no ts; aborting "
            "dispatch (the owner will see the framing post but no Claude reply)",
        )
        return False

    fake_event = {
        "type": "message",
        "channel": target_dm,
        "channel_type": "im",
        "user": user,
        "text": dm_text,
        "ts": new_ts,
        # Structured hint consumed by bot._process: when set, the
        # composed Slack system prompt pins this name as the resolved
        # sender so Claude doesn't have to re-derive it from the
        # "From DM with ..." prefix. None for channels and mpims.
        "forwarded_from": forwarded_from,
    }

    try:
        dispatch(fake_event, client)
    except Exception:
        log.exception("send_to_neo: dispatch raised; shortcut aborted")
        return False
    return True


def build_ask_neo_modal_view() -> dict[str, Any]:
    """Return the modal payload for the ``ask_neo`` global
    shortcut. Single multi-line text input — the entered text is
    treated as a fresh DM.
    """
    return {
        "type": "modal",
        "callback_id": ASK_MODAL_CALLBACK_ID,
        "title": {"type": "plain_text", "text": f"Ask {_brand()}"},
        "submit": {"type": "plain_text", "text": "Send"},
        "close": {"type": "plain_text", "text": "Cancel"},
        "blocks": [
            {
                "type": "input",
                "block_id": ASK_MODAL_BLOCK_ID,
                "label": {
                    "type": "plain_text",
                    "text": f"What do you want {_brand()} to do?",
                },
                "element": {
                    "type": "plain_text_input",
                    "action_id": ASK_MODAL_ACTION_ID,
                    "multiline": True,
                },
            },
        ],
    }


def handle_ask_neo_shortcut(
    payload: dict[str, Any],
    client: Any,
) -> bool:
    """Open the ``ask_neo`` modal via ``views.open``.

    ACL: silent drop for non-the super admin. ``trigger_id`` must come from the
    shortcut payload — Slack rejects ``views.open`` with stale or
    missing trigger ids (5s validity window from invocation).
    """
    user = (payload.get("user") or {}).get("id", "")
    if not is_allowed_user(user):
        log.warning(
            "ask_neo: silently denied user=%s (not the owner)", user,
        )
        return False
    trigger_id = payload.get("trigger_id")
    if not trigger_id:
        log.warning("ask_neo: no trigger_id on payload; cannot open modal")
        return False
    try:
        client.views_open(
            trigger_id=trigger_id,
            view=build_ask_neo_modal_view(),
        )
    except Exception:
        log.exception("ask_neo: views.open failed")
        return False
    return True


def extract_modal_input(view: dict[str, Any]) -> str:
    """Pull the user's typed text out of a view_submission payload."""
    state = (view or {}).get("state", {}) or {}
    values = state.get("values", {}) or {}
    block = values.get(ASK_MODAL_BLOCK_ID, {}) or {}
    elem = block.get(ASK_MODAL_ACTION_ID, {}) or {}
    return (elem.get("value") or "").strip()


def handle_ask_neo_submission(
    payload: dict[str, Any],
    client: Any,
    *,
    dispatch: Callable[[dict[str, Any], Any], None],
    dm_channel: Optional[str] = None,
) -> bool:
    """Handle the ``view_submission`` for the ask_neo modal.

    Posts the typed text into the super admin's Neo DM channel and feeds the
    resulting message into ``dispatch`` (production: ``bot._process``)
    so the Claude pipeline answers in the new DM thread.
    """
    user = (payload.get("user") or {}).get("id", "")
    if not is_allowed_user(user):
        log.warning(
            "ask_neo submit: silently denied user=%s (not the owner)", user,
        )
        return False
    text = extract_modal_input(payload.get("view") or {})
    if not text:
        log.info("ask_neo submit: empty text; dropping")
        return False

    target_dm = dm_channel or _neo_dm_channel()
    if not target_dm:
        log.warning(
            "ask_neo submit: NEO_DM_CHANNEL not configured; dropping",
        )
        return False

    try:
        resp = client.chat_postMessage(channel=target_dm, text=text)
    except Exception:
        log.exception(
            "ask_neo submit: failed to post DM to %s", target_dm,
        )
        return False

    new_ts = (resp or {}).get("ts") if isinstance(resp, dict) else None
    if not new_ts:
        getter = getattr(resp, "get", None)
        if callable(getter):
            new_ts = getter("ts")
    if not new_ts:
        log.warning(
            "ask_neo submit: chat_postMessage returned no ts; aborting",
        )
        return False

    fake_event = {
        "type": "message",
        "channel": target_dm,
        "channel_type": "im",
        "user": user,
        "text": text,
        "ts": new_ts,
    }

    try:
        dispatch(fake_event, client)
    except Exception:
        log.exception("ask_neo submit: dispatch raised")
        return False
    return True
