"""Parser for @neo share-thread / add-person commands.

Recognizes natural phrasings the super admin uses in Slack threads:
- "@neo add @harper to this thread"
- "@neo share with @harper"
- "@neo loop in @harper and @member_e"
- "@neo include @harper, @member_e"

Returns the list of Slack user_ids referenced as <@U...> mentions, or
None if the message is not a share request. The orchestrator in
`share_handler.py` does the rest (channel lookup, numbered prompt,
veto-DM, decision wait).
"""
from __future__ import annotations

import re


# The leading @neo mention is optional inside a thread the bot is
# already replying in — the super admin often drops the @-prefix once we're in the
# thread. We still anchor on a bot-name token so we never grab unrelated
# "share with…" chatter between humans.
SHARE_RE = re.compile(
    # The dispatcher in bot._process is already gating: this parser only
    # runs on messages from the super admin in his DM with Neo OR messages where
    # Neo was @-mentioned. So we don't need to anchor on a bot
    # mention here — bot.py's `_strip_mentions` removes <@Neo> before
    # calling us, and "add @X" / "share with @X" in this DM is unambiguous.
    #
    # Match a leading optional bot mention (any of: `<@Uxxx>`,
    # `@neo`, `neo`) then the verb. The mention prefix is
    # optional so `share with @harper` works as a follow-up message
    # in an active thread.
    r"^\s*"
    r"(?:(?:<@U[A-Z0-9]+>|@?neo)[,:]?\s+)?"
    r"(?:can\s+you\s+)?"
    r"(?:add|share\s+(?:this\s+|the\s+)?(?:thread\s+)?with|"
    r"loop\s+in|include|invite)\s+"
    r"(.+?)$",
    re.IGNORECASE | re.DOTALL,
)

_USER_MENTION_RE = re.compile(r"<@(U[A-Z0-9]+)>")


def parse_share_intent(text: str) -> list[str] | None:
    """Return list of @-mentioned user_ids if `text` is a share request.

    Returns None if the message doesn't look like a share/add command.
    Returns [] if a share verb matched but no <@U…> mentions were found —
    the caller can decide whether to ask for clarification or ignore.
    """
    if not text:
        return None
    m = SHARE_RE.match(text.strip())
    if not m:
        return None
    targets_blob = m.group(1)
    # Slack mentions arrive as <@U123ABC>. We dedupe while preserving the
    # first-seen order so "loop in @V and @M and @V" → [V, M].
    seen: list[str] = []
    for uid in _USER_MENTION_RE.findall(targets_blob):
        if uid not in seen:
            seen.append(uid)
    # A verb match without any <@U...> mention is ambiguous "share with the
    # team" prose — treat as not-a-share-request so we don't trigger the
    # numbered prompt on chatter. Caller treats `None` as "fall through".
    return seen or None


_SLACK_CHANNEL_NAME_SAFE = re.compile(r"[^a-z0-9_-]+")


def slack_channel_name(parts: list[str], *, max_len: int = 80) -> str:
    """Build a Slack-safe private-channel name from a list of name parts.

    Slack channel names must match `^[a-z0-9-_]{1,80}$`. We lowercase,
    replace any non-conforming character with '-', collapse runs of '-',
    and truncate. Empty parts are skipped.

    Example: ["Avery Harper", "Jordan", "bot"] → "avery-harper-jordan-bot"
    """
    cleaned: list[str] = []
    for p in parts:
        if not p:
            continue
        slug = _SLACK_CHANNEL_NAME_SAFE.sub("-", p.lower()).strip("-")
        if slug:
            cleaned.append(slug)
    if not cleaned:
        return ""
    name = "-".join(cleaned)
    name = re.sub(r"-+", "-", name).strip("-")
    return name[:max_len]
