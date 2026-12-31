"""Quick reactions: Neo's instant emoji acknowledgement, and Neo noticing
reactions people leave (owner decision).

Two jobs, both fast-tier and both strictly best-effort (a failure here only
means Neo doesn't react, the turn itself is untouched):

1. ACK A MESSAGE. When someone posts in a web thread, Neo may tap an emoji
   on that message within a few hundred milliseconds, so the app feels like
   it heard you while the full turn spins up. NOT every message: a plain
   request gets nothing, so the reaction keeps meaning something.
     - ``rule_ack`` is a deterministic matcher (microseconds) for the obvious
       cases ("thanks" -> 🙏, "lol" -> 😂, "it shipped!" -> 🎉). Its answer
       rides back on the POST response, so the client paints it at once.
     - ``model_ack`` asks the fast model when the rules have no opinion. It
       runs off the request thread under a hard timeout and lands via the
       poll's ``reactions_version``.

2. NOTICE A REACTION. When a person reacts to a message, ``react_back`` lets
   the fast model decide whether Neo reacts too (usually not), and
   ``reactions_digest`` folds every human reaction since the last human
   message into the NEXT turn's prompt, so the brain knows "Avery gave your
   summary a 👎" even though nobody typed it.

Neo's reactor id is the literal ``REACTOR`` ('echo'), the value the
message_reactions table reserved for it.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime
from typing import Callable, Optional

log = logging.getLogger(__name__)

REACTOR = "echo"

# The ack is the small set an assistant can use without it reading as odd.
# The model is CONSTRAINED to these, so it cannot invent a 🍆.
ACK_EMOJIS = ("👍", "👀", "🙏", "🎉", "😂", "❤️", "🔥", "🙌", "💯", "🫡", "😮", "🤝")

_MAX_BODY = 600
MODEL_TIMEOUT_SEC = 2.5


def enabled() -> bool:
    """Kill switch: NEO_QUICK_REACT=0 turns both halves off."""
    return (os.environ.get("NEO_QUICK_REACT", "1").strip().lower()
            not in ("0", "false", "no", "off"))


# ---------------------------------------------------------------------------
# 1. Ack a message
# ---------------------------------------------------------------------------

# Order matters: first match wins. Every pattern is anchored to the WHOLE
# message being that sentiment (short messages only, see rule_ack), so
# "thanks, now also pull the Q3 numbers" is a request and gets 👀 below,
# not a 🙏 that would read as Neo closing the conversation.
_RULES: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^(lol+|lmao+|(ha){2,}h?|(he){2,}h?|😂+|🤣+)\W*$", re.I), "😂"),
    (re.compile(r"^(ty|thx|thanks?( (you|so much|a lot|again|neo))?|thank you"
                r"( (so much|neo|again))?|much appreciated|appreciate (it|you))\W*$",
                re.I), "🙏"),
    (re.compile(r"^((it )?(shipped|works|worked|merged|launched|landed|is live)"
                r"|we (won|closed|signed)( it)?|signed|closed)\W*!*\W*$", re.I), "🎉"),
    (re.compile(r"^(perfect|awesome|amazing|great( (job|work))?|nice( (job|work))?"
                r"|love (it|this)|beautiful|nailed it|brilliant|excellent)\W*$",
                re.I), "🙌"),
    (re.compile(r"^(ok(ay)?|k|kk|got it|sounds good|cool|sgtm|will do|on it"
                r"|roger|copy( that)?|understood|noted)\W*$", re.I), "👍"),
]


def rule_ack(body: str) -> Optional[str]:
    """The instant path: an emoji for an obvious short message, else None.

    None means "no opinion", not "don't react": the caller may still ask
    the model. A long message never matches here."""
    text = (body or "").strip()
    if not text or len(text) > 60:
        return None
    for pat, emoji in _RULES:
        if pat.match(text):
            return emoji
    return None


_ACK_SYSTEM = (
    "You are the instant-reaction reflex of Neo, a work assistant inside a "
    "chat app. A user just sent the message below. Decide whether Neo should "
    "tap ONE emoji reaction on it right now, the way an attentive colleague "
    "would in Slack, before Neo writes its real reply.\n"
    "React only when it is natural: good news, thanks, a joke, excitement, "
    "an urgent problem being reported (👀 = 'looking at it now'), or a "
    "clear go-ahead (🫡 / 👍). Most ordinary requests and questions get NO "
    "reaction; overusing reactions makes them meaningless. Never react to "
    "bad news, a complaint about Neo, grief, or anything sensitive with a "
    "cheerful emoji; prefer no reaction.\n"
    'Reply with JSON: {"emoji": "<one of the allowed>"} or {"emoji": null}.'
)

_ACK_SCHEMA = {
    "type": "object",
    "properties": {
        "emoji": {"anyOf": [{"type": "string", "enum": list(ACK_EMOJIS)},
                            {"type": "null"}]},
    },
    "required": ["emoji"],
    "additionalProperties": False,
}


def _default_json(prompt: str, *, system: str, schema: dict,
                  purpose: str, timeout: float, requester: Optional[str],
                  store=None):
    try:
        from neo.core import intelligence
    except Exception:  # noqa: BLE001 — no engine, no reaction
        return None
    return intelligence.complete_json(
        prompt, purpose=purpose, max_tokens=30, schema=schema,
        system=system, timeout=timeout, requester=requester, store=store,
    )


def _pick(raw) -> Optional[str]:
    """Pull a valid ACK emoji out of the model reply, tolerating a JSON
    string as well as a parsed dict. Anything off-list is None."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except Exception:  # noqa: BLE001
            return None
    if not isinstance(raw, dict):
        return None
    e = raw.get("emoji")
    return e if isinstance(e, str) and e in ACK_EMOJIS else None


