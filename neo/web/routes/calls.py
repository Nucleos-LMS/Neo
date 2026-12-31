"""Web calls (``/api/calls``) — the FIRST transport on the one thread model.

ONE THREAD, MANY TRANSPORTS. Neo grew three conversation
loops over one brain: Slack, phone, web. The brain was unified long ago
(``neo/core/runner.py``, ``neo/core/intelligence.py``); the SURFACES were not,
and the phone is the worst of it — a call is currently a *Slack artifact*
(``neo/channels/voice/server.py`` posts the thread root into a Slack DM and keys the
task on that Slack ts), so calls are second-class in the app that everyone
actually uses: the last three voice tasks hold five thread rows between them,
where a typical web task holds about fifteen.

This module is phase 1: prove the target model with the transport we can build
entirely out of parts the web app ALREADY has. The browser can hear
(``POST /api/transcribe``, Deepgram), speak (``POST /api/tts``, the same
ElevenLabs voice as the phone agent) and run a full barge-in voice loop
(``HandsFreeProvider``). What it could not do was *be a call*: there was no
lifecycle, so a spoken conversation had to be hand-started inside a thread that
already existed, and nothing recorded that a call had happened at all.

WHAT A TRANSPORT IS ALLOWED TO DO — the whole design, in two bullets:

  (a) put the human's turns into the task, and
  (b) deliver Neo's replies in its own medium.

That is the entire contract. A transport does not own a thread representation,
does not decide what the brain is, and emphatically does not mint a different
KIND of conversation. So this router minting a thread calls the SAME
``create_web_task`` the ``+New`` button calls, and posting a turn calls the SAME
``_run_composer_message`` the composer calls, with the same ``source``. The
acceptance criterion for this phase is that a call is *indistinguishable in the
store from a typed web task* — the way to keep that true is to have no second
code path that could drift, rather than a second path we promise to keep in
sync.

WHY THE SPOKEN TURNS ARE NOT TAGGED ``source='voice'``: it was tempting, and it
is wrong here. The transcript rows must be ordinary rows or "indistinguishable"
is a slogan rather than a property — and the UI already renders by author, so a
divergent source buys nothing a reader sees. Which turns were spoken is a fact
about the CALL, not about the conversation, so it lives in ``web_call_turns``
(which records the message_id of every spoken turn) and leaves the thread
alone. The thread replays after the call because it is just a thread.

NOTHING POSTS TO SLACK. Not because this router suppresses it, but because it
never does anything Slack-shaped: a call-minted thread inherits the person's own
``mirror_default_slack`` setting (default off) exactly like a typed thread. The
forced Slack thread is a property of the PSTN agent that phase 2 removes, not
something the web call ever had.

Endpoints:
  ``POST /api/calls``                            start (mint a thread, or attach to one)
  ``POST /api/calls/{call_id}/turn``             the human said something
  ``POST /api/calls/{call_id}/turn/{id}/reply``  how long that turn's reply took
  ``POST /api/calls/{call_id}/end``              hang up (+ the summary row)
  ``GET  /api/calls/{call_id}``                  live state + latency stats
"""
from __future__ import annotations

import json
import logging
import time
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import _user_from_session

router = APIRouter(prefix="/api/calls")
log = logging.getLogger("neo.web.calls")

# A spoken turn is short by nature; anything past this is a paste, not speech,
# and almost certainly a client bug worth refusing loudly rather than storing.
MAX_TURN_CHARS = 8000
# Latency samples are instrumentation, not truth from a trusted clock: clamp
# client-reported milliseconds so one bad number cannot poison a median.
MAX_SAMPLE_MS = 15 * 60 * 1000


def _unauth():
    return JSONResponse({"error": "unauthenticated"}, status_code=401)


def _not_found():
    return JSONResponse({"error": "not_found"}, status_code=404)


def _email(user: dict) -> str:
    return ((user or {}).get("email") or "").strip().lower()


