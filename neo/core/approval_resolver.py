"""Free-text approval of a pending draft card — G1's narrow bridge.

A draft card's Send is HOST-ARMED: the dispatch path
(``neo.web.routes.tasks._send_task_draft``) refuses anything without a
host-verified human identity. But humans also TYPE the approval — "yes send
it", "go ahead" — and the full model turn must never be what acts on that
text: its context carries tool output, so a prompt injection anywhere in
what it read can phrase an "approval". A model must never be able to
supply the approval itself.

This resolver is the bridge between those two facts, built to be too narrow
to abuse:

- SINGLE-SHOT, SMALL MODEL. One fast-tier call per candidate message, no
  tools, no conversation.
- SEES ALMOST NOTHING. Its entire context is the human's message text and a
  one-line label per pending card (type, recipient, subject). Never the
  thread, never tool output, never the draft bodies.
- CAN DO ALMOST NOTHING. Its only possible output is one of the pending
  draft_ids, or nothing. A revision, a condition, a question, ambiguity
  between cards, a parse failure, a model failure — all resolve to nothing,
  and the message flows to the normal full-model turn exactly as before.
- NEVER SENDS. On a selection the HOST dispatches through the same
  ``_send_task_draft`` path as the card's Send button, attributed to the
  session-authenticated author of the message. The resolver's answer is an
  index into what the human already saw, nothing more.
"""

from __future__ import annotations

import json
import logging
import re
import unicodedata

log = logging.getLogger(__name__)

# Exactly the card types _send_task_draft has a real dispatch branch for.
# imessage is deliberately absent: it has no branch there (the Mac bridge
# owns it), so "approving" one would fall through to a false "✅ Sent".
APPROVABLE_TYPES = frozenset({
    "email", "email_reply", "slack", "teams", "buffer", "youtube",
    "calendar", "meeting", "invite", "event",
})

# Cheap prefilter so the model only runs on messages that could plausibly be
# an approval. A miss is safe: the message just takes the normal full-turn
# path, which re-emits the card and asks for the tap.
_APPROVALISH_RE = re.compile(
    r"\b(send|yes|yep|yeah|approve[sd]?|go ahead|ship( it)?|fire|post|"
    r"publish|confirm(ed)?|looks? good|lgtm|do it|good to go|sounds good)\b",
    re.I,
)
_MAX_APPROVAL_LEN = 200
# A no, a "wait" or a question is never an approval, whatever the model would say.
_NOT_NOW_RE = re.compile(
    r"\?|\b(don'?t|do not|not|never|no (send|sending|post|posting)|wait|hold (on|off|it)|stop|cancel|"
    r"can'?t|cannot|shouldn'?t|won'?t|unless|until|before|after|later)\b", re.I)

_SYSTEM = (
    "You decide whether a chat message is an UNCONDITIONAL approval to send "
    "exactly one of the listed pending drafts. Reply with strict JSON only: "
    '{"draft_id": "<an id from the list>"} or {"draft_id": null}.\n'
    "Rules:\n"
    "- null unless the message plainly means 'send it as-is', with no "
    "changes, conditions, scheduling, or questions.\n"
    "- Any requested edit ('send it but…', 'change X then send') is null — "
    "the full assistant handles revisions.\n"
    "- If more than one draft could be meant and the message does not single "
    "one out, null.\n"
    "- Approving words about anything OTHER than these drafts is null.\n"
    "- Never invent an id. Only ids from the list, or null."
)


def looks_approvalish(text: str | None) -> bool:
    """Cheap gate before any model call. Short + approval-flavored only."""
    t = (text or "").strip()
    if not t or len(t) > _MAX_APPROVAL_LEN or _NOT_NOW_RE.search(t.replace("\u2019", "'")):
        return False
    return bool(_APPROVALISH_RE.search(t)) or "👍" in t or "✅" in t


def _one_line(value, most: int) -> str:
    """A turn writes the card, and this goes into the question the small model
    answers: no line of its own, no hidden characters, no room for a speech."""
    text = "".join(" " if unicodedata.category(ch)[0] in "CZ" else ch for ch in str(value or ""))
    text = " ".join(text.split())
    return text if len(text) <= most else text[:most - 1] + "…"