def model_ack(body: str, *, complete_json: Callable | None = None,
              timeout: float = MODEL_TIMEOUT_SEC,
              requester: Optional[str] = None, store=None) -> Optional[str]:
    """The considered path: ask the fast model. None on any failure."""
    text = (body or "").strip()
    if not text:
        return None
    prompt = (f"Allowed emoji: {' '.join(ACK_EMOJIS)}\n\n"
              f"Message:\n{text[:_MAX_BODY]}\n\nJSON:")
    # The call is FOR the person who posted the message (their seat first).
    call = complete_json or (lambda p, **kw: _default_json(
        p, requester=requester, store=store, **kw))
    try:
        raw = call(prompt, system=_ACK_SYSTEM, schema=_ACK_SCHEMA,
                   purpose="quick_react", timeout=timeout)
    except Exception:  # noqa: BLE001
        log.info("quick_react.model_ack failed", exc_info=True)
        return None
    return _pick(raw)


def add_neo_reaction(store, *, task_number: int, message_id: int,
                     emoji: str, now: int | None = None) -> bool:
    """Put Neo's reaction on a message. ADD-only: if Neo already has that
    emoji there it stays (a toggle would take it back off)."""
    return store.add_reaction(
        message_id=int(message_id), task_number=int(task_number),
        reactor=REACTOR, emoji=emoji, now=int(now or time.time()),
    )


def ack_in_background(store, *, task_number: int, message_id: int,
                      body: str, complete_json: Callable | None = None,
                      requester: Optional[str] = None) -> None:
    """The slow half of the ack, meant to run on a daemon thread after the
    POST has already returned: ask the model, add the reaction if it picked
    one. The client sees it on its next reactions_version poll."""
    try:
        emoji = model_ack(body, complete_json=complete_json,
                          requester=requester, store=store)
        if emoji:
            add_neo_reaction(store, task_number=task_number,
                             message_id=message_id, emoji=emoji)
            log.info("quick_react ack task=%s msg=%s emoji=%s (model)",
                     task_number, message_id, emoji)
    except Exception:  # noqa: BLE001 — a reaction must never surface as an error
        log.info("quick_react ack failed task=%s", task_number, exc_info=True)


# ---------------------------------------------------------------------------
# 2. Notice a reaction
# ---------------------------------------------------------------------------

_BACK_SYSTEM = (
    "You are the reaction reflex of Neo, a work assistant inside a chat app. "
    "Someone just added an emoji reaction to a message in a thread Neo is "
    "part of. Decide whether Neo should add ONE emoji reaction of its own to "
    "the SAME message. Usually the answer is no: a person's 👍 needs nothing "
    "back. React only when it would feel natural between colleagues, e.g. "
    "joining a 🎉 on good news, or 🙏 when someone hearts Neo's work. Never "
    "answer a negative reaction (👎, 😢, 😡) with a cheerful one; prefer "
    "null. Neo will separately see every reaction on its next turn, so "
    "nothing is lost by staying quiet.\n"
    'Reply with JSON: {"emoji": "<one of the allowed>"} or {"emoji": null}.'
)


