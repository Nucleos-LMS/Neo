"""/api/handsfree/intent — the hands-free FAST LANE for navigation.

Avery: "for hands-free mode we need a separate, very fast brain
that's just listening for commands, like jumping, in front of the other
response." The evidence: "can you
jump over to the task where we were doing the voice mode" was not a command
the client regex knew, so it went to the main brain, whose first reply took
36s — and a restart then killed the turn, so the jump card never arrived.

This route answers ONE question in about a second: is this utterance asking
to move to another thread, and if so which one?

    POST /api/handsfree/intent  {text, task}
    -> {intent: "goto"|"back"|"none", task?, title?, candidates?, confidence, ms}

One Haiku call, schema-constrained, hard-capped at ~2.5s. ANY failure (no
key, timeout, junk answer) is ``intent: "none"`` — the words then go to the
brain exactly as before, so the fast lane can only ever save time.

SCOPE. Every candidate comes from a ScopedStore bound to the SESSION email
(never ``_scope()``, which is None with the multi-user flag off and would hand
back the unfiltered store), and every task the model names is re-checked with
the scoped ``get_task`` (owner, legacy primary rows, or shared with you)
before it leaves this file. A model that invents a task number, or names one
that belongs to somebody else, yields nothing.
"""
from __future__ import annotations

import asyncio
import re
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import _user_from_session

router = APIRouter(prefix="/api/handsfree")

# The whole round trip the client will wait for is ~2.5s; the model gets a
# little less so the route still answers (with "none") inside it.
MODEL_TIMEOUT_SECS = 2.0
ROUTE_TIMEOUT_SECS = 2.4
RECENT_TASKS = 30
FTS_TASKS = 15
MAX_TEXT = 400
# Below this the answer is "none": a wrong jump costs more than a slow one.
MIN_CONFIDENCE = 0.6

_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string", "enum": ["goto", "back", "none"]},
        "task_numbers": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "For goto: the task(s) meant, best first (max 3).",
        },
        "confidence": {"type": "number"},
    },
    "required": ["intent", "task_numbers", "confidence"],
    "additionalProperties": False,
}

_SYSTEM = (
    "You are the navigation ear of a hands-free voice assistant. The user is "
    "in one task thread and speaks. Decide ONLY whether this utterance asks "
    "to MOVE to a different task thread.\n"
    "- intent 'goto': they want to open/jump/switch/go to another thread. "
    "Pick it from the list by number or topic ('the task where we were doing "
    "voice mode'). Give up to 3 task_numbers, best first; only numbers that "
    "appear in the list.\n"
    "- intent 'back': they want the previous thread ('go back').\n"
    "- intent 'none': anything else — a message, a question, an instruction "
    "about a task ('tell Sam task 5 is late'), or doing something IN another "
    "thread rather than going there.\n"
    "confidence is 0..1 that the intent AND the first task are right."
)


def _title(row: dict) -> str:
    t = (row.get("ai_title") or row.get("title") or row.get("user_message") or "").strip()
    return re.sub(r"\s+", " ", t)[:80]


def candidates(store, text: str, current: int | None) -> dict[int, dict]:
    """Recent tasks + full-text hits, from an OWNER-SCOPED store only."""
    out: dict[int, dict] = {}

    def _add(r: dict) -> None:
        n = r.get("task_number")
        if not isinstance(n, int) or n in out or n == current:
            return
        out[n] = {
            "task": n,
            "title": _title(r),
            "summary": re.sub(r"\s+", " ", (r.get("summary") or ""))[:120],
        }

    try:
        for r in store.list_recent_tasks(limit=RECENT_TASKS):
            _add(r)
    except Exception:  # noqa: BLE001 — an empty list just means "none"
        pass
    fts = getattr(store, "search_tasks_fts", None)
    if callable(fts):
        try:
            for r in fts(text, limit=FTS_TASKS):
                _add(r)
        except Exception:  # noqa: BLE001 — retrieval is additive
            pass
    return out


def _default_call(prompt: str, *, requester: str | None = None,
                  store=None) -> dict | None:
    from neo.core import intelligence

    return intelligence.complete_json(
        prompt, purpose="handsfree_intent", max_tokens=200, schema=_SCHEMA,
        system=_SYSTEM, timeout=MODEL_TIMEOUT_SECS,
        requester=requester, store=store,
    )


# Tests swap this for a fake model.
_call = _default_call


def decide(store, text: str, current: int | None, call=None, *,
           requester: str | None = None) -> dict:
    """The intent for ``text``, resolved against ``store`` (must be scoped)."""
    text = (text or "").strip()[:MAX_TEXT]
    none = {"intent": "none", "confidence": 0.0}
    if not text:
        return none
    cands = candidates(store, text, current)
    listing = "\n".join(
        f"{c['task']}: {c['title']}" + (f" — {c['summary']}" if c["summary"] else "")
        for c in cands.values()
    )
    prompt = (
        f"Current task: {current}\n\nThe user's tasks (number: title — summary):\n"
        f"{listing or '(none)'}\n\nUtterance: \"{text}\""
    )
    try:
        fn = call or _call
        if fn is _default_call:
            # FOR the signed-in person speaking (test fakes take the prompt only).
            data = fn(prompt, requester=requester, store=store)
        else:
            data = fn(prompt)
    except Exception:  # noqa: BLE001 — the fast lane never fails loudly
        data = None
    if not isinstance(data, dict):
        return none
    intent = data.get("intent")
    try:
        conf = float(data.get("confidence") or 0)
    except (TypeError, ValueError):
        conf = 0.0
    if intent == "back":
        return {"intent": "back", "confidence": conf} if conf >= MIN_CONFIDENCE else none
    if intent != "goto" or conf < MIN_CONFIDENCE:
        return none
    picked: list[dict] = []
    for raw in data.get("task_numbers") or []:
        try:
            n = int(raw)
        except (TypeError, ValueError):
            continue
        if n == current or any(p["task"] == n for p in picked):
            continue
        # The guard: a number not in the scoped candidate list is either
        # invented or not ours. Re-checked against the scoped single-task
        # read too, so a stale list can't carry a revoked share.
        if n not in cands:
            continue
        try:
            row = store.get_task(n)
        except Exception:  # noqa: BLE001
            row = None
        if not row:
            continue
        picked.append({"task": n, "title": cands[n]["title"] or _title(row)})
        if len(picked) == 3:
            break
    if not picked:
        return none
    out = {"intent": "goto", "confidence": conf, "candidates": picked}
    if len(picked) == 1:
        out.update(task=picked[0]["task"], title=picked[0]["title"])
    return out


@router.post("/intent")
async def handsfree_intent(request: Request):
    user = _user_from_session(request)
    email = ((user or {}).get("email") or "").strip().lower()
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    text = str(body.get("text") or "")
    try:
        current = int(body.get("task")) if body.get("task") is not None else None
    except (TypeError, ValueError):
        current = None
    # Always scoped to the SESSION user — see the module docstring.
    store = request.app.state.store.for_owner(email)
    started = time.monotonic()
    try:
        out = await asyncio.wait_for(
            asyncio.to_thread(decide, store, text, current, requester=email),
            timeout=ROUTE_TIMEOUT_SECS,
        )
    except Exception:  # noqa: BLE001 — includes TimeoutError
        out = {"intent": "none", "confidence": 0.0}
    out["ms"] = int((time.monotonic() - started) * 1000)
    return JSONResponse(out)


def register_router(app) -> None:
    app.include_router(router)
