"""Reply-or-stay-silent heuristic for multi-user Slack channels.

Port of the old voice silent_mode to the Slack text path. In a 1:1 DM
(`channel_type='im'`) the bot always responds. In any channel/group/mpim
with multiple humans, we have to decide whether an inbound message is
addressed to Neo or just side-talk between humans we happen to share
a channel with.

R-numbering mirrors voice (R1 = direct address, R3 = ack, etc.) so the
two layers stay legible together.

Conservative-default config:

    TEXT_SILENT_MODE=conservative  # only direct @-mention wins (default)
    TEXT_SILENT_MODE=normal        # also fires R4 (name+question) + R5 (attn window)
    TEXT_SILENT_MODE=permissive    # reserved; same as normal for now

Per the super admin's guidance: ship as conservative for the first week,
loosen once we have observed-false-negative data.
"""
from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from enum import Enum


class Action(str, Enum):
    RESPOND = "respond"
    SILENT = "silent"
    ACK = "ack"


@dataclass(frozen=True)
class TextDecision:
    action: Action
    reason: str
    confidence: float


# Neo's Slack user_id. Hard-coded to match the voice silent_mode's
# Neo regex pattern — single source of truth lives in the Slack app
# manifest, but we pin it here so the regex stays anchored to the real
# bot. If the workspace ever re-installs, bump this.
NEO_SLACK_BOT_USER_ID = __import__("neo.core.org_config", fromlist=["env_or"]).env_or(
    "slack_bot_user_id", "NEO_SLACK_BOT_USER_ID", "SLACK_BOT_USER_ID")

# Unconfigured -> a pattern that never matches (no direct-mention shortcut).
_DIRECT_MENTION_RE = re.compile(
    rf"<@{re.escape(NEO_SLACK_BOT_USER_ID)}>" if NEO_SLACK_BOT_USER_ID else r"(?!x)x",
    re.IGNORECASE)

# Names the assistant answers to: the org's persona name (assistant_name), the
# product name, and the org's legacy aliases (assistant_name_aliases) -- org
# data, read live so a rename is a setting, not a deploy.
_LEGACY_ALIASES_DEFAULT = "echo, echobot, echo bot"


def _split_names(raw: str) -> list[str]:
    return [n.strip().lstrip("@").strip() for n in (raw or "").split(",")
            if n.strip().lstrip("@").strip()]


def _org(key: str, default: str) -> str:
    try:
        from neo.core import org_config
        v = org_config.get(key, default)
    except Exception:  # noqa: BLE001 -- a config read must never break the gate
        v = default
    return v if isinstance(v, str) else default


def wake_names() -> tuple[str, ...]:
    """Every name that addresses the assistant, lowercased, deduped."""
    from neo.core.branding import PRODUCT_NAME, assistant_name
    names = [assistant_name(), PRODUCT_NAME,
             *_split_names(_org("assistant_name_aliases", _LEGACY_ALIASES_DEFAULT))]
    out: list[str] = []
    for n in names:
        n = " ".join(n.lower().split())
        if n and n not in out:
            out.append(n)
    return tuple(out)


def side_talk_names() -> tuple[str, ...]:
    """The org's roster names for side-talk detection; () = detection off.
    A name the assistant itself answers to is never side-talk."""
    wake = set(wake_names())
    out: list[str] = []
    for n in _split_names(_org("slack_side_talk_names", "")):
        n = " ".join(n.lower().split())
        if n and n not in wake and n not in out:
            out.append(n)
    return tuple(out)


def _alternation(names) -> str:
    # Longest first so "echo bot" wins over "echo"; an inner space also
    # matches none ("echo bot" == "echobot").
    parts = [r"\s*".join(re.escape(t) for t in n.split())
             for n in sorted(names, key=len, reverse=True)]
    return "|".join(parts)


# A name is a whole word: not inside "neon"/"neoprene"/"Neo4j"/"neo_x", and not
# a path/host/identifier piece ("neo/core", "neo.app", "x-neo").
_PRE = r"(?<![\w/.\-])"
_POST = r"(?![\w/@\-]|\.\w)"

_ADDRESS_WORDS = (
    r"can|could|would|will|please|pls|plz|what|whats|what's|when|where|who|why|"
    r"how|is|are|do|does|did|should|tell|show|draft|send|check|find|give|help|"
    r"make|pull|look|let|remind|schedule|book|summarize|write|i|we|you")