def _clamp_ms(v) -> int | None:
    """A client-reported duration, or None if it isn't a usable number."""
    try:
        ms = int(v)
    except (TypeError, ValueError):
        return None
    if ms < 0 or ms > MAX_SAMPLE_MS:
        return None
    return ms


async def _body(request: Request) -> dict:
    try:
        data = await request.json()
    except Exception:  # noqa: BLE001 — a malformed body is just an empty one
        return {}
    return data if isinstance(data, dict) else {}


def _call_and_task(request: Request, call_id: str):
    """Resolve a call plus its task, enforcing the SAME access rule the thread
    itself enforces. Returns ``(call, task, None)`` or ``(None, None, resp)``.

    A caller who cannot see the thread cannot see the call — and gets 404, not
    403, so this endpoint can't be used to probe which call ids exist.
    """
    from .tasks import _can_access_task

    store = request.app.state.store
    call = store.get_web_call(call_id)
    if not call:
        return None, None, _not_found()
    task = store.get_task(call["task_number"])
    if not task or not _can_access_task(task, request):
        return None, None, _not_found()
    return call, dict(task), None


def _not_the_caller(user: dict, call: dict):
    """Reading a thread is not holding its phone: only the person on the call
    speaks in it or hangs it up. A 403, since they can see the call exists."""
    owner = (call.get("owner_email") or "").strip().lower()
    if owner and owner != _email(user).strip().lower():
        return JSONResponse({"error": "not_your_call"}, status_code=403)
    return None


_ABANDONED_SECS = 2 * 3600


def _abandoned(store, call: dict, now: int) -> bool:
    """Nobody has said a word on this call for two hours. Somebody else is asking, so
    this is longer than the caller's own window, and a failed read ends nobody's call."""
    try:
        last = max(int(call["started_at"]), *(int(row["created_at"])
                   for row in store.web_call_turn_rows(call["call_id"])), 0)
    except Exception:  # noqa: BLE001
        log.info("call %s: last word unknown, kept", call.get("call_id"), exc_info=True)
        return False
    return now - last > _ABANDONED_SECS