def react_back(*, emoji: str, reactor_name: str, message_author: str,
               message_body: str, complete_json: Callable | None = None,
               timeout: float = MODEL_TIMEOUT_SEC,
               requester: Optional[str] = None, store=None) -> Optional[str]:
    """Should Neo add its own reaction after a human reacted? Emoji or None."""
    whose = "Neo's own message" if message_author == REACTOR else "a person's message"
    prompt = (f"Allowed emoji: {' '.join(ACK_EMOJIS)}\n\n"
              f"{reactor_name} reacted {emoji} to {whose}:\n"
              f"{(message_body or '').strip()[:_MAX_BODY]}\n\nJSON:")
    # The call is FOR the person who reacted (their seat first).
    call = complete_json or (lambda p, **kw: _default_json(
        p, requester=requester, store=store, **kw))
    try:
        raw = call(prompt, system=_BACK_SYSTEM, schema=_ACK_SCHEMA,
                   purpose="quick_react", timeout=timeout)
    except Exception:  # noqa: BLE001
        log.info("quick_react.react_back failed", exc_info=True)
        return None
    # Joining with the SAME emoji (🎉 on a 🎉) is allowed: that is what a
    # colleague does.
    return _pick(raw)


def react_back_in_background(store, *, task_number: int, message_id: int,
                             emoji: str, reactor: str, reactor_name: str,
                             complete_json: Callable | None = None) -> None:
    """Daemon-thread body for the reaction route: look up the message,
    let the model decide, add Neo's reaction if it chose one."""
    try:
        msg = store.get_vulcan_message(int(message_id))
        if not msg or int(msg.get("task_number") or 0) != int(task_number):
            return
        # Never react to a reaction on a row Neo itself can't sensibly join
        # (progress / tool rows): only real message rows.
        if (msg.get("kind") or "message") != "message":
            return
        author = (msg.get("author") or "").strip().lower()
        pick = react_back(emoji=emoji, reactor_name=reactor_name,
                          message_author=author,
                          message_body=msg.get("body") or "",
                          complete_json=complete_json,
                          requester=reactor, store=store)
        if pick:
            add_neo_reaction(store, task_number=task_number,
                             message_id=message_id, emoji=pick)
            log.info("quick_react back task=%s msg=%s %s->%s",
                     task_number, message_id, emoji, pick)
    except Exception:  # noqa: BLE001
        log.info("quick_react back failed task=%s", task_number, exc_info=True)


def reactions_digest(store, *, task_number: int, since_ts: int,
                     name_for: Callable[[str], str] | None = None,
                     tz: str = "America/Los_Angeles", limit: int = 20) -> str:
    """A short block for the next turn's prompt: every HUMAN reaction in
    this task added after ``since_ts`` (normally the previous human
    message), quoting the message it landed on. Empty string when none.

    Reactions that were added and then removed are simply absent: the
    table holds only reactions standing right now, which is what Neo should
    act on anyway."""
    rows = store.list_task_reactions_since(int(task_number), int(since_ts),
                                           exclude_reactor=REACTOR,
                                           limit=limit)
    if not rows:
        return ""
    try:
        from zoneinfo import ZoneInfo
        zone = ZoneInfo(tz)
    except Exception:  # noqa: BLE001
        zone = None
    lines = []
    for r in rows:
        who = (name_for(r["reactor"]) if name_for else None) or r["reactor"]
        whose = "your message" if r.get("message_author") == REACTOR else (
            "their own message" if r.get("message_author") == r["reactor"]
            else "a message")
        snippet = " ".join((r.get("message_body") or "").split())[:120]
        when = ""
        if zone is not None:
            when = datetime.fromtimestamp(int(r["created_at"]), zone).strftime(
                " at %-I:%M %p %Z")
        lines.append(f'- {who} reacted {r["emoji"]} to {whose}{when}: "{snippet}"')
    return ("[Reactions in this thread since the last message (nobody typed "
            "these; use them as signal, and do not reply to them one by "
            "one):\n" + "\n".join(lines) + "]")
