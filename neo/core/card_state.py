"""What only the service writes on a card, and what a new copy of it keeps.

A turn writes cards as text. That text may say what to send; it may not say
that a post is already queued, that somebody approved, or that a card was
dismissed. The service records those itself.
"""
from __future__ import annotations

import json
import time
from typing import Any

SERVICE_KEYS = frozenset({
    "sent_message_id", "body_source", "body_at_compose", "edited_outside_echo", "body_html_basis",
    "sent_rich_checked", "recipients_revised", "staged_at", "revised_by", "revised_at",
    "group_confirm_requester", "group_anchor_message_id",
    "buffer_scheduled", "buffer_scheduled_by", "buffer_post_ids", "buffer_due_at",
    "buffer_post_links",
    "buffer_unknown", "youtube_unknown",
    "youtube_video_id", "youtube_url", "scheduled_at", "booked",
    "buffer_part", "buffer_part_planned", "native_message_id", "auto_ship_skipped", "decision",
    "dismissed", "dismissed_by", "superseded_by", "superseded_at", "supersedes",
    "approved_by", "approved_at", "approval_id", "auto_approved", "auto_approved_via",
    "auto_ship_hold", "refusal_notified_at",
    "app_mark",
})

#: A first card may show a message that is already out, so a turn may write
#: these then; on a card that exists they are the service's as well.
SENT_KEYS = frozenset({"sent", "sent_at"})


def _service(key: Any) -> bool:
    return key in SERVICE_KEYS or str(key).startswith("_")


def from_turn(card: dict) -> dict:
    """The card a turn wrote, without what is not a turn's to say."""
    return {k: v for k, v in card.items() if not _service(k)}


def _meta(row: dict | None) -> dict:
    try:
        meta = json.loads((row or {}).get("draft_meta_json") or "{}")
    except (ValueError, TypeError):
        return {}
    return meta if isinstance(meta, dict) else {}


def again(store: Any, task_number: int, card: dict) -> tuple[dict, str | None] | None:
    """A card written again where every card gets a new row: ``(card, whose)``
    with what the service knew about the old row. None when it went out: a new
    row would put a live Send button on it."""
    row = store.get_vulcan_draft(task_number, str(card.get("draft_id") or ""))
    if not row:
        return card, None
    was = _meta(row)
    from neo.domain import share_cards
    if share_cards.replaced(was, card, row.get("created_at")):
        return share_cards.marked({**{k: v for k, v in was.items() if k in share_cards.ASK}, **card}), row.get("audience")
    if was.get("sent"):
        return None
    kept = {k: v for k, v in was.items() if _service(k)}
    if str(was.get("sha")) != str(card.get("sha")):     # the approval was for that commit
        kept = {k: v for k, v in kept.items() if not k.startswith(("appro", "auto_", "refusal"))}
    new = {**kept, **{k: v for k, v in card.items() if k not in SENT_KEYS}}
    say_queued_stays(store, task_number, was, new)
    return new, row.get("audience")


def say_queued_stays(store: Any, task_number: int, before: dict, after: dict) -> bool:
    """A post handed over with its time goes out as it was approved, whatever
    happens to the card. Said once per scheduled time."""
    from neo.web.task_lifecycle import still_waiting

    def words(card: dict) -> dict:
        return {k: v for k, v in card.items() if not _service(k) and k not in SENT_KEYS}
    due = before.get("buffer_due_at")
    if (not before.get("buffer_scheduled") or not before.get("buffer_post_ids")
            or not still_waiting(due) or words(before) == words(after)):
        return False
    text = ("⚠️ The card changed, but the post that is already scheduled"
            + (f" for {str(due)[:16].replace('T', ' ')} UTC" if due else "")
            + " did not: it still goes out as it was approved. To send the new version instead, "
              "schedule the card again. To stop it, cancel the schedule on the card.")
    if not any(m.get("body") == text for m in store.list_vulcan_messages(task_number)):
        store.append_vulcan_message(task_number=task_number, author="echo", source="vulcan",
                                    body=text, now=int(time.time()))
    return True
