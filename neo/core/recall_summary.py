"""Recall-with-summary: stay in the new thread after a topic_router match.

Today, when topic_router decides a new DM continues an existing thread,
bot.py posts "continuing in <link to old>" and redirects the Claude run
into the old thread. In practice the old threads have 50-200+ messages
and scrolling up to find / respond is friction the super admin hits constantly
(spec).

New default — implemented here — is the inverse:

  * bot replies IN THE NEW THREAD with (a) a link to the old, (b) a
    short Haiku-generated summary of where the old thread left off, and
    (c) an inline affordance telling the super admin they can say "full review" /
    react :mag: to load the full history.
  * the old thread gets a single forward-link "→ continued in <new>".
  * the matched task row's thread_ts is moved to the new thread; the old
    thread_ts is appended to a sidecar history table so the chain
    survives.

Overrides the super admin can use on the *next* message:
  * "respond in old thread" / "go back to that thread" / "answer there"
    → bot routes the run back into the old thread and posts a forward
    notice in the new (mirror of today's default).
  * "full review" (case-insensitive) or :mag: / :mag_right: reaction on
    the summary message → bot re-spawns with the FULL old-thread
    history loaded as context instead of just the summary, and edits
    the summary message to mark "[Full review loaded.]".

The summary helper reuses the same Haiku pattern topic_router does (no
new MCP, no new env vars — ANTHROPIC_API_KEY only). When the key is
missing or Haiku fails, summarize_thread falls back to a deterministic
"last N messages, joined" so the rest of the flow keeps working.
"""
from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Callable, Optional, Protocol

from neo.core.shared_prompts import PRONOUN_RULE

from neo.core import intelligence

from neo.core import thread_context

log = logging.getLogger("recall_summary")


# Default last-N messages of the old thread to consider for the summary.
# Configurable per spec (acceptance criterion #2).
DEFAULT_RECALL_MESSAGES = 30

# Same Haiku model + timeout as topic_router so the two share infra.
SUMMARIZER_TIMEOUT_SEC = float(
    os.environ.get("RECALL_SUMMARIZER_TIMEOUT_SEC", "6.0")
)

# How long a pending recall-summary entry is honored before it's stale
# (so an old summary message can't trigger a misdirected full-review run
# a week later). 6h covers any realistic same-day follow-up.
PENDING_TTL_SECS = int(os.environ.get("RECALL_PENDING_TTL_SECS", "21600"))


_FULL_REVIEW_PATTERNS = (
    r"^\s*full review\s*$",
    r"\bdo (?:a |the )?full review\b",
    r"\bload (?:the )?full (?:thread )?history\b",
    r"\bload (?:the )?(?:full|whole|entire) (?:thread|history|context)\b",
    r"\brun (?:the )?full review\b",
)

_FULL_REVIEW_REGEXES = tuple(
    re.compile(p, re.IGNORECASE) for p in _FULL_REVIEW_PATTERNS
)

# Emoji reactions that count as a full-review trigger. :mag: is the
# canonical one from the spec; :mag_right: is the same magnifying-glass
# shape on a different platform / variation, so both qualify.
FULL_REVIEW_REACTIONS = frozenset({"mag", "mag_right"})


_RESPOND_IN_OLD_PATTERNS = (
    r"\brespond in (?:the )?old thread\b",
    r"\banswer in (?:the )?old thread\b",
    r"\breply in (?:the )?old thread\b",
    r"\bgo back to (?:that|the old) thread\b",
    r"\banswer (?:over )?there\b",
    r"\bcontinue (?:over )?there\b",
    r"\bcontinue in (?:the )?old thread\b",
    r"\buse (?:the )?old thread\b",
)

_RESPOND_IN_OLD_REGEXES = tuple(
    re.compile(p, re.IGNORECASE) for p in _RESPOND_IN_OLD_PATTERNS
)


def is_full_review_trigger(text: str) -> bool:
    """True when the super admin's text asks the bot to load the full old-thread
    history instead of just the summary. Case-insensitive."""
    if not text:
        return False
    low = text.strip()
    return any(rx.search(low) for rx in _FULL_REVIEW_REGEXES)


def is_respond_in_old_thread_override(text: str) -> bool:
    """True when the super admin's text asks the bot to route the answer back into
    the old thread instead of the new one (mirror of today's behavior)."""
    if not text:
        return False
    return any(rx.search(text) for rx in _RESPOND_IN_OLD_REGEXES)