def _label(meta: dict, dtype: str) -> str:
    """One line a small model can tell cards apart by — never the body."""
    def _joined(v) -> str:
        return _one_line(", ".join(str(x) for x in v[:4]) if isinstance(v, (list, tuple)) else v, 120)

    if dtype in ("email", "email_reply"):
        to = _joined(meta.get("to"))
        subj = _one_line(meta.get("subject"), 80)
        return f"email to {to or '?'}" + (f" — {subj}" if subj else "")
    if dtype == "slack":
        return f"Slack message to {_joined(meta.get('to') or meta.get('recipient')) or '?'}"
    if dtype == "teams":
        return f"Teams post in {_one_line(meta.get('channel'), 60) or '?'}"
    if dtype == "buffer":
        return "social post (publishes live)"
    if dtype == "youtube":
        return "YouTube upload (publishes live)"
    att = meta.get("attendees") or meta.get("to") or []
    n = len(att) if isinstance(att, list) else 1
    title = _one_line(meta.get("title") or meta.get("subject"), 60)
    return (f"calendar invite, {n} attendee{'s' if n != 1 else ''}"
            + (f" — {title}" if title else ""))


def pending_cards(rows: list[dict]) -> list[dict]:
    """The approvable, still-unsent cards in a thread's rows.

    Newest row per draft_id wins (a re-issued card supersedes prior ones,
    same rule as Store.get_vulcan_draft). Sent, discarded, and non-
    dispatchable types are out.
    """
    newest: dict[str, dict] = {}
    for m in rows or []:
        if (m.get("kind") or "") != "draft":
            continue
        did = (m.get("draft_id") or "").strip()
        if did:
            newest[did] = m
    out: list[dict] = []
    for did, m in newest.items():
        try:
            meta = json.loads(m.get("draft_meta_json") or "{}")
        except (ValueError, TypeError):
            continue
        dtype = (meta.get("type") or "email").lower()
        if dtype not in APPROVABLE_TYPES:
            continue
        if meta.get("sent") or meta.get("sent_at") or meta.get("discarded"):
            continue
        out.append({"draft_id": did, "type": dtype, "label": _label(meta, dtype)})
    return out


def _default_complete(prompt: str, *, requester: str | None,
                      store=None) -> str | None:
    try:
        from neo.core import intelligence
    except Exception:  # noqa: BLE001 — no engine, no resolution
        return None
    return intelligence.complete(
        prompt, purpose="approval_resolver", max_tokens=100,
        system=_SYSTEM, timeout=8.0, requester=requester, store=store,
    )


def resolve(body: str, cards: list[dict], *, complete=None,
            requester: str | None = None, store=None) -> str | None:
    """The pending draft_id this message unconditionally approves, or None.

    Every failure mode is None — the caller then runs the normal full-model
    turn, which is exactly what happened before this resolver existed.
    """
    if not cards or not looks_approvalish(body):
        return None
    lines = "\n".join(
        f'- draft_id "{c["draft_id"]}": {c["label"]}' for c in cards[:8]
    )
    prompt = (
        f"Pending drafts:\n{lines}\n\n"
        f"Message from the requester:\n{(body or '').strip()[:_MAX_APPROVAL_LEN]}\n\n"
        "JSON:"
    )
    # The call is FOR the human who typed the approval (their seat first).
    call = complete or (lambda p: _default_complete(p, requester=requester,
                                                    store=store))
    try:
        raw = call(prompt)
    except Exception as exc:  # noqa: BLE001
        log.warning("approval_resolver: model call raised: %s", exc)
        return None
    if not raw:
        return None
    text = raw.strip()
    s, e = text.find("{"), text.rfind("}")
    if s < 0 or e <= s:
        return None
    try:
        data = json.loads(text[s:e + 1])
    except (ValueError, TypeError):
        return None
    did = data.get("draft_id")
    # The id must be one the human was actually shown — a hallucinated or
    # truncated id selects nothing. This is the whole containment story.
    if isinstance(did, str) and did in {c["draft_id"] for c in cards}:
        log.info("approval_resolver: resolved %r -> draft %s", body[:60], did)
        return did
    return None
