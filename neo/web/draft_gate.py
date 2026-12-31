"""Whether a draft card may go out now: who is asking, and has it gone already.

Every way to send a card ends in ``tasks._send_task_draft``: the web page, a
button in Slack, a typed yes, a planned send. The checks stand here, once, so
that none of those ways can be the one without them.
"""
from __future__ import annotations

import logging
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

log = logging.getLogger("neo.web.draft_gate")

#: Refusals that time does not heal: a planned send with one of these is off.
PERMANENT = ("draft_not_found", "not_armed", "not_card_audience",
             "member_removed", "guest_cannot_send", "not_allowed",
             "outcome_unknown")

#: How long a send waits for an edit of the same card to be stored.
EDIT_WAIT_SEC = 30.0

_FREE = threading.Condition()
_BUSY: dict[tuple[int, str], str] = {}          # "send" or "edit"
#: Cards that went out while the database could not note it, by their row: an
#: edit does not make it another card, a card Neo makes anew is one.
_WENT_OUT: set[tuple[int, str, str]] = set()


def _no(error: str, detail: str, status: int = 403) -> dict:
    return {"error": error, "detail": detail, "status": status}


def when(value: object) -> int | None:
    """A time as seconds since 1970, from a number (seconds or milliseconds)
    or an ISO text (UTC when it names no zone); None for anything else."""
    if value is None or isinstance(value, bool):
        return None
    try:
        try:
            n = float(value)  # type: ignore[arg-type]
        except ValueError:
            at = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            n = (at if at.tzinfo else at.replace(tzinfo=timezone.utc)).timestamp()
        return int(n / 1000 if abs(n) > 1e11 else n)
    except (ValueError, TypeError, OverflowError):
        return None


def removed(store: Any, email: str) -> bool:
    """Did an admin remove this person? Raises when that cannot be read, so
    that nothing is given up for good over a busy database."""
    from neo.core import org_config, removed_members
    from neo.web.flags import multi_user_enabled
    if not (email and multi_user_enabled()):
        return False
    base = getattr(store, "_base", store)
    return removed_members.refused(
        getattr(base, "db_path", None) or org_config._db_path(None), email)


def removed_slack(store: Any, slack_id: str, email: str) -> bool:
    """:func:`removed`, by Slack id: the address there may be another one now."""
    from neo.core import org_config, removed_members
    from neo.web.flags import multi_user_enabled
    if not multi_user_enabled():
        return False
    base = getattr(store, "_base", store)
    return removed_members.slack_refused(
        getattr(base, "db_path", None) or org_config._db_path(None), slack_id, email)


def refusal(store: Any, draft: dict, who: str) -> dict | None:
    """Why ``who`` may not send this card, or None."""
    from neo.web.flags import multi_user_enabled
    audience = str(draft.get("audience") or "").strip().lower()
    if audience and audience != who:
        return _no("not_card_audience", "This card was made for somebody else to send.")
    if not multi_user_enabled():
        return None
    try:
        if removed(store, who):
            return _no("member_removed", "This person is no longer a member here.")
        role = str((store.get_user(who) or {}).get("role") or "").strip().lower()
    except Exception:  # noqa: BLE001 - who cannot be looked up does not send
        log.exception("draft send: could not look up the sender")
        return _no("sender_unknown", "Neo could not check who is sending. Try again.", 503)
    if role == "guest":
        return _no("guest_cannot_send",
                   "You have guest access: you can read and reply in this thread, but "
                   "sending this out has to come from a member of this organization.")
    return None


@contextmanager
def _hold(task_number: int, draft_id: str, what: str) -> Iterator[bool]:
    key = (int(task_number), str(draft_id))
    with _FREE:
        # An edit is stored in a moment, so wait for it; never for a send.
        _FREE.wait_for(lambda: _BUSY.get(key) != "edit", EDIT_WAIT_SEC)
        free = key not in _BUSY
        if free:
            _BUSY[key] = what
    try:
        yield free
    finally:
        if free:
            with _FREE:
                _BUSY.pop(key, None)
                _FREE.notify_all()


def only_once(task_number: int, draft_id: str):
    """``with`` this around a send: False while the same card is being sent."""
    return _hold(task_number, draft_id, "send")


def editing(task_number: int, draft_id: str):
    """``with`` this around a change of the card: False while it is being
    sent. An edit writes the whole card back, and would undo its "sent"."""
    return _hold(task_number, draft_id, "edit")


def sending(task_number: int, draft_id: str) -> bool:
    with _FREE:
        return _BUSY.get((int(task_number), str(draft_id))) == "send"


def gone_out(task_number: int, draft_id: str, meta: dict, row: object) -> bool:
    return bool(meta.get("sent")) or (int(task_number), str(draft_id), str(row)) in _WENT_OUT


def remember(task_number: int, draft_id: str, row: object) -> None:
    """It went out and the card does not say so: do not send it again."""
    log.error("draft %s on task %s was sent, but its card could not be marked",
              draft_id, task_number)
    _WENT_OUT.add((int(task_number), str(draft_id), str(row)))
