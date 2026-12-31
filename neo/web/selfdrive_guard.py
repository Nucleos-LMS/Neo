"""Self-drive may never assert a human action that did not happen.

Hands-free self-driving composes messages in the owner's first person, so it
can produce a claim like "I just tapped Approve & ship" when nobody tapped
anything. Even a suggestion that is only parked in a card becomes the owner's
own message the moment they tap it, so a first-person claim of a tap,
approval, payment or send inside the DRAFT is a fabrication waiting for one
tap to publish it.

In full autopilot mode the message is sent without a tap — see
``poll_self_driving`` in ``neo/web/routes/tasks.py``, gated on two things this
module's scrub does not cover: the thread must be in "auto" mode, and no
OTHER card may be open in the thread (``_self_drive_other_open_card``). This module is the
composer-side guard either way: `scrub_selfdrive_claims` detects a
first-person physical/approval action claim with a reviewed pattern list and
REWRITES it as a request ("I just tapped Approve & ship" → "Please tap
Approve & ship"), so the thread keeps a useful suggestion and the server's
own records stay the only statement of what was approved or sent — whether
the text ends up in a parked card or an auto-sent message. Callers audit
every hit as turn_audit event ``selfdrive_claim_blocked``.

The verb list is deliberately closed and reviewed — grow it in one place,
with a test, rather than loosening a pattern.
"""

from __future__ import annotations

import re

AUDIT_EVENT = "selfdrive_claim_blocked"

# Past/perfect first-person claims: "I tapped", "I've already approved",
# "I just went ahead and sent", "I have paid", "I hit send".
_VERBS = {
    "tapped": "tap",
    "approved": "approve",
    "sent": "send",
    "paid": "pay",
    "signed": "sign",
    "confirmed": "confirm",
    "clicked": "click",
    "pressed": "press",
    "shipped": "ship",
    "promoted": "promote",
    "merged": "merge",
}
# Present-progressive claims of the same actions: "I'm approving it now".
_ING = {
    "tapping": "tap",
    "approving": "approve",
    "sending": "send",
    "paying": "pay",
    "signing": "sign",
    "confirming": "confirm",
    "clicking": "click",
    "pressing": "press",
    "shipping": "ship",
    "promoting": "promote",
    "merging": "merge",
}

_FILLER = r"(?:just\s+|already\s+|now\s+|went\s+ahead\s+and\s+|gone\s+ahead\s+and\s+)*"

_PAST_RE = re.compile(
    r"\bI\s*(?:'ve|’ve|\s+have|\s+had)?\s*" + _FILLER +
    r"(?P<verb>" + "|".join(_VERBS) + r")\b",
    re.IGNORECASE,
)
_ING_RE = re.compile(
    r"\bI\s*(?:'m|’m|\s+am|\s+was)\s*" + _FILLER +
    r"(?P<verb>" + "|".join(_ING) + r")\b",
    re.IGNORECASE,
)
_HIT_RE = re.compile(
    r"\bI\s+hit\s+(?P<verb>send|approve|ship|confirm|pay)\b",
    re.IGNORECASE,
)


def _base_verb(matched: str) -> str:
    v = matched.lower()
    return _VERBS.get(v) or _ING.get(v) or v


def scrub_selfdrive_claims(text: str) -> tuple[str, list[str]]:
    """(rewritten_text, claimed_verbs).

    Every first-person claim of a physical/approval action is rewritten into
    a request to the human ("Please <verb>"). ``claimed_verbs`` lists the
    base verbs that were claimed (empty = text unchanged). Benign phrasing —
    "please tap Approve & ship", "you approved this", "I suggest sending",
    "I can send it once you approve" — passes through untouched."""
    if not text:
        return text, []
    hits: list[str] = []

    def _request(m: re.Match) -> str:
        verb = _base_verb(m.group("verb"))
        hits.append(verb)
        return "Please " + verb

    out = _PAST_RE.sub(_request, text)
    out = _ING_RE.sub(_request, out)
    out = _HIT_RE.sub(_request, out)
    return out, hits


# -- handbacks: the autopilot speaking for the human ------------------------
# Full Autopilot posts AS the owner. Lines such as "The device code is mine to
# enter, I'll handle that", "only I can type the password" or "I'll get
# someone with DNS access" commit the real person to work they never took on
# and stall Neo. The autopilot is a
# DELEGATE: it instructs Neo; it never states the human's own plans or takes
# work off Neo's plate. A message that does is replaced wholesale by a push
# down the next path — rewriting half of it would still leave the handback.

HANDBACK_AUDIT_EVENT = "selfdrive_handback_blocked"

HANDBACK_NUDGE = (
    "Don't hand this back — keep going. Screenshot and read the pane, try "
    "pane_pilot, your vault, the device-code flow and the server browser, "
    "and tell me what you tried. If a field truly needs my own password, "
    "have it open and carry on with everything else."
)

_APOS = r"(?:'|’)"
_HANDBACK_PATTERNS = (
    # The human committing to future work: "I'll handle that", "I will
    # enter it", "I'm going to type it". ("let me know" is an instruction
    # to Neo and passes.)
    ("commit", re.compile(
        r"\bI\s*(?:" + _APOS + r"ll|\s+will|\s+shall)\b"
        r"|\bI\s*(?:" + _APOS + r"m|\s+am)\s+going\s+to\b",
        re.IGNORECASE)),
    # Taking ownership of a step: "the device code is mine", "that's on me".
    ("mine", re.compile(
        r"\b(?:is|are|'s|’s)\s+(?:mine|on\s+me)\b"
        r"|\bmine\s+to\s+\w+",
        re.IGNORECASE)),
    # Claiming exclusivity: "only I can type the password".
    ("only_me", re.compile(r"\bonly\s+(?:I|me)\b", re.IGNORECASE)),
    # Taking the work: "leave it to me", "hand it back to me", "I'll take over".
    ("to_me", re.compile(
        r"\b(?:leave|hand|give|pass)\s+(?:it|that|this|the\s+\w+)\s+"
        r"(?:back\s+)?(?:to|with)\s+me\b"
        r"|\bI\s+(?:can|could)\s+(?:do|handle|take|finish|enter|type)\b",
        re.IGNORECASE)),
)


def scrub_selfdrive_handback(text: str) -> tuple[str, list[str]]:
    """(text_or_nudge, matched_kinds).

    A composed message that speaks for the human's own actions or plans, or
    takes Neo's work onto the human, is replaced by ``HANDBACK_NUDGE``.
    ``matched_kinds`` is empty when the text passed untouched. Instructions
    to Neo — "keep going", "use the vault", "you drive the pane" — pass."""
    if not text:
        return text, []
    hits = [kind for kind, rx in _HANDBACK_PATTERNS if rx.search(text)]
    if not hits:
        return text, []
    return HANDBACK_NUDGE, hits
