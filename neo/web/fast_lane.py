"""The web FAST LANE — answer trivial turns in ~2s instead of ~minutes.

The 8-minute problem: EVERY web composer message
spun the full heavy brain — 100KB+ system prompt, all MCPs, tool loops —
even for "thanks!", "what did you say the total was?", or "how long will
this take?". The voice agent solved this a month ago with a dual-loop
(fast ack brain + slow tool brain); this is that pattern for the web.

Policy — deliberately conservative (feedback_no_unverified_claims):
  * The fast model may answer ONLY from the conversation text itself.
  * Any request to DO anything (check, send, schedule, create, fix, look
    up) → DEFER. Any fact not literally present in the thread → DEFER.
  * DEFER costs ~1-2s added to a turn that takes minutes — invisible.
    A wrong fast answer costs trust — expensive. When unsure: DEFER.

Hard guards run before any model call so obviously-substantive turns never
even pay the classification latency.
"""
from __future__ import annotations

import logging
import os
from neo.core.config import setting
import re
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent.parent
# the web app runs with the repo root as cwd, but a test or a script may not — and
# ``neo`` has to resolve from the repo root.
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from neo.core import intelligence  # noqa: E402
from neo.core.shared_prompts import PRONOUN_RULE  # noqa: E402

log = logging.getLogger("neo.web.fast_lane")

MAX_BODY_CHARS = 600          # longer = substantive → heavy lane
CONTEXT_MESSAGES = 14         # recent rows the fast model sees
CONTEXT_CLIP = 700            # per-message clip
TIMEOUT_SECS = 6.0
# LONG-THREAD STAND-DOWN. The fast model sees the last
# CONTEXT_MESSAGES rows, clipped — in a short chat that IS the conversation; in
# a working thread it is a keyhole. A user who
# says "Not done yet, two left" there can get "What's the priority?" back, and
# because a fast answer marks the task done, the real session never sees the
# message.
# Past this many conversational messages the thread is too big for the keyhole:
# the heavy lane answers. ECHO_FAST_LANE_MAX_THREAD_MSGS overrides (0 = never
# use the fast lane at all).
MAX_THREAD_MESSAGES = 60

_URL_RE = re.compile(r"https?://", re.I)
# Complaints / meta-questions about Neo's own behavior or output. The fast
# model can't see Neo's tool history or capabilities, so it CONFABULATES:
# a complaint that nothing was being sent can get an instant reply claiming
# Neo "can't fetch emails or pull PDFs" when it just did. Anything disputing,
# questioning, or complaining about Neo goes to the brain that has the
# receipts.
_META_COMPLAINT_RE = re.compile(
    r"(?:\byou\s+(?:aren'?t|are\s+not|didn'?t|don'?t|never|can'?t|cannot|"
    r"haven'?t|keep|still|said|claimed|promised|lied)\b"
    r"|\bwhat(?:'s| is| the)\b.{0,24}\bgoing on\b"
    r"|\bwtf\b|\bwhat the (?:fuck|hell)\b"
    r"|\bmakes?\s+(?:no\s+)?sense\b"
    r"|\blook at th(?:is|e) thread\b"
    r"|\bwhy\s+(?:do|did|don'?t|didn'?t|are|is|was)\s+(?:you|echo|this|it)\b"
    r"|\b(?:dissatisfied|unacceptable|broken|bug|garbage|nonsense|slop)\b)",
    re.I,
)
# Messages that OPEN with an action verb are work orders, not chat — skip the
# fast lane for free (~8s saved per deferred turn) instead of asking Haiku.
_ACTION_OPEN_RE = re.compile(
    r"^\s*(?:please\s+|pls\s+|now\s+|actually\s+|also\s+|and\s+|then\s+|go\s+)*"
    r"(?:check|send|schedule|create|make|build|fix|update|delete|remove|draft|"
    r"write|post|publish|find|search|look|pull|fetch|get|run|verify|confirm|"
    r"email|call|text|book|cancel|add|upload|download|deploy|restart)\b",
    re.I,
)