_RE_CACHE: dict[tuple, tuple[re.Pattern, re.Pattern]] = {}
_SIDE_CACHE: dict[tuple, re.Pattern | None] = {}


def _wake_res(names: tuple[str, ...]) -> tuple[re.Pattern, re.Pattern]:
    hit = _RE_CACHE.get(names)
    if hit is None:
        alt = _alternation(names)
        anywhere = re.compile(rf"{_PRE}@?(?:{alt}){_POST}", re.IGNORECASE)
        # Direct address: the message OPENS with the name as a vocative
        # ("Neo, ...", "hey neo ...", "@neo ...") or CLOSES with it
        # ("..., neo?"). Not just any mention ("I told Alex about Neo").
        name = rf"(?:{alt}){_POST}"
        tail = r"(?:\s*[,:;!?.\-\u2014]|\s+\S|\s*$)"
        address = re.compile(
            # "hey neo ...", "@neo ..." -- the greeting / @ marks the address
            rf"^\s*(?:(?:hey|hi|hello|yo|ok|okay|so)[,\s]+@?|@){name}{tail}"
            # "Neo, ..." / "Neo?" / "Neo" alone -- punctuation or nothing after
            rf"|^\s*{name}\s*(?:[,:;!?\u2014]|\.(?!\w)|$)"
            # "Neo can you ..." -- a bare leading name needs an addressing word
            # next, so a shell line ("echo $PATH") is not an address.
            rf"|^\s*{name}\s+(?:{_ADDRESS_WORDS})\b"
            # "..., neo?" -- trailing vocative
            rf"|[,;]\s*@?{name}\s*[?!.]*\s*$",
            re.IGNORECASE)
        hit = _RE_CACHE[names] = (anywhere, address)
    return hit


def _side_talk_re(names: tuple[str, ...]) -> re.Pattern | None:
    if names not in _SIDE_CACHE:
        _SIDE_CACHE[names] = re.compile(
            rf"^(?:hey\s+|hi\s+|yo\s+)?@?(?:{_alternation(names)})\b[,!:?\s]",
            re.IGNORECASE) if names else None
    return _SIDE_CACHE[names]


def mentions_name(text: str) -> bool:
    """The assistant's name appears anywhere as a whole word."""
    return bool(text) and bool(_wake_res(wake_names())[0].search(text))


def addressed_by_name(text: str) -> bool:
    """The message is spoken TO the assistant by name -- a leading or
    trailing vocative. This is a direct address, as explicit as an
    @-mention, so the strict group-channel gate accepts it too."""
    return bool(text) and bool(_wake_res(wake_names())[1].search(text.strip()))


def is_side_talk(text: str) -> bool:
    """The message opens by addressing a configured teammate (not the
    assistant). Always False when no roster is configured."""
    pat = _side_talk_re(side_talk_names())
    return bool(pat and text and pat.match(text.strip()))


# Single-token acks that should never wake the bot. Mirrors voice _ACK_WORDS
# but tuned to the text vocabulary humans actually type ("thx", "ty").
_ACK_WORDS = frozenset({
    "ok", "okay", "yeah", "yes", "thanks", "thx", "ty", "great", "perfect",
    "got it", "sounds good", "sure", "mhm", "mm", "cool", "nice", "yep",
    "yup", "k", "kk",
})

# Question-form heuristic: ends with '?', or starts with a wh/aux that
# almost always introduces a question.
_QUESTION_RE = re.compile(
    r"\?\s*$|^\s*(?:what|when|where|who|why|how|can|could|would|should|"
    r"is|are|do|does|did|will|may|might)\b",
    re.IGNORECASE,
)


# --- Mode --------------------------------------------------------------

class Mode(str, Enum):
    CONSERVATIVE = "conservative"
    NORMAL = "normal"
    PERMISSIVE = "permissive"


def mode_from_env() -> Mode:
    """Resolve TEXT_SILENT_MODE env var to a Mode. Unknown / unset = conservative."""
    raw = (os.environ.get("TEXT_SILENT_MODE") or "").strip().lower()
    if raw == "normal":
        return Mode.NORMAL
    if raw == "permissive":
        return Mode.PERMISSIVE
    return Mode.CONSERVATIVE


