"""D2/S4 — Neo's approval cards, rendered in Slack (Block Kit).

What a card SAYS — title, body, its one primary action, the link into the
web app — is the unified card view (``neo/core/card_view.py``), the same for
every surface. This module is only how Slack SHOWS it: mrkdwn marks, Block
Kit sections/actions/context, the ``echo_card_send`` action id Bolt matches,
and the settled (button-less) card after a human acted.

Pure: no Slack calls, no store, no identity. Who may tap, and what the tap
does, is decided HOST-side (``/internal/slack/card-action`` →
``_send_task_draft``, the exact path and arming rule the web Send uses).
"""
from __future__ import annotations

import re
from typing import Any, Optional

from neo.core import card_view
from neo.core.card_view import action_value, parse_action_value  # noqa: F401

SLUG = "slack"

#: Bolt matches the handler on this exact action_id.
SEND_ACTION_ID = "echo_card_send"

#: Slack truncates a section at 3000 chars; keep the preview well inside it.
PREVIEW_CHARS = card_view.PREVIEW_CHARS

#: Slack mrkdwn: *bold*, `code`, :emoji:.
MRKDWN = card_view.Markup(
    bold=lambda s: f"*{s}*",
    code=lambda s: f"`{s}`",
    done=":white_check_mark:",
)


#: Characters nobody sees, or that turn the text around: shown as a mark, so the
#: text on the card reads as it is. (The two joiners stay: emoji need them.)
_HIDDEN = re.compile("[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u061c\u180e\u200b\u200e\u200f"
                     "\u2028-\u202e\u2060-\u206f\ufeff\U000e0000-\U000e007f]")


def escape(text: str) -> str:
    """Slack's control-character escaping: card text is DATA, never markup.

    A card body is model/user-supplied. Unescaped, ``<!channel>`` pinged the
    room the card was posted in and ``<https://evil|the login page>`` hid the
    real link behind a label. Escaping only ``& < >`` makes
    every such token inert text while ``*bold*``/`` `code` `` marks the card
    view adds keep rendering. Render-only: the SENT message is still the
    literal text the human approved."""
    return (_HIDDEN.sub("\ufffd", str(text or "")).replace("&", "&amp;")
            .replace("<", "&lt;").replace(">", "&gt;"))


#: Slack rejects a section whose text is over 3000 chars.
SECTION_MAX = 3000


def escape_fit(text: str, limit: int = SECTION_MAX - 100) -> str:
    """:func:`escape`, trimmed so the ESCAPED text fits ``limit`` (escaping
    can grow ``&`` five-fold — a section Slack rejects is a card that never
    posts)."""
    raw = str(text or "")
    out = escape(raw)
    if len(out) > limit:
        # Longer only through escaping: still say that it is cut.
        note = "\n" + escape(card_view.cut_note(len(raw)))
        limit = max(0, limit - len(note))
    else:
        note = ""
    while len(out) > limit and raw:
        raw = raw[: max(0, len(raw) - max(1, (len(out) - limit) // 5))]
        out = escape(raw.rstrip()) + "…"
    return out + note


def _title_for(kind: str, meta: dict) -> str:
    return card_view.card_type(card_view.type_for(kind, meta or {})).title(meta or {})


def blocks_for(
    *, kind: str, meta: dict, task_number: int, draft_id: str,
    app_base_url: str = "", sent: bool = False, note: str = "", mark: str = "",
) -> Optional[dict]:
    """Block Kit for ONE card, or None when there is nothing to render.

    Returns ``{"text": <notification fallback>, "blocks": [...]}`` — ``text``
    is what Slack shows in the sidebar, a notification, and anywhere blocks
    cannot render. ``sent`` renders the settled card WITHOUT its button.
    ``mark`` names the stored card this is drawn from; the tap carries it back.
    """
    view = card_view.view(
        kind=kind, meta=meta, task_number=task_number, draft_id=draft_id,
        app_base_url=app_base_url, sent=sent, markup=MRKDWN, mark=mark,
    )
    if view is None:
        return None
    title, body = escape_fit(view["title"], 2000), escape_fit(view["body"])
    away = view.get("elsewhere") or ""
    if view["primary"] and (title, body) != (escape(view["title"]), escape(view["body"])):
        away, view = card_view.CUT, {**view, "primary": None}
    blocks: list[dict[str, Any]] = [
        {"type": "section",
         "text": {"type": "mrkdwn", "text": f"*{title}*"}},
    ]
    if body:
        blocks.append({"type": "section",
                       "text": {"type": "mrkdwn", "text": body}})

    elements: list[dict[str, Any]] = []
    if view["primary"]:
        elements.append({
            "type": "button",
            "action_id": SEND_ACTION_ID,
            "style": "primary",
            "text": {"type": "plain_text", "text": view["primary"]["label"]},
            "value": view["primary"]["value"],
        })
    if view["link"]:
        elements.append({
            "type": "button",
            "action_id": "echo_card_open",     # URL buttons still need an id
            "text": {"type": "plain_text", "text": view["link"]["label"]},
            "url": view["link"]["url"],
        })
    if elements:
        blocks.append({"type": "actions", "elements": elements})
    if away and not note:
        note = f"{away} Open it in the app to read all of it and send it."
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
