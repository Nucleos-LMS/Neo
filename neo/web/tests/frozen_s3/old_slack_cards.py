# FROZEN by Slack S3: the pre-split module, verbatim from the
# deploy before it (the gate's lazy door import is re-pointed at the frozen door, and
# module paths follow the current layout). The parity tests run old vs new;
# never edit this to make one pass.
"""D2/S4 — Neo's approval cards, rendered in Slack.

A card is how Neo asks a human to act: a draft it wrote, a connection that
needs reconnecting, a credential it needs. The web app has rendered them;
the Slack path WROTE the same rows and never rendered one. A Slack
user was told "I've drafted that — approve it" and had nowhere to tap, so
approval on Slack stayed an emoji on a DM, polled by a thread that blocked for
up to 60 seconds.

This module turns a card's stored ``draft_meta_json`` into Block Kit. It is
pure: no Slack calls, no store, no identity — it builds blocks and encodes the
button's payload. Who may tap, and what the tap does, is decided HOST-side when
the action arrives (``/internal/slack/card-action`` → ``_send_task_draft``,
the exact path and arming rule the web Send button uses). Nothing the model
emits reaches that decision; the model only produces the card's contents.

ONE primary action per card, by type:

  * ``draft``  → **Send** (the dispatch the web Send performs)
  * ``selfmod``→ **Approve & ship** (same dispatch, different word: this one
    merges and restarts Neo, and the super admin asked for the card)
  * ``connect``/``secret`` → a LINK to the web app, never an in-Slack action.
    A credential typed into a Slack message is a credential in Slack's
    search index forever (the vault exists for exactly this reason), and an
    OAuth dance needs a browser.
"""
from __future__ import annotations

import json
from typing import Any, Optional
from neo.core.branding import assistant_name as _brand

#: Bolt matches the handler on this exact action_id.
SEND_ACTION_ID = "echo_card_send"

#: Slack truncates a section at 3000 chars; keep the preview well inside it.
PREVIEW_CHARS = 600


def _trim(text: str, limit: int = PREVIEW_CHARS) -> str:
    t = (text or "").strip()
    return t if len(t) <= limit else t[: limit - 1].rstrip() + "…"


def action_value(task_number: int, draft_id: str) -> str:
    """The button's payload: which card, on which task. Slack caps this at
    2000 chars; a task number and a draft id are never near that."""
    return json.dumps({"t": int(task_number), "d": str(draft_id)},
                      separators=(",", ":"))