_SYSTEM = """You are <<A>>'s FAST LANE. <<A>> is this organization's AI assistant; the user \
is mid-conversation with it. Decide whether the NEWEST user message can be \
answered completely and correctly using ONLY the conversation text provided — \
no tools, no email/calendar/file access, no outside facts, no guesses.

Reply with EXACTLY the single word DEFER when ANY of these hold:
- the message asks <<A>> to do, check, send, fetch, schedule, create, delete, \
fix, post, or look anything up
- answering needs any fact not literally present in the conversation
- the message includes or refers to an attachment, image, or link
- you are unsure in any way

NEVER acknowledge a task, promise to do something, or say you are doing \
something ("Got it — updating…", "I'll stage…", "let me…") — you CANNOT do \
anything, and a promise silently closes the request. A message that warrants \
that kind of reply is a work order: DEFER.

NEVER make ANY claim about what <<A>> can or cannot do or access (email, \
calendar, files, accounts, tools). You do not know <<A>>'s capabilities — \
<<A>> DOES have real tool access you can't see, and describing YOUR limits as \
<<A>>'s is lying to the user. If the user is complaining about, disputing, or \
asking you to explain <<A>>'s behavior or a previous reply: DEFER.

Otherwise (acknowledgments, thanks, questions about what was already said, \
simple restatements or summaries of the conversation itself) reply with the \
answer: brief, warm, plain prose, no preamble, no markdown headers. Never \
mention this fast/slow distinction. Never invent facts."""
# No gendered pronoun from a first name (the RULEBOOK never
# reaches this call, so the rule rides along here).
_SYSTEM += "\n\n" + PRONOUN_RULE


def _system() -> str:
    """The fast-lane system prompt with the configured assistant name."""
    from . import org_settings
    return _SYSTEM.replace("<<A>>", org_settings.assistant_name())


def _hard_guards(body: str) -> bool:
    """True → skip the fast lane without spending a model call."""
    # iOS types curly apostrophes — "didn’t" must match didn'?t.
    b = (body or "").replace("’", "'").replace("‘", "'").strip()
    if not b or len(b) > MAX_BODY_CHARS:
        return True
    if _URL_RE.search(b):
        return True
    if "[" in b:  # markers/attachments/cards — heavy lane's business
        return True
    if _ACTION_OPEN_RE.match(b):  # opens with a work-order verb
        return True
    if _META_COMPLAINT_RE.search(b):  # disputing/complaining about Neo itself
        return True
    return False


def _max_thread_messages() -> int:
    raw = setting("FAST_LANE_MAX_THREAD_MSGS", "").strip()
    try:
        return int(raw) if raw else MAX_THREAD_MESSAGES
    except ValueError:
        return MAX_THREAD_MESSAGES


def _conversation(store, task_number: int) -> list[dict]:
    """The thread's conversational rows (no progress/draft/tool rows)."""
    rows = store.list_vulcan_messages(task_number, since_id=0)
    return [
        m for m in rows
        if (m.get("kind") or "message") == "message" and (m.get("body") or "").strip()
    ]


def _context(rows: list[dict]) -> str:
    keep = rows[-CONTEXT_MESSAGES:]
    out = []
    for m in keep:
        who = "User" if m.get("author") not in ("echo", "reminder") else "Assistant"
        out.append(f"{who}: {(m['body'] or '').strip()[:CONTEXT_CLIP]}")
    return "\n\n".join(out)


