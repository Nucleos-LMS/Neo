"""Never make the person say "continue".

A turn that hits the limit resumes by itself. Turns that hit the 60s foreground
limit, died mid-turn, or were tombstoned by the reaper used to end with
"Say continue and I'll run the rest as a background job", which left the
person to type it.

This module turns every one of those endings into an automatic WAKE on the
task, through the existing continuation machinery
(:mod:`neo.core.continuations`): same composer dispatch as a fired
reminder. There is no count limit. The one stop is a stuck loop: when
PAUSE_AFTER pickups in a row since the last human message achieved nothing
(no thread row beyond status notes and progress bars), automatic pickups
pause, the requester is told once, and a person's reply resumes them. The
visible reply carries one line ("picking this up automatically"); only when
paused, or a wake could not be registered at all, does the reply say so
plainly.

Also: :func:`asks_to_continue` / :func:`strip_continue_ask` catch the
model's OWN closing "say continue" / "want me to continue?" so that ask
triggers the same wake instead of waiting on a human.

FAIL OPEN: nothing here raises into a turn.
"""
from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Iterable, Optional

from neo.core import paths

log = logging.getLogger("auto_continue")

MARK = "[auto-continue]"
DEADLINE_SECS = 60  # continuations.MIN_DEADLINE_SECS; the sweep is ~90s

SCHEDULED = "scheduled"   # a new wake is registered
PENDING = "pending"       # one was already waiting: nothing to add
PAUSED = "paused"         # the last PAUSE_AFTER pickups achieved nothing
FAILED = "failed"         # could not register (no task, no store, error)

PICKUP_NOTE = "⏱️ Hit the time limit, picking this up automatically."
LIMIT_NOTE_RE = re.compile(r"Note: this turn reached the \d+s foreground limit[^\n]*")
PAUSE_NOTE = ("⏸️ I paused automatic pickups on this task: the last {n} got "
              "nothing done. Reply here and I'll continue.")
PAUSE_AFTER = int(os.environ.get("NEO_PICKUP_PAUSE_AFTER", "5") or 5)


def _is_status(body: str) -> bool:
    """A thread row that says no work was done: a pickup note, a limit note,
    the wake's own directive or the pause notice, with nothing else in it."""
    t = (body or "")
    if t.lstrip().startswith(MARK):
        return True
    t = t.replace(PICKUP_NOTE, "")
    t = LIMIT_NOTE_RE.sub("", t)
    t = t.replace(PAUSE_NOTE.format(n=PAUSE_AFTER), "")
    return not re.sub(r"\[[A-Z_]+:[^\]]*\]", "", t).strip()


def _pause(b: Any, tn: int, email: str, now: Optional[int] = None) -> None:
    """Tell the requester once that automatic pickups are paused."""
    since = b.last_human_message_at(tn)
    note = PAUSE_NOTE.format(n=PAUSE_AFTER)
    with b._conn() as c:
        seen = c.execute(
            "SELECT 1 FROM vulcan_thread_messages WHERE task_number = ? "
            "AND created_at >= ? AND body = ? LIMIT 1", (tn, since, note)).fetchone()
    if seen:
        return
    import time
    ts = int(now if now is not None else time.time())
    b.append_vulcan_message(task_number=tn, author="echo", source="vulcan",
                            kind="message", body=note, now=ts)
    try:
        from neo.core import notify_user
        notify_user.persist_inapp(b, to_email=email, kind="blocked",
                                  title="Automatic pickups paused", body=note,
                                  url=f"/app/tasks/{tn}", task_number=tn,
                                  ref=f"pickup-pause:{tn}:{since}")
    except Exception as e:  # noqa: BLE001
        log.warning("pickup pause bell failed task=%s err=%s", tn, e)


def _open_store() -> Any:
    import sys
    from neo.core.storage import Store
    env_db = os.environ.get("NEO_STATE_DB")
    if not env_db and "pytest" in sys.modules:
        # A test that forgot to seed a store must never register a wake in
        # the live state.db (feedback: test isolation incident).
        raise RuntimeError("no NEO_STATE_DB under pytest")
    db = env_db or paths.state_db_path()
    return Store.system(Path(db), reason="auto-continue")


def _base(store: Any) -> Any:
    return store._base if hasattr(store, "_base") else store


def directive(reason: str, *, refused: Iterable[str] = (),
              rescued: Iterable[str] = (), extra: str = "",
              closing: Optional[str] = None) -> str:
    """What the woken turn is told. Short, concrete, and always ends in
    "launch the rest via neo detach NOW" so the wake does not hit the same
    foreground limit a second time."""
    parts = [f"{MARK} The previous turn {reason}, so its work did not finish."]
    r = [s for s in refused if s][:8]
    if r:
        parts.append("Refused steps: " + "; ".join(r) + ".")
    s = [x for x in rescued if x][:8]
    if s:
        parts.append("Refused writes were saved in .neo-rescued (apply them with "
                     "the rescue tool): " + ", ".join(s) + ".")
    if extra:
        parts.append(extra.strip())
    if closing is not None:
        # A wake that is not about unfinished foreground work (e.g. a card
        # the reply claimed but never emitted) says its own last line.
        parts.append(closing.strip())
        return " ".join(p for p in parts if p)
    parts.append("Read NOTES.md and pgrep for live workers first, then launch the "
                 "remaining work via `neo detach launch` NOW (with its progress "
                 "card) instead of redoing it in the foreground. Do not ask the "
                 "person to say continue.")
    return " ".join(parts)


