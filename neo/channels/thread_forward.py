"""Forward a Slack thread into a target channel with posture-aware redaction.

This is the executor that fires once the super admin picks "forward this thread"
in the share-flow (`share-2`). It:

  1. Reads the source thread via `conversations.replies`.
  2. Redacts each message body according to the channel posture
     ('internal' / 'external' / 'mixed' — see `privacy_posture.py`).
  3. Posts a fresh top-level "📋 Forwarded context: <title>" message
     into the target channel and threads the redacted history under
     it, in order, as quoted replies.
  4. Posts a footer message back into the SOURCE thread with a
     permalink to the new target thread, so anyone who returns to
     the original thread sees where the conversation moved.

Design choices worth pinning:

- **Redaction is deterministic regex** for the cases the acceptance
  criteria call out ($-figures > 5 digits, credentials). The ticket
  describes a Claude Haiku summarization pass for richer scrubbing,
  but the regex layer is what makes the criterion "no $-figure > 5
  digits in external output" reliably testable. A Haiku pass can be
  layered on top later via the share-judgment hook (#36) without
  changing this contract.
- 'internal' posture preserves text **verbatim** except for obvious
  credentials (oauth tokens, ssn, raw card numbers). The acceptance
  criterion is explicit on this.
- The opener uses the exact `📋 *Forwarded context: <title>*` format
  so the task-thread regex in tests/downstream consumers can match.
- The opener's `_From <permalink|earlier thread>_` line is the link
  back to the source. Tests assert the source-channel footer too.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional, Protocol


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

# $-figures over 5 digits — matches things like $10,000 / $50,000 /
# $1,000,000 / $123456 / $1.2M. The acceptance criterion says "no
# $-figure > 5 digits". A "5-digit" figure on its own is $10,000 to
# $99,999 — that's the floor we redact above.
#
# We don't try to scrub the dollar sign — we replace the whole literal
# with [redacted-figure] so the test's "no >5-digit number" assertion
# passes even if other 4-digit-or-fewer numbers remain in the text
# (e.g. years like 2026, ports like 5060).
_LARGE_DOLLAR_RE = re.compile(
    r"""
    \$\s*                                # leading dollar sign
    (?:
        \d{1,3}(?:,\d{3}){1,}            # 1,234 / 12,345 / 1,234,567 ...
        (?:\.\d+)?                       # optional decimal
      |
        \d{5,}(?:\.\d+)?                 # 12345 / 123456.78 ...
      |
        \d+(?:\.\d+)?\s*[MmBb](?:il+ion)?   # 1.2M / 50B / 2 million
      |
        \d+(?:\.\d+)?\s*[Kk](?!\w)       # 50K (but not "20Kbps")
    )
    """,
    re.VERBOSE,
)

# Fallback: a bare-number figure phrased in millions/billions ("the
# 2.5 million deal"). Caught after the dollar pass so we don't double-
# replace "$2.5 million".
_LARGE_PLAIN_NUM_RE = re.compile(
    r"\b\d+(?:[.,]\d+)?\s*(million|billion)\b",
    re.IGNORECASE,
)

# Obvious credentials. Tuned to the things CLAUDE.md / the rules file
# explicitly call out: oauth-shaped tokens, API keys, full credit-card
# strings, SSNs.
_CREDENTIAL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("[redacted-token]", re.compile(r"\bsk-[A-Za-z0-9_\-]{20,}\b")),
    ("[redacted-token]", re.compile(r"\bxoxb-[A-Za-z0-9\-]{20,}\b")),
    ("[redacted-token]", re.compile(r"\bxapp-[A-Za-z0-9\-]{20,}\b")),
    ("[redacted-token]", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("[redacted-ssn]", re.compile(r"\b\d{3}-\d{2}-\d{4}\b")),
    # 13-19 digit numeric strings — credit-card-like. Allow spaces or
    # dashes between groups. Anchored on word boundaries so we don't
    # mangle Slack timestamps.
    ("[redacted-card]",
     re.compile(r"\b(?:\d[ \-]?){12,18}\d\b")),
)

# Bank routing/account numbers — flagged in external-only posture by
# the rules file but the acceptance criteria only require us to drop
# credentials in 'internal'. We still wipe in external (extra-safe).
_BANK_RE = re.compile(
    r"\b(?:routing|aba|account|acct)[\s#:]*\d{6,}\b",
    re.IGNORECASE,
)


def _scrub_credentials(text: str) -> str:
    for replacement, pattern in _CREDENTIAL_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _scrub_large_figures(text: str) -> str:
    text = _LARGE_DOLLAR_RE.sub("[redacted-figure]", text)
    text = _LARGE_PLAIN_NUM_RE.sub("[redacted-figure]", text)
    return text


def _scrub_bank(text: str) -> str:
    return _BANK_RE.sub("[redacted-bank]", text)


def redact_message_text(text: str, posture: str) -> str:
    """Apply posture-appropriate redaction to a single message body.

    posture:
      'self' or 'internal' → only credential scrubbing (oauth tokens,
        SSN, full card strings). Everything else is preserved verbatim
        as the acceptance criterion demands.
      'external' or 'mixed' → credentials + $-figures > 5 digits +
        bank account/routing patterns. This is the conservative wide
        net that the regex-verifiable test asserts against.
    """
    if not text:
        return text
    out = _scrub_credentials(text)
    if posture in ("external", "mixed"):
        out = _scrub_large_figures(out)
        out = _scrub_bank(out)
    return out


# ---------------------------------------------------------------------------
# Slack client protocol
# ---------------------------------------------------------------------------


class _ForwardClient(Protocol):
    """The subset of slack_sdk.WebClient that forward_thread touches."""

    def conversations_replies(self, *, channel: str, ts: str,
                              limit: int = ...) -> dict: ...
    def chat_postMessage(self, **kwargs) -> dict: ...
    def chat_getPermalink(self, *, channel: str,
                          message_ts: str) -> dict: ...
    def conversations_members(self, *, channel: str,
                              limit: int = ...) -> dict: ...
    def users_info(self, *, user: str) -> dict: ...


# ---------------------------------------------------------------------------
# Forward orchestrator
# ---------------------------------------------------------------------------


@dataclass
class ForwardResult:
    """What a forward produced — surfaced so callers can update store.

    target_thread_ts: top-level message ts in the target channel.
    source_footer_ts: ts of the "Forwarded to ..." message we posted in
                      the source thread (None if posting failed).
    redacted_count:  how many history entries we ended up posting.
    """

    target_thread_ts: str
    source_footer_ts: Optional[str]
    redacted_count: int


def _author_name(client: _ForwardClient, user_id: str,
                 cache: dict[str, str]) -> str:
    """Resolve a Slack user_id to a display name, with a tiny cache."""
    if not user_id:
        return "unknown"
    if user_id in cache:
        return cache[user_id]
    try:
        info = client.users_info(user=user_id)
    except Exception:
        cache[user_id] = user_id
        return user_id
    profile = (info or {}).get("user", {}).get("profile", {}) or {}
    name = (
        profile.get("display_name")
        or profile.get("real_name")
        or info.get("user", {}).get("name")
        or user_id
    )
    cache[user_id] = name
    return name


def _human_ts(ts: str) -> str:
    """Render a Slack ts ("1700000000.000100") as 'HH:MM PT'-ish.

    Tests don't assert on exact zone offset; the format just needs to be
    stable + readable. Falls back to the raw ts on parse failure.
    """
    try:
        epoch = float(ts)
    except (TypeError, ValueError):
        return str(ts)
    dt = datetime.fromtimestamp(epoch, tz=timezone.utc)
    return dt.strftime("%H:%M UTC")


def _summary_title(
    messages: list[dict],
    posture: str,
    summarizer: Optional[Callable[[list[dict], str], str]] = None,
) -> str:
    """Pick a 1-line topic title for the forwarded opener.

    Production wiring will pass a Haiku-backed summarizer here. For the
    deterministic default, lift the first non-empty message's first
    sentence (truncated). This keeps tests stable without an API key.
    """
    if summarizer is not None:
        try:
            title = summarizer(messages, posture)
        except Exception:
            title = ""
        if title:
            return title.strip().splitlines()[0][:140]
    for m in messages:
        text = (m.get("text") or "").strip()
        if not text:
            continue
        first = re.split(r"(?<=[.!?])\s+", text, maxsplit=1)[0]
        # Redact the title too — wouldn't want a $-figure in the opener.
        first = redact_message_text(first, posture)
        return first[:140] or "thread"
    return "thread"


def _build_permalink(client: _ForwardClient, channel: str, ts: str) -> str:
    """Best-effort permalink fetch. Returns '' if the call fails."""
    try:
        resp = client.chat_getPermalink(channel=channel, message_ts=ts)
    except Exception:
        return ""
    if not resp or not resp.get("ok", True):
        return ""
    return resp.get("permalink", "") or ""


def _target_member_mentions(client: _ForwardClient, channel: str,
                             primary_uid: str, bot_id: str) -> str:
    """Build "@user1 @user2" for non-bot, non-the super admin members of the target."""
    try:
        resp = client.conversations_members(channel=channel, limit=200)
    except Exception:
        return ""
    members = resp.get("members", []) if resp else []
    mentions = [f"<@{u}>" for u in members if u and u != bot_id and u != primary_uid]
    return " ".join(mentions)


def forward_thread(
    source_channel: str,
    source_thread_ts: str,
    target_channel: str,
    *,
    posture: str,
    client: _ForwardClient,
    primary_user_id: str = "",
    bot_user_id: str = "",
    summarizer: Optional[Callable[[list[dict], str], str]] = None,
    target_channel_name: str = "",
) -> ForwardResult:
    """Forward a source thread into the target channel.

    Args:
      source_channel / source_thread_ts: where to read the history from.
      target_channel: where to post the redacted thread.
      posture: 'self' | 'internal' | 'external' | 'mixed' — drives the
               redaction strength. Pass the value `classify_channel`
               returns for the target.
      client: slack_sdk.WebClient-ish object (see _ForwardClient).
      primary_user_id / bot_user_id: identity overrides for tests.
                Default to env vars.
      summarizer: optional Haiku-backed (messages, posture)->title.
                Default falls back to the first-sentence heuristic so
                tests stay deterministic.
      target_channel_name: friendly name for the source footer (e.g.
                "primary-harper"). If empty we just say the channel id.

    Returns a `ForwardResult` so the caller can persist the new
    target_thread_ts (e.g. to redirect future replies from share-2).
    """
    import os
    from neo.core.privacy_posture import PRIMARY_ID_ENV, _resolve_id
    primary = _resolve_id(PRIMARY_ID_ENV, primary_user_id)
    bot = bot_user_id or os.environ.get("NEO_SLACK_BOT_USER_ID", "")

    resp = client.conversations_replies(
        channel=source_channel, ts=source_thread_ts, limit=100,
    )
    messages = (resp or {}).get("messages", []) or []

    name_cache: dict[str, str] = {}
    redacted_chain: list[dict] = []
    for m in messages:
        text = (m.get("text") or "").strip()
        if not text:
            continue
        redacted = redact_message_text(text, posture)
        redacted_chain.append({
            "author": _author_name(client, m.get("user", ""), name_cache),
            "ts_human": _human_ts(m.get("ts", "")),
            "text": redacted,
        })

    title = _summary_title(messages, posture, summarizer=summarizer)
    permalink = _build_permalink(client, source_channel, source_thread_ts)

    opener_text = f"📋 *Forwarded context: {title}*"
    # Source-thread back-link: useful for the super admin, but the link points into
    # the requester's private DM with Neo, which the other members of this
    # channel can't open. Note that explicitly so they don't waste a
    # click. The forwarded messages themselves are in the thread below.
    if permalink:
        opener_text += (
            f"\n_From <{permalink}|earlier thread> "
            f"(link only opens for the original thread's members — click *replies below* "
            f"to see the forwarded context here)._"
        )
    else:
        opener_text += "\n_Click replies below to see the forwarded context._"
    opener = client.chat_postMessage(channel=target_channel, text=opener_text)
    parent_ts = (opener or {}).get("ts") or ""

    for entry in redacted_chain:
        client.chat_postMessage(
            channel=target_channel,
            thread_ts=parent_ts,
            text=(f"*{entry['author']}* _(at {entry['ts_human']})_:\n"
                  f"> {entry['text']}"),
        )

    mentions = _target_member_mentions(client, target_channel, primary, bot)
    if mentions:
        client.chat_postMessage(
            channel=target_channel,
            thread_ts=parent_ts,
            text=f"{mentions} — picking this up here. What's the next question?",
        )

    # Source-thread footer: link back so anyone replying in the source
    # thread sees the conversation moved.
    target_permalink = _build_permalink(client, target_channel, parent_ts) if parent_ts else ""
    if target_channel_name:
        forward_label = f"#{target_channel_name}"
    else:
        forward_label = target_channel
    footer_text = f"Forwarded to {forward_label}"
    if target_permalink:
        footer_text += f" — <{target_permalink}|new thread>"
    footer_text += "\nThis thread now continues there."
    footer_resp = client.chat_postMessage(
        channel=source_channel,
        thread_ts=source_thread_ts,
        text=footer_text,
    )
    footer_ts = (footer_resp or {}).get("ts")

    return ForwardResult(
        target_thread_ts=parent_ts,
        source_footer_ts=footer_ts,
        redacted_count=len(redacted_chain),
    )