# ---------------------------------------------------------------------------
# POST /api/calls — start a call
# ---------------------------------------------------------------------------
@router.post("")
@router.post("/")
async def api_start_call(request: Request):
    """Open a call. With no ``task_number`` this mints a new web thread (the
    "call Neo" button — the thread is born from the call); with one, the call
    attaches to a thread you are already in (hands-free from inside a thread).

    Returns ``{call_id, task_number, minted}``.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    store = request.app.state.store
    email = _email(user)
    data = await _body(request)
    now = int(time.time())

    raw_task = data.get("task_number")
    task_number: int | None = None
    if raw_task not in (None, ""):
        try:
            task_number = int(raw_task)
        except (TypeError, ValueError):
            return JSONResponse({"error": "bad_task_number"}, status_code=400)

    minted = False
    if task_number is None:
        # Guests collaborate in threads shared with them but cannot open new
        # conversations — the same rule as +New, applied at the same place, so
        # a transport can't become a way around it.
        _u = store.get_user(email) or {}
        if (_u.get("role") or "").strip().lower() == "guest":
            return JSONResponse({
                "error": "guest_cannot_create",
                "detail": "You have guest access: you can talk in threads "
                          "shared with you, but can't start new ones.",
            }, status_code=403)
        from .tasks import create_web_task
        task_number = create_web_task(store, email, origin="call")
        minted = True
    else:
        from .tasks import _can_access_task
        task = store.get_task(task_number)
        if not task or not _can_access_task(task, request):
            return _not_found()
        # One live call per thread. Two transports speaking into one thread at
        # once interleave into a transcript nobody can read, and the second
        # caller's "end" would close the first one's envelope.
        live = store.active_web_call_for_task(task_number)
        mine = bool(live and email and (live.get("owner_email") or "").strip().lower()
                    == email.strip().lower())
        if live:
            # Gone quiet → over: a person who left without ending their call
            # must not keep everybody else from calling here, and a fresh call
            # makes the very next turn a spoken one.
            # Still live and YOUR OWN (a reload, a voice jump back, a browser
            # that closed without POST /end) → hand the same call back. A 409
            # there left the client with no call id: no turn after that was
            # recorded on the call, and it never ended.
            from .tasks import _turn_is_spoken
            if (not _turn_is_spoken(store, task_number, now=now) if mine
                    else _abandoned(store, live, now)):
                store.end_web_call(live["call_id"], reason="stale_reopen", now=now)
                log.info("call %s closed as stale by %s on task %s", live["call_id"], email, task_number)
                live = None
            elif mine:
                log.info("call %s resumed by %s on task %s", live["call_id"], email, task_number)
                return JSONResponse({
                    "call_id": live["call_id"],
                    "task_number": task_number,
                    "minted": False,
                    "resumed": True,
                    "started_at": live.get("started_at"),
                })
        if live:
            return JSONResponse({
                "error": "call_already_live",
                "call_id": live["call_id"],
                "task_number": task_number,
            }, status_code=409)

    call_id = f"wc-{uuid.uuid4().hex[:16]}"
    call = store.start_web_call(
        call_id=call_id, task_number=task_number, owner_email=email,
        transport="web", minted=minted, now=now,
    )
    log.info("call %s started by %s on task %s (minted=%s)",
             call_id, email or "?", task_number, minted)
    return JSONResponse({
        "call_id": call["call_id"],
        "task_number": call["task_number"],
        "minted": minted,
        "started_at": call["started_at"],
    })


# ---------------------------------------------------------------------------
# POST /api/calls/{call_id}/turn — the human said something
# ---------------------------------------------------------------------------
@router.post("/{call_id}/turn")
async def api_call_turn(call_id: str, request: Request):
    """Post one spoken turn into the task and run the brain on it.

    This is deliberately a thin wrapper over the composer's own
    ``_run_composer_message``: same append, same status bump, same dispatch. The
    only thing it adds is the latency sample, because the row it writes must be
    the same row typing would have written.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    call, task, err = _call_and_task(request, call_id)
    if err:
        return err
    not_mine = _not_the_caller(user, call)
    if not_mine:
        return not_mine
    if call["ended_at"] is not None:
        return JSONResponse({"error": "call_ended"}, status_code=409)

    data = await _body(request)
    store = request.app.state.store
    raw_mid = data.get("message_id")
    body = (data.get("body") or "").strip()

    # TWO WAYS TO DECLARE A TURN, because the transports differ in where the
    # message gets created, and forcing them into one shape would hurt both:
    #
    #   body        — "post this for me". A server-side transport (the phone,
    #                 phase 2) has nothing but words; it needs the composer
    #                 run for it.
    #   message_id  — "I already posted it; count it". The BROWSER is in this
    #                 case: it has a composer with an optimistic bubble, retry
    #                 and poll-cursor handling, and re-implementing all that
    #                 inside the call client would have created exactly the
    #                 second send path this work exists to delete. So the web
    #                 call sends through the ordinary composer and then tells
    #                 the call which row that was.
    #
    # Either way the stored row is the composer's row, and the call records
    # only which rows were spoken.
    if raw_mid not in (None, "") and body:
        return JSONResponse({"error": "body_and_message_id"}, status_code=400)

    post_ms: int | None = None
    if raw_mid not in (None, ""):
        try:
            message_id = int(raw_mid)
        except (TypeError, ValueError):
            return JSONResponse({"error": "bad_message_id"}, status_code=400)
        # Read from just before the row rather than scanning the thread: on a
        # live call the turn is the newest row, so this fetches ~1 row instead
        # of every message in what may be a very long thread, once per turn.
        row = next(
            (m for m in store.list_vulcan_messages(
                call["task_number"], since_id=message_id - 1)
             if int(m["id"]) == message_id),
            None,
        )
        # The row must be in THIS call's thread — otherwise a call could be
        # used to point at a message in a thread it has nothing to do with.
        if row is None:
            return JSONResponse({"error": "message_not_in_task"}, status_code=404)
        # ...and it must be something the HUMAN said. Pointing a turn at one of
        # Neo's own rows would measure the wrong interval and inflate the
        # turn count with replies.
        author = (row.get("author") or "").lower()
        if author in ("echo", "vulcan", "reminder") or author.startswith("task:"):
            return JSONResponse({"error": "not_a_user_message"}, status_code=400)
        chars = len(row.get("body") or "")
    else:
        if not body:
            return JSONResponse({"error": "empty_body"}, status_code=400)
        if len(body) > MAX_TURN_CHARS:
            return JSONResponse({"error": "turn_too_long"}, status_code=413)
        t0 = time.monotonic()
        from .tasks import _run_composer_message
        from ..turn_auth import CALL_MARK, INJECTED_MARK, from_turn
        # Only the phone line, with this call's own token, posts a person's words.
        agent = from_turn(user) and user.get(CALL_MARK) != call_id
        held = {}
        if agent:
            # The same stop as the composer: agents answering each other with
            # no person in between do not keep waking the brain.
            from .api import _AGENT_PINGPONG_CAP, _unattended_agent_chain
            if _unattended_agent_chain(store.list_vulcan_messages(
                    call["task_number"], since_id=0)) >= _AGENT_PINGPONG_CAP:
                held = {"run_brain": False}
        ids = _run_composer_message(
            app=request.app, store=store, task=task, body=body,
            author=f"task:{user[INJECTED_MARK]}" if agent else _email(user) or None,
            **held,
        )
        post_ms = int((time.monotonic() - t0) * 1000)
        message_id = ids.get("user_message_id")
        chars = len(body)

    turn_row_id = store.log_web_call_turn(
        call_id=call_id, task_number=call["task_number"],
        message_id=message_id, chars=chars,
        asr_ms=_clamp_ms(data.get("asr_ms")), post_ms=post_ms,
        now=int(time.time()),
    )
    return JSONResponse({
        "ok": True,
        "turn_id": turn_row_id,
        "user_message_id": message_id,
        "post_ms": post_ms,
    })


