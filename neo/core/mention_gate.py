"""Mention-audience gate — is this message addressed to the @mentioned
human, not Neo? (owner decision.)

Example: someone types "@Jordan checking for any update" — plainly a note FOR
Jordan — and Neo would still run its full turn and reply, because
mention-detection has only ever been additive (notify, never gate). This
decides whether Neo should stay quiet on a message instead.

Same shape as ``approval_resolver`` (the G1 free-text-approval classifier):
one fast-tier, single-shot model call that sees ONLY the message text and
the names it was already conservatively matched to via
``notify_user.find_mentions`` — never the thread, never tool output. A
mixed-intent message ("`@Alex` can you also have Neo pull the latest
logs") must still get a reply, so the bar for silence is "addressed ONLY to
them" — anything short of that, including a model failure or genuine
ambiguity, defaults to Neo replying exactly as before this gate existed.
"""

from __future__ import annotations

import json
import logging

log = logging.getLogger(__name__)

_MAX_LEN = 500

_SYSTEM = (
    "You decide whether a chat message, which @mentions one or more other "
    "people, is addressed ONLY to those people -- meaning the AI assistant "
    "reading it (Neo) should stay silent and not reply -- or whether it is "
    "also, or instead, addressed to Neo, who should reply normally.\n"
    'Reply with strict JSON only: {"for_echo": true} or '
    '{"for_echo": false}.\n'
    "Rules:\n"
    "- true (Neo replies) UNLESS the message is clearly and only a note, "
    "question, or request directed at the mentioned person(s).\n"
    "- Any part of the message that also asks Neo to do something, asks a "
    "question only Neo could answer, or addresses Neo directly, is true.\n"
    "- If genuinely unsure, true."
)


def _system() -> str:
    from neo.core.branding import apply_brand
    return apply_brand(_SYSTEM)


def _default_complete(prompt: str, *, requester: str | None,
                      store=None) -> str | None:
    try:
        from neo.core import intelligence
    except Exception:  # noqa: BLE001 — no engine, no gate; default to replying
        return None
    return intelligence.complete(
        prompt, purpose="mention_gate", max_tokens=20,
        system=_system(), timeout=6.0, requester=requester, store=store,
    )


def addressed_to_mentioned_only(body: str, mentioned_names: list[str], *,
                                complete=None, requester: str | None = None,
                                store=None) -> bool:
    """True only if Neo should SKIP its turn on this message — i.e. the
    message is addressed to the already-matched @mentioned human(s), not
    Neo.

    Every failure mode (no names, empty/oversized body, model error,
    unparsable reply, or the model's own "unsure") returns False — Neo
    runs its ordinary turn, exactly as before this gate existed."""
    names = [n for n in (mentioned_names or []) if n]
    text = (body or "").strip()
    if not names or not text or len(text) > _MAX_LEN:
        return False
    prompt = f"Mentioned: {', '.join(names[:5])}\n\nMessage:\n{text}\n\nJSON:"
    # The call is FOR the person who posted the message (their seat first).
    call = complete or (lambda p: _default_complete(p, requester=requester,
                                                    store=store))
    try:
        raw = call(prompt)
    except Exception as exc:  # noqa: BLE001
        log.info("mention_gate: model call raised: %s", exc)
        return False
    if not raw:
        return False
    s, e = raw.find("{"), raw.rfind("}")
    if s < 0 or e <= s:
        return False
    try:
        data = json.loads(raw[s:e + 1])
    except (ValueError, TypeError):
        return False
    if data.get("for_echo") is False:
        log.info("mention_gate: message addressed to %s only, Neo staying "
                 "quiet", names)
        return True
    return False
