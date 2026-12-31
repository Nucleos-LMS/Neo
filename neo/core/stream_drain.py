"""THE stream-drain policy — one implementation for every Neo surface.

Every path that drains a Claude stream (the web session pump in
``neo/web/neo_session.py``, the runner's CLI drain, and the runner's SDK
drain in ``neo/core/runner.py``) must decide the same three things:

  1. What is the reply? ALL text blocks, in order. Never the terminal
     ``result`` field alone — it echoes only the LAST assistant message, and
     preferring it ate replies three separate ways (trailer split,
     a trailer-only result, a short closer after a tool call).
  2. Which blocks may stream out mid-turn as their own messages
     (multi-message turns)? Plain text only — blocks carrying card or meta
     markers need the full delivery pipeline and are HELD for the end.
  3. What does the end-of-turn delivery receive? Only what wasn't already
     streamed; the ``result`` field is a fallback for streams that produced
     no text blocks at all.

Before this module the three sites re-implemented that policy separately and
every regression had to be found — and fixed — three times (owner decision,
"Shouldn't it be all one engine?"). Fix policy bugs HERE, once.
The incident table-tests live in tests/test_stream_drain.py.
"""
from __future__ import annotations

from neo.core.legacy_names import LEGACY_PRIMARY_AUTHOR
import logging
from typing import Callable, Optional

log = logging.getLogger("stream_drain")

import re as _re

# Text the user must NEVER see — internal machinery / self-narration that the
# model emits as plain text. Two uses: the compaction preamble is stripped
# from EVERY delivery (final + beats); the monologue patterns drop a BEAT
# (a mid-turn message) but never the final answer (owner decision — beats
# were posting 'the user is asking me to…', 'Updating NOTES.md…' as chat).
_COMPACTION_RE = _re.compile(
    r"This session is being continued from a previous conversation that ran "
    r"out of context.*?(?:\n\n|\Z)", _re.I | _re.S,
)
_MONOLOGUE_BEAT = _re.compile(
    r"^\s*(?:"
    rf"(?:{_re.escape(LEGACY_PRIMARY_AUTHOR)}|the user|the owner)(?:'s|\s+is|\s+was|\s+wants|\s+asked|\s+needs)"
    r"|updating\s+notes\.md"
    r"|(?:writing|saving|updating)\s+(?:to\s+)?(?:notes|the\s+workspace)"
    r"|let me\s+(?:update|write|save)\s+notes"
    r")", _re.I,
)


def strip_compaction(text: str) -> str:
    """Remove the SDK's continuation/compaction preamble from any delivery."""
    return _COMPACTION_RE.sub("", text or "").strip()


def is_internal_beat(text: str) -> bool:
    """True → this mid-turn text block is internal monologue / bookkeeping and
    must NOT post as its own chat message. High-precision: only drops clear
    self-narration and workspace bookkeeping, never genuine status/answers."""
    t = strip_compaction(text)
    if not t:
        return True  # was pure compaction preamble
    return bool(_MONOLOGUE_BEAT.match(t))


# BODY HYGIENE for outbound EMAIL (owner decision):
# the brain sometimes leads its final text with work narration ("the user wants
# the message re-sent… let me quickly verify…", "Verified: task
# #12 exists…") and that leaked verbatim into email bodies. These SOFT
# head patterns are first-person work narration — stripped from the HEAD of
# an email reply only when a real (non-internal) paragraph follows, so a
# genuine answer like "I'll check with Riley and get back to you." alone is
# never eaten. Third-person monologue (is_internal_beat) is stripped
# unconditionally — it is never a reply to the correspondent.
_NARRATION_HEAD_SOFT = _re.compile(
    r"^\s*(?:"
    r"verified:"
    r"|let me\s+(?:quickly\s+)?(?:verify|check|confirm|look|pull|re-?send|update|draft|compose|make\s+sure)"
    r"|i(?:'ll|\s+will|\s+need\s+to|\s+should)\s+(?:quickly\s+)?(?:verify|check|confirm|look\s+(?:up|into))"
    r"|(?:checking|verifying|confirming|looking\s+(?:up|into))\b"
    r")", _re.I,
)


