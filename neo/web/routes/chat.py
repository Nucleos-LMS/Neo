"""Neo web chat — the browser conversation surface (the web app's main product
surface). SCAFFOLD / NOT YET REGISTERED into app.py.

Status
------
This module is a reviewable foundation, not a shipped feature. It is
deliberately NOT wired into ``neo/web/app.py`` yet (see the wiring NOTES in
the build-plan report). Registering it is a one-line ``register_chat_router(app)``
call once the owner signs off on the open design decisions.

How a web request reaches the Neo brain
-----------------------------------------
The Slack surface (``neo/channels/slack/bot.py``) answers a message by:

  1. mapping a *thread* → a stable Claude **session_uuid** via
     ``store.get_or_create_session(thread_ts, ...)`` (resume=not was_created);
  2. registering a task row (``store.get_or_create_task(...)``) so a crash
     mid-run can be reaped;
  3. calling ``runner.run(prompt=text, workspace=..., session_uuid=...,
     resume=..., extra_flags=["--append-system-prompt", build_slack_prompt()],
     store=store, thread_ts=..., task_number=...)``;
  4. persisting the resulting session via ``store.save_session(...)``.

We replicate that EXACT path for the web. The only Slack-specific piece is
history reconstruction: Slack re-fetches prior messages from its API and
prepends them to the prompt. The web has no such backstop, so continuity
rests on Claude's ``--resume`` (in-process session jsonl) plus our own
display-history persistence (see the open decision on a `chat_messages`
table in the report — this scaffold stores nothing yet beyond the session
mapping that ``storage.py`` already provides).

Identity / thread keys
----------------------
A web conversation gets a synthetic, namespaced thread key so it can never
collide with a real Slack ``thread_ts`` (which is a float-as-string like
"1717000000.001200"):

    thread_ts = f"vulcan-chat-{conversation_id}"

``conversation_id`` is a uuid4 minted when the user starts a new chat. The
signed-in user's email scopes the conversation list.

Auth
----
Every route mirrors ``tasks.py``: ``request.session.get("user")`` gate,
401 JSON for JSON callers, 302 → /login for browsers.

THREADING NOTE: ``runner.run()`` blocks for up to ``timeout_sec`` (minutes).
A synchronous request handler would hold the connection open the whole
time. The recommended pattern (see report) is async-poll: POST a message,
spawn the run in a background thread/task, return a pending message id, and
let the browser poll ``GET /chat/{cid}/messages`` (or an SSE stream) for the
reply. This scaffold implements the *blocking* form behind a feature flag
plus the polling endpoints' shape, so the wiring is obvious without
committing to the async transport yet.
"""
from __future__ import annotations

import logging
import sys
import time
import uuid
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

log = logging.getLogger("neo.web.chat")
router = APIRouter()

# Synthetic thread_ts namespace so web chats can't collide with Slack
# thread_ts values (which are dotted floats). See module docstring.
THREAD_PREFIX = "vulcan-chat-"
# BOTH threads.thread_kind and tasks.task_kind enforce CHECK constraints in
# storage.py that do NOT yet include a 'vulcan_chat' value, and we are not
# allowed to edit storage.py from here. So the scaffold reuses the closest
# existing kinds ('echo_dm' / 'dm_claude' — a Claude-brain conversation
# turn, same shape as a Slack DM). Web conversations are distinguished purely
# by the synthetic thread_ts PREFIX, which can't collide with a real Slack
# thread_ts (a dotted float). Adding dedicated 'vulcan_chat' values to both
# CHECK lists is a one-line storage.py migration (tracked as an open item
# in the build plan).
THREAD_KIND = "echo_dm"
TASK_KIND = "dm_claude"


def _wants_json(request: Request) -> bool:
    """Same Phase-1 hygiene helper as tasks.py: serve JSON on demand."""
    return request.headers.get("accept", "").startswith("application/json")


