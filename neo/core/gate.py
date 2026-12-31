"""Shared sensitivity gate — the verdict→action decision, surface-agnostic.

The CLASSIFY + REDACT core already lives in ``sensitivity.py``. What was
duplicated (bot.py + teams.py, and missing entirely on web) is the orchestration
around it: owner/enabled short-circuit, fail-safe on error, and mapping the
verdict to an action. This module owns that decision ONCE; each surface performs
the delivery in its own idiom (post a refusal / hold + notify the owner / post
the possibly-redacted reply).

Behavior mirrors the honed bot.py flow exactly:
  * gate disabled OR requester is the data owner → post the reply as-is
  * else classify(request, reply):
      block     → action="block"  (caller refuses in-thread)
      ask_owner → action="hold"   (caller holds + notifies the owner)
      share     → action="post"   with PII-redacted reply
  * classify raises → fail safe to "hold" (ask_owner)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional


@dataclass
class GateOutcome:
    """What the caller should do with a drafted reply.

    action:
      "post"  → deliver ``reply`` (redacted when the verdict was 'share')
      "block" → refuse in-thread; ``reply`` is None
      "hold"  → hold + notify the owner; ``reply`` is the held (unredacted) draft
    """

    action: str
    reply: Optional[str]
    verdict: str = ""  # raw classifier verdict, for logging


def evaluate(
    *,
    request_text: str,
    reply: str,
    requester_is_owner: bool,
    requester_is_member: bool = False,
    enabled: bool = True,
    classify: Optional[Callable[..., str]] = None,
    redact: Optional[Callable[[str], str]] = None,
    requester: Optional[str] = None,
    store=None,
) -> GateOutcome:
    """Decide how a drafted reply should be delivered. Never raises — a
    classifier error fails safe to 'hold' (ask the owner)."""
    if not enabled or requester_is_owner:
        return GateOutcome("post", reply, verdict="owner_or_disabled")

    if classify is None:
        from neo.core.sensitivity import classify as _classify  # type: ignore

        # The screening call is FOR the requester whose reply is gated.
        def classify(request_text, reply, **kw):  # noqa: F811
            return _classify(request_text, reply, requester=requester,
                             store=store, **kw)
    if redact is None:
        from neo.core.sensitivity import redact_pii as redact  # type: ignore  # noqa: PLW0127

    # Trusted ORG MEMBER (in the users table) — a colleague, not an external
    # stranger. Don't block/hold ordinary internal answers ("I can't share that
    # here" to a teammate is a bug); post the reply, but still
    # PII-redact so raw personal identifiers don't leak into a shared channel.
    if requester_is_member:
        return GateOutcome("post", redact(reply), verdict="member")

    try:
        verdict = classify(request_text, reply, requester_is_owner=False)
    except Exception:  # noqa: BLE001 — fail safe, never let the gate crash a turn
        return GateOutcome("hold", reply, verdict="ask_owner")

    if verdict == "block":
        return GateOutcome("block", None, verdict="block")
    if verdict == "ask_owner":
        return GateOutcome("hold", reply, verdict="ask_owner")
    return GateOutcome("post", redact(reply), verdict="share")