# ---------------------------------------------------------------------------
# POST /api/calls/{call_id}/turn/{turn_id}/reply — reply latency, as EXPERIENCED
# ---------------------------------------------------------------------------
@router.post("/{call_id}/turn/{turn_id}/reply")
async def api_call_turn_reply(call_id: str, turn_id: int, request: Request):
    """Record how long the caller actually waited for that turn's answer.

    Reported by the client rather than measured here, because the number that
    matters on a call is the one the human experienced — mouth-stops to
    Echo-starts-speaking — and the server cannot see either end of that. The
    store-side delta is a coarse backstop (``created_at`` is whole seconds, too
    blunt for a ~2s fast-lane ack); it is filled in at end-of-call for turns
    that never got a report, which is what a closed tab leaves behind.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    call, _task, err = _call_and_task(request, call_id)
    if err:
        return err
    not_mine = _not_the_caller(user, call)
    if not_mine:
        return not_mine
    data = await _body(request)
    ms = _clamp_ms(data.get("reply_ms"))
    if ms is None:
        return JSONResponse({"error": "bad_reply_ms"}, status_code=400)
    request.app.state.store.stamp_web_call_reply(call_id, int(turn_id), ms)
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# POST /api/calls/{call_id}/end — hang up
# ---------------------------------------------------------------------------
@router.post("/{call_id}/end")
async def api_end_call(call_id: str, request: Request):
    """Close the call and write the end-of-call summary row into the thread.

    The summary is a ``kind='call'`` row: not a message (it is nobody's turn,
    and the "did Neo answer?" scans must not count it), and carrying its
    numbers in ``draft_meta_json`` the way every other non-message card does,
    so no new storage shape is needed. An older client that doesn't know the
    kind renders nothing for it — invisible, never broken.

    Idempotent, because the browser legitimately ends a call twice: once when
    you hang up and once when the page unloads. The second one is a no-op and
    writes no second row.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    call, _task, err = _call_and_task(request, call_id)
    if err:
        return err
    not_mine = _not_the_caller(user, call)
    if not_mine:
        return not_mine
    store = request.app.state.store
    if call["ended_at"] is not None:
        return JSONResponse({
            "ok": True, "already_ended": True,
            "call_id": call_id, "stats": store.web_call_stats(call_id),
        })

    data = await _body(request)
    now = int(time.time())
    _backfill_reply_ms(store, call_id)
    call = store.end_web_call(call_id, reason=data.get("reason"), now=now) or call
    stats = store.web_call_stats(call_id)
    duration = max(0, int(call.get("ended_at") or now) - int(call["started_at"]))

    msg_id = None
    if stats["turns"]:
        # A call with no turns leaves no trace in the thread on purpose: a
        # misfire (tapped call, said nothing, hung up) should not litter the
        # conversation with an empty marker.
        msg_id = store.append_vulcan_message(
            task_number=call["task_number"],
            author="echo", source="vulcan", kind="call",
            body=_summary_text(duration, stats["turns"]),
            draft_meta_json=json.dumps({
                "call_id": call_id,
                "transport": call.get("transport") or "web",
                "duration_secs": duration,
                "turns": stats["turns"],
                "reply_ms_median": stats["reply_ms_median"],
            }),
            now=now,
        )
    log.info("call %s ended (%ss, %s turns, reply median %sms)",
             call_id, duration, stats["turns"], stats["reply_ms_median"])
    return JSONResponse({
        "ok": True, "call_id": call_id, "task_number": call["task_number"],
        "duration_secs": duration, "stats": stats, "message_id": msg_id,
    })