def schedule(task_number: Any, *, reason: str, refused: Iterable[str] = (),
             rescued: Iterable[str] = (), extra: str = "",
             store: Any = None, user_email: Optional[str] = None,
             now: Optional[int] = None,
             closing: Optional[str] = None) -> dict:
    """Register (at most one pending) automatic wake on ``task_number``.

    Returns ``{"status": SCHEDULED|PENDING|PAUSED|FAILED, ...}``. Never
    raises."""
    try:
        tn = int(task_number or 0)
    except (TypeError, ValueError):
        tn = 0
    if tn <= 0:
        return {"status": FAILED, "error": "no task number"}
    try:
        from neo.core import continuations as C
        st = store if store is not None else _open_store()
        b = _base(st)
        for row in b.list_continuations(task_number=tn, status=("pending",)) or []:
            if str(row.get("directive") or "").startswith(MARK):
                return {"status": PENDING, "id": row.get("id")}
        # The wake runs as the TURN'S requester, never the task owner:
        # in a shared thread a member's stalled
        # turn used to be finished as the owner, with the owner's mail, vault
        # and devices. Unknown requester = no wake.
        email = (user_email or "").strip().lower()
        if not email:
            log.warning("metric auto_continue_no_requester task=%s", tn)
            return {"status": FAILED, "error": "no requester for this turn"}
        if b.stalled_pickups(tn, PAUSE_AFTER, _is_status):
            log.warning("metric auto_continue_paused task=%s", tn)
            _pause(b, tn, email, now)
            return {"status": PAUSED, "after": PAUSE_AFTER}
        row = C.schedule(b, user_email=email, task_number=tn,
                         directive=directive(reason, refused=refused,
                                             rescued=rescued, extra=extra,
                                             closing=closing),
                         deadline_secs=DEADLINE_SECS, created_by="auto-continue",
                         now=now)
        log.info("metric auto_continue_scheduled task=%s id=%s reason=%r",
                 tn, row.get("id"), reason)
        return {"status": SCHEDULED, **row}
    except Exception as e:  # noqa: BLE001 - never touches a turn
        log.warning("auto-continue schedule failed task=%s err=%s", tn, e)
        return {"status": FAILED, "error": str(e)[:200]}


def ok(result: dict) -> bool:
    return (result or {}).get("status") in (SCHEDULED, PENDING)


def fallback_line(result: dict) -> str:
    """The one honest line when no wake could be registered."""
    st = (result or {}).get("status")
    if st == PAUSED:
        return (f"I paused automatic pickups: the last {result.get('after')} got "
                "nothing done. Reply here and I'll continue.")
    return ("I couldn't schedule an automatic pickup "
            f"({(result or {}).get('error') or 'unknown error'}). "
            "Reply here and I'll continue.")


# --- the model's own "say continue" ----------------------------------------
# Only an ask ADDRESSED TO THE PERSON near the END of the reply counts: a reply
# that documents a voice feature ("say 'continue' to resume") mid-body is not
# a stall.
_Q = r"[\"'“”‘’`*]*"
_ASK = re.compile(
    r"(?:\b(?:just\s+)?(?:say|reply(?:\s+with)?|type|send|tell\s+me)\s+" + _Q
    + r"(?:continue|keep going|go on)" + _Q + r"(?=[\s.,!;:)—–-]|$)"
    r"|\b(?:want|would\s+you\s+like)\s+me\s+to\s+(?:continue|keep\s+going|carry\s+on|"
    r"pick\s+(?:it|this)\s+(?:back\s+)?up)\b[^.?!\n]{0,60}\?"
    r"|\b(?:shall|should)\s+I\s+(?:continue|keep\s+going|carry\s+on)\b[^.?!\n]{0,60}\?)",
    re.I)
TAIL_CHARS = 400
_TRAILER = re.compile(r"^\[(?:TOOLS|SUMMARY|TITLE|BLOCKED|DRAFT_CARD|CONNECT_CARD|"
                      r"SECRET_CARD)\s*:.*\]\s*$")


def _body_end(text: str) -> int:
    """Index where the trailing trailer/marker lines start."""
    lines = (text or "").split("\n")
    i = len(lines)
    while i > 0 and (not lines[i - 1].strip() or _TRAILER.match(lines[i - 1].strip())):
        i -= 1
    return len("\n".join(lines[:i]))


def _last_ask(text: str):
    end = _body_end(text)
    start = max(0, end - TAIL_CHARS)
    found = None
    for m in _ASK.finditer(text or "", start, end):
        found = m
    return found


def asks_to_continue(text: str) -> bool:
    return _last_ask(text or "") is not None


def strip_continue_ask(text: str) -> str:
    """Remove the whole sentence that carries the closing continue-ask."""
    t = text or ""
    m = _last_ask(t)
    if not m:
        return text
    s = 0
    for b in re.finditer(r"[.!?](?=\s)|\n", t[:m.start()]):
        s = b.end()
    e_m = re.compile(r"[.!?](?=\s|$)|\n").search(t, max(m.end() - 1, m.start()))
    e = len(t) if not e_m else (e_m.end() if e_m.group() != "\n" else e_m.start())
    out = t[:s].rstrip(" ") + (" " if t[:s].strip() and not t[:s].endswith("\n")
                               and t[e:].strip(" ")[:1] not in ("", "\n") else "") \
        + t[e:].lstrip(" ")
    out = re.sub(r"[ \t]+\n", "\n", out)
    return re.sub(r"\n{3,}", "\n\n", out).strip()