def strip_leading_narration(text: str) -> str:
    """Strip internal-narration paragraphs from the HEAD of a reply that is
    about to become an EMAIL body, until the first non-internal paragraph.

    Per-paragraph, head only — nothing after the first real paragraph is
    touched, so a reply that starts with a normal greeting or answer passes
    through unchanged. Returns "" when the whole text is monologue (callers
    treat that as "nothing safe to send")."""
    t = strip_compaction(text or "")
    if not t:
        return ""
    paras = _re.split(r"\n\s*\n", t)

    def _hard(p: str) -> bool:
        return is_internal_beat(p)

    def _soft(p: str) -> bool:
        return bool(_NARRATION_HEAD_SOFT.match(p.strip()))

    i = 0
    while i < len(paras):
        p = paras[i]
        if _hard(p):
            i += 1
            continue
        if _soft(p) and any(
            not (_hard(q) or _soft(q)) for q in paras[i + 1:]
        ):
            i += 1
            continue
        break
    return "\n\n".join(paras[i:]).strip()

# Blocks carrying these need card-row creation / meta application by the full
# delivery pipeline — they are never streamed out as standalone messages.
HOLD_MARKERS = (
    "[DRAFT_CARD", "[SECRET_CARD", "[CONNECT_CARD",
    "[SUMMARY:", "[TITLE:", "[TOOLS:", "[TOOL_CALL", "[BLOCKED:",
)


class TurnAccumulator:
    """Collects one turn's assistant text blocks and applies the policy above.

    ``on_partial`` (optional): called with each plain text block the moment it
    arrives — the multi-message-turns hook. A callback failure holds the block
    for the final delivery instead (nothing is ever lost). ``is_interrupted``
    (optional): streaming stops the moment it returns True (superseded turns
    must not keep posting).
    """

    def __init__(
        self,
        *,
        on_partial: Optional[Callable[[str], None]] = None,
        is_interrupted: Optional[Callable[[], bool]] = None,
        retain_streamed: bool = False,
    ) -> None:
        self.parts: list[str] = []   # every text block, in order
        self.held: list[str] = []    # blocks NOT streamed out
        self.partials_posted = 0
        self._on_partial = on_partial
        self._is_interrupted = is_interrupted or (lambda: False)
        # TEE mode (voice): stream beats out AND keep them in the final —
        # downstream flows (callback parking, completion posts) need the
        # whole answer, the beats are a live preview, not the delivery.
        self._retain_streamed = retain_streamed

    def add_text(self, text: str) -> None:
        if not isinstance(text, str) or not text.strip():
            return
        self.parts.append(text)
        streamed = False
        if (
            self._on_partial is not None
            and not self._is_interrupted()
            and not any(m in text for m in HOLD_MARKERS)
        ):
            try:
                self._on_partial(text)
                self.partials_posted += 1
                streamed = True
            except Exception as e:  # noqa: BLE001 — hold the block instead
                log.warning("partial delivery failed (%s) — holding block", e)
        if not streamed or self._retain_streamed:
            self.held.append(text)

    @property
    def last_text(self) -> str:
        return self.parts[-1] if self.parts else ""

    def full_text(self) -> str:
        """Everything the model wrote this turn (audit/mirror use)."""
        return "\n\n".join(self.parts).strip()

    def finalize(self, result_field: str = "") -> str:
        """What the end-of-turn delivery receives: the held blocks joined —
        or, ONLY when the stream produced no text blocks at all, the terminal
        ``result`` field as a last resort. The compaction preamble is stripped
        from EITHER so the SDK's 'session continued…' machinery never lands in
        the chat (owner decision)."""
        out = "\n\n".join(self.held).strip() if self.parts else (result_field or "").strip()
        return strip_compaction(out)
