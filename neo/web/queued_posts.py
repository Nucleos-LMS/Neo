"""Social posts a removed member had scheduled are taken out of Buffer's queue.

Buffer, not Neo, publishes a scheduled post, so the check Neo makes when its
own planned sends come due never sees one. Each thread gets a note: called
off, or still queued because Buffer did not take it out.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Iterable

from neo.core import web_sessions
from neo.core.db_telemetry import connect

log = logging.getLogger(__name__)


def call_off(store: Any, emails: Iterable[str], *, by: str) -> int:
    """Take the queued posts of these addresses out of Buffer; how many cards.

    ``by`` is the admin who removed them. A card scheduled before Neo wrote
    down by whom counts as the thread owner's."""
    base = getattr(store, "_base", store)
    gone = {e.strip().lower() for e in emails}
    conn = connect(web_sessions._path(store), timeout=15)
    try:
        rows = conn.execute(
            "SELECT DISTINCT task_number, draft_id FROM vulcan_thread_messages "
            "WHERE draft_id IS NOT NULL AND (draft_meta_json LIKE '%\"buffer_scheduled\"%' "
            "OR draft_meta_json LIKE '%\"buffer_part_planned\"%')").fetchall()
    finally:
        conn.close()
    done = 0
    for tn, did in rows:
        try:
            done += _one(base, tn, did, gone, by)
        except Exception:  # noqa: BLE001 - the next card still gets its turn
            log.exception("scheduled post not called off task=%s draft=%s", tn, did)
    return done


def _one(base: Any, tn: int, did: str, gone: set[str], by: str) -> int:
    from neo.web import draft_gate
    from neo.web.routes import tasks
    with draft_gate.only_once(tn, did) as free:
        meta = tasks._card_meta(base.get_vulcan_draft(tn, did) or {})
        who = str(meta.get("buffer_scheduled_by")
                  or (base.get_task(tn) or {}).get("owner_email") or "")
        if (who.strip().lower() not in gone or meta.get("sent")
                or not (meta.get("buffer_scheduled") or meta.get("buffer_part_planned"))
                or tasks._time_passed(meta.get("buffer_due_at"))):
            return 0
        kept = not free or tasks._take_planned_off(base, tn, did, meta, by)
    base.append_vulcan_message(
        task_number=tn, author="echo", source="vulcan", now=int(time.time()),
        body=("⚠️ The person who scheduled this post is no longer a member, and "
              "Buffer did not take it out of its queue. It will still go out: "
              "delete it in Buffer, or cancel it on the card.") if kept else
             ("⚠️ The scheduled post was called off: the person who scheduled it "
              "is no longer a member. The draft is still here: somebody else can "
              "post or schedule it."))
    return 0 if kept else 1