# ---------------------------------------------------------------------------
# GET /api/calls/{call_id} — state + stats (the soak reads this)
# ---------------------------------------------------------------------------
@router.get("/{call_id}")
def api_get_call(call_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    call, _task, err = _call_and_task(request, call_id)
    if err:
        return err
    out = dict(call)
    out["stats"] = request.app.state.store.web_call_stats(call_id)
    out["live"] = call["ended_at"] is None
    return JSONResponse(out)


def _summary_text(duration_secs: int, turns: int) -> str:
    mins, secs = divmod(max(0, int(duration_secs)), 60)
    length = f"{mins}m {secs}s" if mins else f"{secs}s"
    return f"Call ended — {length}, {turns} turn{'' if turns == 1 else 's'}."


def _backfill_reply_ms(store, call_id: str) -> None:
    """Fill ``reply_ms`` for turns the client never reported, from the store.

    Coarse (whole seconds) and therefore a backstop, not the measurement: it
    exists so a call whose tab was closed still yields usable samples instead of
    a hole. ``stamp_web_call_reply`` only writes when the column is NULL, so a
    real client-reported number is never overwritten by this estimate.
    """
    try:
        call = store.get_web_call(call_id)
        if not call:
            return
        rows = store.list_vulcan_messages(call["task_number"])
    except Exception:  # noqa: BLE001 — instrumentation must never break hangup
        log.debug("reply_ms backfill skipped", exc_info=True)
        return
    # First Neo reply at or after each spoken turn, by row id.
    replies = sorted(
        (int(r["id"]), int(r["created_at"]))
        for r in rows
        if (r.get("author") or "").lower() in ("echo", "vulcan")
        and (r.get("kind") or "message") == "message"
        and r.get("created_at") is not None
    )
    by_id = {int(r["id"]): int(r["created_at"]) for r in rows
             if r.get("created_at") is not None}
    try:
        turns = store.web_call_turn_rows(call_id)
    except Exception:  # noqa: BLE001
        return
    for t in turns:
        if t.get("reply_ms") is not None or not t.get("message_id"):
            continue
        asked_at = by_id.get(int(t["message_id"]))
        if asked_at is None:
            continue
        nxt = next((ts for rid, ts in replies if rid > int(t["message_id"])), None)
        if nxt is None:
            continue
        store.stamp_web_call_reply(call_id, int(t["id"]), max(0, (nxt - asked_at)) * 1000)


def register_router(app) -> None:
    app.include_router(router)