def try_fast_answer(store, task: dict, body: str, *,
                    requester: str | None = None) -> str | None:
    """The fast answer text, or None → dispatch the heavy lane as usual."""
    if _hard_guards(body):
        return None
    task_number = int(task["task_number"])
    rows = _conversation(store, task_number)
    cap = _max_thread_messages()
    if len(rows) > cap:
        log.info("fast lane skipped task=%s (long thread: %d msgs > %d)",
                 task_number, len(rows), cap)
        return None
    # The fast lane never blocks the heavy lane: intelligence.complete returns
    # None (rather than raising) for a missing key, a timeout, or any API
    # failure, and None here means "defer to the heavy lane".
    answer = intelligence.complete(
        "Conversation so far:\n\n" + _context(rows) +
        "\n\n---\nNEWEST user message:\n" + body.strip(),
        purpose="fast_lane",
        max_tokens=400,
        system=_system(),
        timeout=TIMEOUT_SECS,
        # FOR the person who wrote the newest message.
        requester=requester,
        store=store,
    )
    if answer is None:
        log.info("fast lane skipped task=%s (no answer)", task_number)
        return None
    raw = answer.strip()
    # The small model imitates the big one's [TOOLS]/[SUMMARY]/[TITLE]
    # trailer. The fast path posts its answer to the store and mirrors it to
    # every channel WITHOUT _deliver_neo_reply, so nothing downstream strips
    # the tags (raw trailer in a Slack DM). Strip them
    # here; an answer that was ONLY a trailer strips to empty and defers.
    try:
        from . import turn_meta

        raw = turn_meta.extract(raw)[0]
    except Exception:  # noqa: BLE001 — stripping must never eat the answer
        pass
    if not raw or raw.upper().startswith("DEFER") or len(raw) > 1200:
        return None
    # STRUCTURAL BACKSTOP: the fast model can answer
    # "Make me a card" with "Got it — I'll stage the corrected draft"
    # and CLOSE the task — a promise with no worker behind
    # it. Prompts bend; this doesn't: any first-person work commitment in a
    # fast answer means it wasn't a fast question. DEFER to the heavy lane.
    # The alternation must NOT share one trailing \b: the "got it —" branch
    # ends on punctuation, where \b can never match (dash→space is nonword→
    # nonword), so "Got it — the clone fix is shipping now." slips
    # through. Each branch carries its own
    # boundary where one is possible.
    if re.search(
        r"\b(?:i'?ll\b|i will\b|let me\b|i'?m (?:now )?(?:on it|updating|"
        r"staging|working|checking|drafting|building|fixing|pulling|"
        r"preparing)\b|(?:got it|on it)\s*[—\-,:]|going to (?:update|stage|"
        r"draft|check|build|fix|send|create)\b)",
        raw, re.I,
    ):
        log.info("fast lane answer REJECTED (work commitment) task=%s", task_number)
        return None
    # Same idea for capability claims: a fast answer describing what
    # "I"/Neo can't do or access is Haiku talking about ITSELF — always
    # false-or-unknowable about Neo, and corrosive. DEFER.
    if re.search(
        r"\b(?:i\s+can'?t|i\s+cannot|i'?m\s+unable|i\s+don'?t\s+have\s+access|"
        r"no\s+access\s+to|can'?t\s+(?:access|fetch|retrieve|check|read)|"
        r"i\s+made\s+(?:it|that|things|promises)\s+up|i\s+apologize)\b",
        raw, re.I,
    ):
        log.info("fast lane answer REJECTED (capability claim) task=%s", task_number)
        return None
    # Insufficient-context punts: asked "are we off
    # Claude Code now?", the fast model answered "I don't have enough context
    # from the conversation … you'd need to check the live metrics or logs"
    # — a non-answer posted as THE answer, when the heavy lane had every
    # fact. An answer that says it cannot answer, or that tells the user to
    # go look something up themselves, is by definition not a fast answer:
    # the question needed facts beyond the thread text. DEFER.
    if re.search(
        r"(?:\b(?:do(?:es)?n'?t|isn'?t|is\s+not|not)\s+(?:have\s+)?enough\s+"
        r"(?:context|information|detail)"
        r"|\binsufficient\s+(?:context|information)\b"
        r"|\bno\s+information\s+(?:about|on)\b"
        r"|\bi\s+don'?t\s+know\b"
        r"|\b(?:can'?t|cannot|unable\s+to)\s+(?:tell|determine|answer|say)\b"
        r"|\byou(?:'?d|'?ll|\s+would|\s+will)?\s+need\s+to\s+"
        r"(?:check|verify|look|confirm|ask)\b"
        r"|\bconversation\s+(?:do(?:es)?n'?t|does\s+not)\s+"
        r"(?:show|contain|include|say|mention)\b)",
        raw, re.I,
    ):
        log.info(
            "fast lane answer REJECTED (insufficient-context punt) task=%s",
            task_number)
        return None
    log.info("fast lane ANSWERED task=%s (%d chars)", task_number, len(raw))
    return raw