# --- Bot-turn tracker --------------------------------------------------
#
# R5 (attention-window question) needs to know how long ago Neo's
# last turn in this (channel, thread) was. We track this in-process —
# the conservative default doesn't even consult this number, and even in
# normal mode an in-memory tracker is fine: a bot restart resets the
# window to "no recent turn" which is the safe direction (more silent,
# not less).

_LAST_BOT_TURN_LOCK = threading.Lock()
_LAST_BOT_TURN: dict[tuple[str, str], float] = {}


def record_bot_turn(channel_id: str, thread_ts: str, *, now: float | None = None) -> None:
    """Stamp the current time as Neo's most-recent turn in this thread."""
    ts = now if now is not None else time.time()
    with _LAST_BOT_TURN_LOCK:
        _LAST_BOT_TURN[(channel_id, thread_ts)] = ts


def seconds_since_bot_turn(channel_id: str, thread_ts: str, *, now: float | None = None) -> float:
    """Seconds since Neo's last turn in this thread. Returns 999.0 if
    we have no record (cold start, fresh thread, or post-restart)."""
    with _LAST_BOT_TURN_LOCK:
        last = _LAST_BOT_TURN.get((channel_id, thread_ts))
    if last is None:
        return 999.0
    return (now if now is not None else time.time()) - last


def _reset_for_tests() -> None:
    """Test hook — clear the in-memory turn tracker between cases."""
    with _LAST_BOT_TURN_LOCK:
        _LAST_BOT_TURN.clear()


# --- Classifier --------------------------------------------------------

def classify_text(
    text: str,
    *,
    channel_members: int,
    seconds_since_bot_last: float,
    is_dm: bool,
    mode: Mode | None = None,
) -> TextDecision:
    """Decide RESPOND vs SILENT vs ACK for an inbound Slack message.

    Returns a TextDecision with a reason code (R0..R6) for observability.
    Caller is responsible for the bot's last-turn bookkeeping.
    """
    if mode is None:
        mode = mode_from_env()

    # R0: DMs (1:1) always respond — unchanged behavior.
    if is_dm:
        return TextDecision(Action.RESPOND, "R0_dm_unconditional", 1.0)

    stripped = (text or "").strip()

    # R1: direct @-mention always wins, in any mode.
    if _DIRECT_MENTION_RE.search(text or ""):
        return TextDecision(Action.RESPOND, "R1_direct_mention", 0.99)

    # R1b: spoken TO the assistant by name ("Neo, can you...", "hey neo",
    # "..., neo?") is as direct as an @-mention -- respond in any mode.
    if addressed_by_name(stripped):
        return TextDecision(Action.RESPOND, "R1b_name_address", 0.95)

    # R2: side-talk to a named human (not Neo) → silent. The roster is org
    # data (slack_side_talk_names); unconfigured = this rule is off.
    if is_side_talk(stripped):
        return TextDecision(Action.SILENT, "R2_side_talk", 0.9)

    # R3: pure ack ("thanks", "ok", "got it") → silent. Strip trailing
    # punctuation before the dictionary check so "thanks!" still matches.
    normalized = stripped.lower().strip(".,!?")
    if normalized in _ACK_WORDS:
        return TextDecision(Action.SILENT, "R3_pure_ack", 0.9)

    # R4 + R5 are the looser paths — conservative mode suppresses both.
    if mode is Mode.CONSERVATIVE:
        return TextDecision(Action.SILENT, "R6_default_silent", 0.6)

    # R4: name-mention without <@> + question → respond. "did neo send
    # it?" wakes the bot in normal mode even without the formal mention.
    if mentions_name(text or "") and _QUESTION_RE.search(stripped):
        return TextDecision(Action.RESPOND, "R4_name_mention_question", 0.85)

    # R5: within the attention window of Neo's last turn + question
    # → respond. Continuation of an ongoing bot turn.
    if seconds_since_bot_last < 30 and _QUESTION_RE.search(stripped):
        return TextDecision(Action.RESPOND, "R5_attention_window_question", 0.8)

    # R6: conservative default — when in doubt, stay silent.
    return TextDecision(Action.SILENT, "R6_default_silent", 0.6)