# ---------------------------------------------------------------------------
# Summarization
# ---------------------------------------------------------------------------


SUMMARIZER_SYSTEM = """You write a 2-5 sentence recap of where a Slack thread left off, so the user can pick the conversation back up without scrolling.

Input: chronological messages from one Slack thread (oldest first).

Rules:
- 2-5 sentences total.
- Cover what was being worked on, the most recent decision or open question, and the next step (if any).
- Skip greetings and small talk.
- No bullet points. No markdown headers. Plain prose.
- Don't address the user directly ("you said..."); write it as a recap a stranger could pick up from.
- If the thread has no real content, return a single sentence saying so."""
# No gendered pronoun from a first name (no RULEBOOK here).
SUMMARIZER_SYSTEM += "\n- " + PRONOUN_RULE


def _default_haiku_summarize(prompt: str, *, timeout_sec: float,
                             requester: Optional[str], store=None) -> Optional[str]:
    """Default fast-model call for summarization.

    Returns None on any failure (missing key, SDK import error, network
    blip, etc.) so the caller can fall back to a deterministic summary
    without crashing the whole flow.
    """
    out = intelligence.complete(
        prompt,
        purpose="recall_summary",
        max_tokens=400,
        system=SUMMARIZER_SYSTEM,
        timeout=timeout_sec,
        requester=requester,
        store=store,
    )
    if out is None:
        log.info("recall_summary: no fast-model summary; using fallback")
        return None
    return out.strip() or None


def _render_messages_for_summary(messages: list[dict]) -> str:
    """Render a normalized message list into a summary-ready prompt."""
    lines: list[str] = []
    for m in messages:
        author = thread_context.feed_author(
            m.get("author"), bot=bool(m.get("bot")),
        )
        body = (m.get("text") or "").strip()
        if not body:
            continue
        lines.append(f"{author}: {body[:1200]}")
    return "\n".join(lines)


def _deterministic_fallback_summary(messages: list[dict]) -> str:
    """When Haiku is unavailable, build a tiny readable recap from the
    last few non-empty messages so the new-thread post still says
    *something* useful."""
    tail = [m for m in messages if (m.get("text") or "").strip()][-3:]
    if not tail:
        return "The prior thread has no message body to recap."
    parts: list[str] = []
    for m in tail:
        author = thread_context.feed_author(
            m.get("author"), bot=bool(m.get("bot")),
        )
        body = (m.get("text") or "").strip()
        body = body.replace("\n", " ")
        parts.append(f"{author}: {body[:240]}")
    return "Recent activity in the old thread — " + " | ".join(parts)


def summarize_thread(
    messages: list[dict],
    *,
    summarizer: Optional[Callable[..., Optional[str]]] = None,
    timeout_sec: float = SUMMARIZER_TIMEOUT_SEC,
    requester: Optional[str] = None,
    store=None,
) -> str:
    """Generate a 2-5 sentence recap of the given thread messages.

    Args:
      messages: chronological list of normalized message dicts:
        {"author": str, "text": str, "bot": bool}
      summarizer: injected for tests. Signature
        (prompt: str, *, timeout_sec) -> raw_text | None. Defaults to a
        real Haiku call; None means "use deterministic fallback".
      requester: the person the recap is for (their seat pays first).

    Never raises. On any failure path (no API key, Haiku blip, etc.)
    returns a deterministic short summary built from the last 3
    non-empty messages.
    """
    if not messages:
        return "The prior thread has no messages to recap."
    rendered = _render_messages_for_summary(messages)
    if not rendered.strip():
        return _deterministic_fallback_summary(messages)
    call = summarizer or (
        lambda p, *, timeout_sec=timeout_sec: _default_haiku_summarize(
            p, timeout_sec=timeout_sec, requester=requester, store=store,
        )
    )
    try:
        raw = call(rendered, timeout_sec=timeout_sec)
    except TypeError:
        try:
            raw = call(rendered)  # type: ignore[misc]
        except Exception as e:
            log.warning("recall_summary: summarizer raised: %s", e)
            raw = None
    except Exception as e:
        log.warning("recall_summary: summarizer raised: %s", e)
        raw = None
    if not raw:
        return _deterministic_fallback_summary(messages)
    return raw.strip()