def _require_user(request: Request):
    """Return the session user dict, or a Response to short-circuit with.

    Mirrors tasks.py: JSON callers get 401, browsers get a 302→/login.
    """
    user = request.session.get("user")
    if user:
        return user, None
    if _wants_json(request):
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    return None, RedirectResponse("/login", status_code=302)


def _thread_ts(conversation_id: str) -> str:
    return f"{THREAD_PREFIX}{conversation_id}"


def _runner_and_prompt():
    """Import the shared brain lazily (same trick as approvals.py).

    Imported at call time so the brain and the ``shared_prompts`` helpers load
    exactly as the Slack channel uses them, without touching module load here.

    Returns ``(runner_module, build_slack_prompt_callable)``.
    """
    from neo.core import runner  # noqa: WPS433
    from neo.core.shared_prompts import build_slack_prompt  # noqa: WPS433
    return runner, build_slack_prompt


def _workspace_for(conversation_id: str) -> Path:
    """Per-conversation workspace dir, mirroring bot.py's
    ``WORKSPACE_BASE / f"thread-{thread_ts...}"`` convention."""
    from neo.core import paths as _paths
    base = _paths.workspace_base()
    base.mkdir(parents=True, exist_ok=True)
    return base / f"vulcan-chat-{conversation_id}"


# --------------------------------------------------------------------------
# Views
# --------------------------------------------------------------------------
@router.get("/chat")
def chat_home(request: Request):
    """Render the chat shell (conversation list + empty message view).

    The actual conversation list is loaded client-side from
    ``GET /chat/conversations`` (JSON) so the same template serves a fresh
    chat and a resumed one without server-side branching.
    """
    user, resp = _require_user(request)
    if resp is not None:
        return resp
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request, "chat.html", {"user": user},
    )


@router.get("/chat/conversations")
def list_conversations(request: Request):
    """List the signed-in user's web conversations (most-recent first).

    SCAFFOLD: derives the list from the existing ``threads``/``tasks`` rows
    whose kind is ``vulcan_chat``. A dedicated ``chat_conversations`` view
    or table is an open decision (see report) — for now we reuse
    ``store.list_recent_tasks`` and filter, which keeps us additive and
    avoids a schema migration in the scaffold.
    """
    user, resp = _require_user(request)
    if resp is not None:
        return resp
    store = request.app.state.store
    rows = store.list_recent_tasks(limit=200)
    convos = []
    seen = set()
    for r in rows:
        # Web conversations are identified by the synthetic thread_ts
        # prefix (task_kind is shared 'dm_claude' due to the storage.py
        # CHECK constraint we can't extend from here).
        tts = r.get("thread_ts") or ""
        if not tts.startswith(THREAD_PREFIX) or tts in seen:
            continue
        seen.add(tts)
        convos.append(
            {
                "conversation_id": tts[len(THREAD_PREFIX):],
                "summary": (r.get("summary") or r.get("user_message") or "New chat")[:80],
                "last_active_at": r.get("last_active_at"),
            }
        )
    return JSONResponse({"conversations": convos})


@router.post("/chat/conversations")
def create_conversation(request: Request):
    """Mint a new conversation id. Does NOT spawn the brain — the first
    message does that (lazy session creation, exactly like Slack where the
    session is born on the first inbound message)."""
    user, resp = _require_user(request)
    if resp is not None:
        return resp
    conversation_id = uuid.uuid4().hex
    return JSONResponse(
        {"conversation_id": conversation_id, "thread_ts": _thread_ts(conversation_id)},
        status_code=201,
    )