def parse_action_value(raw: str) -> Optional[dict]:
    """Decode a tapped button's payload, or None if it is not ours. The value
    is round-tripped through Slack, so it is treated as untrusted input: shape
    is checked here, and AUTHORITY is checked host-side (the tapping user's
    identity, never anything in this payload)."""
    try:
        d = json.loads(raw or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(d, dict):
        return None
    try:
        tn = int(d.get("t"))
    except (TypeError, ValueError):
        return None
    did = str(d.get("d") or "").strip()
    if not (tn > 0 and did):
        return None
    return {"task_number": tn, "draft_id": did}


def _title_for(kind: str, meta: dict) -> str:
    dtype = str(meta.get("type") or "").lower()
    if kind == "connect":
        return f"🔌 Reconnect {meta.get('display_name') or meta.get('slug') or 'a connection'}"
    if kind == "secret":
        return f"🔑 {meta.get('title') or meta.get('label') or 'Credential needed'}"
    if dtype == "selfmod":
        return f"🛠 {meta.get('title') or meta.get('branch') or _brand() + ' self-fix'}"
    if dtype == "schedule":
        return f"📅 Proposed times: {meta.get('title') or 'Meeting'}"
    if dtype in ("email", "reply", "draft") or meta.get("subject"):
        return f"✉️ {meta.get('subject') or 'Draft ready'}"
    if dtype:
        return f"📋 {dtype.title()} draft ready"
    return "📋 Draft ready"


def _body_for(kind: str, meta: dict) -> str:
    if kind == "connect":
        return _trim(meta.get("reason") or "This connection needs re-authorizing.")
    if kind == "secret":
        return _trim(meta.get("prompt") or meta.get("reason")
                     or "Enter this credential in the vault — never in chat.")
    dtype = str(meta.get("type") or "").lower()
    if dtype == "selfmod":
        bits = [b for b in (
            f"branch `{meta['branch']}`" if meta.get("branch") else "",
            f"{meta['commit_count']} commit(s)" if meta.get("commit_count") else "",
        ) if b]
        return _trim(" · ".join(bits) or "Ready to promote.")
    if dtype == "schedule":
        return _schedule_body(meta)
    to = meta.get("to") or meta.get("recipients")
    if isinstance(to, (list, tuple)):
        to = ", ".join(str(x) for x in to)
    head = f"*To:* {to}\n" if to else ""
    return _trim(head + str(meta.get("body") or meta.get("preview") or ""))


def _slot_label(slot: dict) -> str:
    """'Wed Nov 25, 10:00–10:30 AM' from a schedule slot's local ISO pair.
    The slot is already the requester's local wall clock (cards/email.md
    rule 5), so no zone math — just formatting. Unparseable → raw text."""
    from datetime import datetime

    def _p(v):
        try:
            return datetime.fromisoformat(str(v or "").strip())
        except ValueError:
            return None

    a, b = _p((slot or {}).get("start")), _p((slot or {}).get("end"))
    if a is None:
        return str((slot or {}).get("start") or "?")

    def _t(d):
        return d.strftime("%I:%M").lstrip("0")

    day = a.strftime("%a %b ") + str(a.day)
    if b is None:
        return f"{day}, {_t(a)} {a.strftime('%p')}"
    if a.strftime("%p") == b.strftime("%p"):
        return f"{day}, {_t(a)}–{_t(b)} {b.strftime('%p')}"
    return f"{day}, {_t(a)} {a.strftime('%p')}–{_t(b)} {b.strftime('%p')}"


def _schedule_body(meta: dict) -> str:
    """What a schedule card proposes, readable in Slack: who and when.
    This card was once rendered as a bare title with an empty
    body — the human could see neither the attendees nor the slots."""
    lines: list[str] = []
    att = [str(a) for a in (meta.get("attendees") or []) if a]
    if att:
        lines.append("*Attendees:* " + ", ".join(att))
    slots = [s for s in (meta.get("slots") or []) if isinstance(s, dict)]
    for i, slot in enumerate(slots, 1):
        lines.append(f"{i}. {_slot_label(slot)}")
    booked = meta.get("booked") or {}
    if isinstance(booked, dict) and booked.get("start"):
        lines.append(f":white_check_mark: Booked {_slot_label(booked)}")
    return _trim("\n".join(lines))


def _button_label(kind: str, meta: dict) -> Optional[str]:
    if kind != "draft":
        return None
    if str(meta.get("type") or "").lower() == "schedule":
        # Booking a slot needs a slot PICK, which the one-button Send cannot
        # carry, and draft_send has no schedule branch — so a Send here could
        # only ever fail ("Sending 'schedule' drafts … isn't supported yet").
        # The card shows the slots; "Open in Neo" books one.
        return None
    if str(meta.get("type") or "").lower() == "selfmod":
        return "Approve & ship"
    return "Send"


def blocks_for(
    *, kind: str, meta: dict, task_number: int, draft_id: str,
    app_base_url: str = "", sent: bool = False, note: str = "",
) -> Optional[dict]:
    """Block Kit for ONE card, or None when there is nothing to render.

    Returns ``{"text": <notification fallback>, "blocks": [...]}``. ``text``
    matters: it is what Slack shows in the sidebar, in a notification, and
    anywhere blocks cannot render.

    ``sent`` renders the settled card WITHOUT its button — the same row after
    a human acted. A live Send button on something already sent is how a
    double-send happens.
    """
    kind = (kind or "").strip().lower()
    if kind not in ("draft", "connect", "secret"):
        return None
    meta = meta or {}
    title = _title_for(kind, meta)
    body = _body_for(kind, meta)
    blocks: list[dict[str, Any]] = [
        {"type": "section",
         "text": {"type": "mrkdwn", "text": f"*{title}*"}},
    ]
    if body:
        blocks.append({"type": "section",
                       "text": {"type": "mrkdwn", "text": body}})

    elements: list[dict[str, Any]] = []
    label = _button_label(kind, meta)
    if label and not sent and not meta.get("sent"):
        elements.append({
            "type": "button",
            "action_id": SEND_ACTION_ID,
            "style": "primary",
            "text": {"type": "plain_text", "text": label},
            "value": action_value(task_number, draft_id),
        })
    base = (app_base_url or "").rstrip("/")
    if base:
        # Everything a card can need that Slack is the wrong place for —
        # editing the draft, an OAuth round trip, typing a secret — lives one
        # tap away in the app, on the same task.
        url = f"{base}/app/tasks/{task_number}"
        if kind == "connect" and meta.get("start_route"):
            url = f"{base}{meta['start_route']}"
        elements.append({
            "type": "button",
            "action_id": "echo_card_open",     # URL buttons still need an id
            "text": {"type": "plain_text",
                     "text": "Reconnect" if kind == "connect"
                     else ("Open vault" if kind == "secret"
                           else ("Pick a time in " + _brand()
                                 if str(meta.get("type") or "").lower() == "schedule"
                                 else f"Open in {_brand()}"))},
            "url": url,
        })
    if elements:
        blocks.append({"type": "actions", "elements": elements})
    if note:
        blocks.append({"type": "context",
                       "elements": [{"type": "mrkdwn", "text": note}]})
    return {"text": title, "blocks": blocks}


def settled_blocks(*, original: dict | None, note: str) -> dict:
    """The card after a human acted: same body, no button, a context line
    saying who did what. Falls back to a bare note if the original blocks are
    unavailable (a card posted by an older build)."""
    blocks = [b for b in ((original or {}).get("blocks") or [])
              if b.get("type") != "actions"]
    blocks.append({"type": "context",
                   "elements": [{"type": "mrkdwn", "text": note}]})
    return {"text": (original or {}).get("text") or note, "blocks": blocks}