# ---------------------------------------------------------------------------
# Post-build / Slack glue
# ---------------------------------------------------------------------------


SUMMARY_TEMPLATE = (
    "*Looks like you're continuing the prior task* — last activity in "
    "{old_link} covered:\n\n"
    "{summary}\n\n"
    "_Want me to do a full review of the old thread instead? "
    "Reply `full review` (or react :mag:) and I'll load every message "
    "before answering._"
)

OLD_FORWARD_LINK_TEMPLATE = "→ continued in {new_link}"
NEW_FORWARD_LINK_TEMPLATE = "→ continuing in {old_link}"


def render_summary_block(old_link: str, summary: str) -> str:
    """Render the new-thread summary message.

    Kept pure so the test suite can pin the exact format (the integration
    scenario in the ticket asserts the "Looks like you're continuing"
    opener and the "full review" affordance)."""
    safe_summary = (summary or "").strip() or "(no recent activity)"
    safe_link = old_link or "the prior thread"
    if old_link:
        safe_link = f"<{old_link}|the prior thread>"
    return SUMMARY_TEMPLATE.format(old_link=safe_link, summary=safe_summary)


class _PostClient(Protocol):
    def chat_postMessage(self, **kwargs) -> dict: ...
    def chat_getPermalink(self, *, channel: str,
                          message_ts: str) -> dict: ...
    def conversations_replies(self, *, channel: str, ts: str,
                              limit: int = ...) -> dict: ...
    def chat_update(self, **kwargs) -> dict: ...


def _safe_permalink(client, channel: str, ts: str) -> Optional[str]:
    """Best-effort permalink fetch. Returns None on any failure so the
    caller can skip embedding a dead-text "thread <ts>" string into the
    summary (same lesson as router-no-cross-channel-redirect-in-shared)."""
    try:
        resp = client.chat_getPermalink(channel=channel, message_ts=ts)
    except Exception as e:
        log.warning(
            "recall_summary: chat.getPermalink failed for %s/%s: %s",
            channel, ts, e,
        )
        return None
    if not resp or not resp.get("ok", True):
        return None
    link = resp.get("permalink")
    return link or None


def _message_author(
    client, message: dict, is_bot: bool,
    author_namer: Optional[Callable[..., str]] = None,
) -> str:
    """Author label for one raw Slack message in a recall feed.

    Fallback order is the one ``bot._slack_author_name`` ships (and that
    ``slack_api.resolve_display_author`` already used): no uid at all ->
    "the super admin", the single-user behaviour this replaced; owner uid -> "the super admin";
    resolved -> their display name; a uid we hold but cannot resolve -> the
    uid, because a non-owner uid is KNOWN not to be the super admin. Never raises — a
    name is not worth losing a recap over.
    """
    if is_bot:
        return "Echo"
    uid = str(message.get("user") or "").strip()
    if not uid:
        return __import__("neo.core.branding", fromlist=["owner_label"]).owner_label()
    name = ""
    if author_namer is not None:
        try:
            name = (author_namer(client, uid) or "").strip()
        except Exception as e:  # noqa: BLE001
            log.warning("recall_summary: author lookup failed for %s: %s", uid, e)
    return thread_context.feed_author(name or uid)


def fetch_old_thread_messages(
    client,
    channel: str,
    thread_ts: str,
    *,
    limit: int = DEFAULT_RECALL_MESSAGES,
    author_namer: Optional[Callable[..., str]] = None,
) -> list[dict]:
    """Pull the last N messages of an old thread for summarization.

    Returns a chronological list of {"author", "text", "bot"} dicts.
    Empty list on failure so the caller falls through to a no-op
    summary rather than crashing.

    ``author_namer`` resolves a Slack uid to a display name — bot.py passes
    its own ``_slack_author_name`` (one users_info per uid per process, owner
    ids -> "the super admin"), which is where the owner id set and the cache live. This
    feed used to label EVERY human "the super admin", and the recap it produces is
    injected into the next turn's prompt, so a group thread's recall read as
    if the owner had said everything. With no resolver a uid we hold renders
    as itself: unlovely, but never a claim about the wrong person.
    """
    try:
        resp = client.conversations_replies(
            channel=channel, ts=thread_ts, limit=limit,
        )
        msgs = (resp or {}).get("messages") or []
    except Exception as e:
        log.warning(
            "recall_summary: conversations.replies failed for %s/%s: %s",
            channel, thread_ts, e,
        )
        return []
    out: list[dict] = []
    for m in msgs[-limit:]:
        is_bot = bool(
            m.get("bot_id") or m.get("subtype") == "bot_message"
        )
        body = (m.get("text") or "").strip()
        if not body:
            continue
        out.append({
            "author": _message_author(client, m, is_bot, author_namer),
            "text": body,
            "bot": is_bot,
        })
    return out