@router.post("/chat/{conversation_id}/messages")
async def post_message(conversation_id: str, request: Request):
    """Accept a user message, run the Neo brain, return the reply.

    SCAFFOLD — blocking form. Implements the full Slack brain path
    (session continuity + task row + run) synchronously. For production this
    MUST move behind the async-poll transport described in the module
    docstring so the HTTP connection isn't held for minutes; the request/
    response *shapes* here are chosen to survive that move unchanged.

    Body: ``{"text": "..."}`` (JSON).
    Returns: ``{"reply": "...", "conversation_id": ..., "session_uuid": ...}``.
    """
    user, resp = _require_user(request)
    if resp is not None:
        return resp

    body = await request.json()
    text = (body.get("text") or "").strip()
    if not text:
        return JSONResponse({"error": "empty message"}, status_code=400)

    store = request.app.state.store
    thread_ts = _thread_ts(conversation_id)
    now_ts = int(time.time())
    email = (user.get("email") if isinstance(user, dict) else None) or "vulcan-web"

    # 1) Stable session for this conversation (resume = pre-existing).
    candidate_uuid = str(uuid.uuid4())
    session_uuid, was_created = store.get_or_create_session(
        thread_ts,
        channel_id="vulcan-web",
        user_id=email,
        now=now_ts,
        default_session_uuid=candidate_uuid,
        thread_kind=THREAD_KIND,
    )
    resume = not was_created

    # 2) Task row so a crash mid-run is reapable (parity with bot.py).
    # OWNERSHIP (identity layer): this scaffold route previously
    # passed no owner (→ primary default). The signed-in session user is
    # right here, so stamp them — humans own what they initiate. (Real web
    # traffic goes through routes/api.py which already stamps the session
    # user; this keeps the scaffold consistent if it's ever exercised.)
    task_number, _ = store.get_or_create_task(
        thread_ts=thread_ts,
        session_uuid=session_uuid,
        conversation_id="vulcan-web",
        local_task_id=str(now_ts),
        user_message=text[:500],
        now=now_ts,
        task_kind=TASK_KIND,
        owner_email=email if "@" in email else None,
    )

    # 3) Run the same brain the Slack surface uses.
    runner, build_slack_prompt = _runner_and_prompt()
    base_prompt = build_slack_prompt()
    try:
        result = runner.run(
            prompt=text,
            workspace=_workspace_for(conversation_id),
            session_uuid=session_uuid,
            resume=resume,
            extra_flags=["--append-system-prompt", base_prompt],
            store=store,
            thread_ts=thread_ts,
            task_number=task_number,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("chat run crashed")
        return JSONResponse({"error": f"brain crashed: {e}"}, status_code=500)

    # 4) Persist the (possibly refreshed) session id.
    store.save_session(
        thread_ts=thread_ts,
        session_uuid=getattr(result, "session_id", "") or session_uuid,
        channel_id="vulcan-web",
        user_id=email,
        now=int(time.time()),
        thread_kind=THREAD_KIND,
    )

    reply = getattr(result, "final_text", None) or "(no reply)"
    return JSONResponse(
        {
            "reply": reply,
            "conversation_id": conversation_id,
            "session_uuid": getattr(result, "session_id", "") or session_uuid,
            "error": getattr(result, "error", None),
        }
    )


@router.get("/chat/{conversation_id}/messages")
def list_messages(conversation_id: str, request: Request):
    """Return the message history for a conversation.

    SCAFFOLD: returns an empty list. Persisted display-history needs a
    ``chat_messages`` table (open decision in the report). Claude's
    ``--resume`` preserves the *brain's* memory of the conversation, but the
    UI needs its own transcript to repaint on reload — that table is the
    next concrete backend step once the transport is chosen.
    """
    user, resp = _require_user(request)
    if resp is not None:
        return resp
    return JSONResponse({"conversation_id": conversation_id, "messages": []})


def register_chat_router(app) -> None:
    """Include the chat router on the FastAPI app (callable form matching
    the approvals/pwa/integrations house style).

    NOT called from app.py yet — registration is gated on the owner's review of
    the open design decisions (sync-vs-async transport, chat_messages
    table). To wire it, add to create_app() AFTER auth_router (so the
    /login redirect + session are available) and AFTER static is mounted::

        from .routes.chat import register_chat_router
        register_chat_router(app)

    No provider-route shadowing concern (no /auth/* paths here), so order
    relative to notion/github does not matter.
    """
    app.include_router(router)