def format_full_thread_history(messages: list[dict]) -> str:
    """Render the entire old thread as plain-text context for a
    full-review re-spawn. The leading header makes it obvious to Claude
    that this is loaded context, not a brand-new conversation."""
    if not messages:
        return ""
    lines = ["Full prior thread history (oldest first):"]
    for m in messages:
        author = thread_context.feed_author(
            m.get("author"), bot=bool(m.get("bot")),
        )
        body = (m.get("text") or "").strip()
        if not body:
            continue
        lines.append(f"{author}: {body[:2000]}")
    return "\n".join(lines)


@dataclass
class RecallSummaryResult:
    """What recall_summary_post produced.

    Fields the caller uses:
      summary:                the Haiku-or-fallback recap text. Caller
                              prepends this to the Claude prompt as
                              context.
      summary_message_ts:     ts of the summary post in the NEW thread,
                              so a later :mag: reaction or "full review"
                              reply can be tied back here.
      new_permalink:          permalink to the new thread (for the
                              backlink in the old thread).
      old_permalink:          permalink to the old thread.
      backlink_message_ts:    ts of the "→ continued in <new>" message
                              posted in the old thread.
    """

    summary: str
    summary_message_ts: Optional[str]
    new_permalink: Optional[str]
    old_permalink: Optional[str]
    backlink_message_ts: Optional[str]


def recall_summary_post(
    client: _PostClient,
    store,
    *,
    source_channel: str,
    new_thread_ts: str,
    old_thread_ts: str,
    old_channel_id: str,
    now: int,
    summarizer: Optional[Callable[..., Optional[str]]] = None,
    max_messages: int = DEFAULT_RECALL_MESSAGES,
    author_namer: Optional[Callable[..., str]] = None,
    requester: Optional[str] = None,
) -> RecallSummaryResult:
    """Post the recall-summary block in the NEW thread + the back-link
    in the OLD thread, persist the pending-summary row + history-chain
    row, and return the data the caller needs to (a) load the summary
    into the Claude prompt and (b) wire up the override paths.

    Spec contract (bugs/task-recall-summary-in-new-thread.md):
      1. Old-thread last N (default 30) messages → summary via Haiku
         (or deterministic fallback when Haiku unavailable).
      2. Post summary block + forward link IN the NEW thread.
      3. Post the one-line back-link IN the OLD thread.
      4. Persist pending_recall_summaries row so a later "full review"
         reply / :mag: reaction can find old_thread_ts.
      5. Persist thread_recall_history row so the task->thread chain is
         never lost (acceptance criterion #3).
    """
    msgs = fetch_old_thread_messages(
        client, old_channel_id, old_thread_ts, limit=max_messages,
        author_namer=author_namer,
    )
    summary = summarize_thread(msgs, summarizer=summarizer,
                               requester=requester, store=store)
    old_permalink = _safe_permalink(client, old_channel_id, old_thread_ts)
    new_permalink = _safe_permalink(client, source_channel, new_thread_ts)

    # Phantom-ts safety: if the new_thread_ts doesn't resolve to a real
    # Slack message (chat.getPermalink failed → new_permalink is None),
    # the trigger message has likely been deleted/edited or never existed.
    # Posting with thread_ts=<invalid> silently falls back to a top-level
    # message — which is exactly the incident (the summary
    # landed at channel level instead of in a thread). Abort the post
    # entirely; the caller's Claude run will still proceed in whichever
    # thread bot.py picked.
    if new_permalink is None:
        log.warning(
            "recall_summary: skipping post — new_thread_ts=%s did not "
            "resolve to a Slack permalink (likely deleted or invalid). "
            "Refusing to post a recap that would land top-level.",
            new_thread_ts,
        )
        return RecallSummaryResult(
            summary=summary,
            summary_message_ts=None,
            new_permalink=None,
            old_permalink=old_permalink,
            backlink_message_ts=None,
        )

    # Post summary block in the NEW thread.
    summary_text = render_summary_block(old_permalink or "", summary)
    try:
        posted = client.chat_postMessage(
            channel=source_channel,
            thread_ts=new_thread_ts,
            text=summary_text,
            unfurl_links=False,
            unfurl_media=False,
        )
    except Exception as e:
        log.warning("recall_summary: failed to post summary in new thread: %s", e)
        posted = {}
    summary_message_ts = (posted or {}).get("ts") if isinstance(posted, dict) else None
    if not summary_message_ts:
        # bolt SlackResponse acts like a dict — fall back to .get()
        getter = getattr(posted, "get", None)
        if callable(getter):
            summary_message_ts = getter("ts")

    # Back-link in OLD thread. Defensive guard from the spec: skip if
    # the old channel id is missing (shouldn't happen with DMs, but the
    # ticket explicitly calls out the failure mode).
    backlink_ts: Optional[str] = None
    if old_channel_id and old_thread_ts:
        backlink_text = OLD_FORWARD_LINK_TEMPLATE.format(
            new_link=(
                f"<{new_permalink}|new thread>" if new_permalink else "the new thread"
            ),
        )
        try:
            back_resp = client.chat_postMessage(
                channel=old_channel_id,
                thread_ts=old_thread_ts,
                text=backlink_text,
                unfurl_links=False,
                unfurl_media=False,
            )
        except Exception as e:
            log.warning("recall_summary: failed to post backlink in old thread: %s", e)
            back_resp = {}
        if isinstance(back_resp, dict):
            backlink_ts = back_resp.get("ts")
        else:
            getter = getattr(back_resp, "get", None)
            if callable(getter):
                backlink_ts = getter("ts")

    # Persist pending-summary row so the override paths can find it.
    if store is not None and summary_message_ts:
        try:
            store.record_pending_recall_summary(
                channel=source_channel,
                new_thread_ts=new_thread_ts,
                summary_message_ts=summary_message_ts,
                old_channel_id=old_channel_id,
                old_thread_ts=old_thread_ts,
                summary_text=summary,
                now=now,
            )
        except Exception as e:
            log.warning("recall_summary: record_pending_recall_summary failed: %s", e)

    # Persist the thread-chain row so the original old_thread_ts is
    # never lost when the task pointer moves forward to the new thread.
    if store is not None:
        try:
            store.record_thread_recall_chain(
                old_thread_ts=old_thread_ts,
                new_thread_ts=new_thread_ts,
                old_channel_id=old_channel_id,
                new_channel_id=source_channel,
                now=now,
            )
        except Exception as e:
            log.warning("recall_summary: record_thread_recall_chain failed: %s", e)

    return RecallSummaryResult(
        summary=summary,
        summary_message_ts=summary_message_ts,
        new_permalink=new_permalink,
        old_permalink=old_permalink,
        backlink_message_ts=backlink_ts,
    )


def mark_summary_full_review_loaded(
    client: _PostClient,
    *,
    channel: str,
    summary_message_ts: str,
    original_text: str,
) -> None:
    """Edit the summary message in-place to mark that a full review was
    loaded. Spec calls for "<original summary> · [Full review loaded.]"
    suffix so it's obvious which path the bot took on this turn.
    """
    if not summary_message_ts:
        return
    suffix = " · [Full review loaded.]"
    new_text = original_text or ""
    if not new_text.endswith(suffix):
        new_text = new_text + suffix
    try:
        client.chat_update(
            channel=channel,
            ts=summary_message_ts,
            text=new_text,
        )
    except Exception as e:
        log.warning(
            "recall_summary: chat_update failed for %s/%s: %s",
            channel, summary_message_ts, e,
        )


def build_full_review_context(
    client,
    *,
    old_channel_id: str,
    old_thread_ts: str,
    max_messages: int = 200,
    author_namer: Optional[Callable[..., str]] = None,
) -> str:
    """Pull every message of the old thread (up to a safety cap) and
    render it as plain-text context to prepend to the Claude prompt
    when the super admin triggers a full review.

    Returns "" on failure so the caller can fall back to a normal turn.
    """
    msgs = fetch_old_thread_messages(
        client, old_channel_id, old_thread_ts, limit=max_messages,
        author_namer=author_namer,
    )
    return format_full_thread_history(msgs)
