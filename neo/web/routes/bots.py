"""``/api/labs`` and ``/api/bots`` (Bots, Phase 1).

Every ``/api/bots`` route 404s, not 403s, for a person without the
``labs_bots`` flag (and for a signed-out caller): the feature is invisible
until it is switched on for you. Bots are per-owner; every read and write
is scoped to the signed-in person's own rows.

  GET  /api/labs                      {"labs_bots": bool}
  GET  /api/bots                      {"bots": [BotSummary]}  (seeds Marketing)
  GET  /api/bots/{slug}               bot + charter + rhythms/memory/team/arcs/rounds
  POST /api/bots/{slug}/rounds        run a round now -> {"round": RoundSummary}
  GET  /api/bots/{slug}/rounds/{id}   {"round": Round} (grades lazily)
  POST /api/bots/{slug}/pause|resume  {"bot": BotSummary}

Phase 2 (editable + the loop's read side):

  PATCH  /api/bots/{slug}               charter fields, cap, autonomy
  POST   /api/bots/{slug}/rhythms       add a rhythm
  PATCH  /api/bots/{slug}/rhythms/{id}  edit (incl. enabled); DELETE removes
  PATCH  /api/bots/{slug}/memory/{id}   edit a fact; DELETE removes
  GET    /api/bots/{slug}/team/live     {"team": [TeamLive]}  (polled)
  GET    /api/bots/{slug}/events        {"events": [BotEvent]}
  GET    /api/bots/by-task/{task}       {"bot", "role": "home"|"team"} or null
  GET    /api/bots/task-index           {"tasks": {"<n>": {slug, name, role}}}

Phase 2.1 (show the plan, make sign-off real):

  GET  /api/bots/{slug}                       gains "plan": Plan | null
  POST /api/bots/{slug}/rounds/{rid}/approve  {note?} -> {"plan", "results"}
  POST /api/bots/{slug}/rounds/{rid}/changes  {note}  -> {"round_id"}
  (409 {"error": "<sentence>"} when the round is not waiting on you.)

A validation failure is 422 {"error": "<a human sentence>"}.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from neo.domain import bots as B
from neo.domain import bots_loop as BL

from .selfmod import _user_from_session

log = logging.getLogger("neo.web.bots")
router = APIRouter(prefix="/api")


def _store(request: Request):
    st = request.app.state.store
    return st._base if hasattr(st, "_base") else st


def _nf() -> JSONResponse:
    return JSONResponse({"error": "not_found"}, status_code=404)


def _gate(request: Request):
    """(email, store) for a flagged user, else (None, 404 response)."""
    email = _user_from_session(request)
    store = _store(request)
    if not email or not B.labs_enabled(store, email):
        return None, store, _nf()
    return email, store, None


def _turn_sets_auto(request: Request, body, bot: dict | None = None) -> JSONResponse | None:
    """A bot on "auto" never asks: putting it there is the person's own yes."""
    from ..turn_auth import from_turn
    want = str(body.get("autonomy") or "").strip().lower() if isinstance(body, dict) else ""
    if want != "auto" or (bot and bot.get("autonomy") == "auto") or not from_turn(request.session.get("user")):
        return None
    return _only_the_person()


def _turn_ends_signoff(request: Request, store, bot: dict, rid: int, body=None) -> JSONResponse | None:
    """A rhythm that waits for the person's sign-off: a turn cannot stop that
    wait, neither by changing the rhythm nor by deleting it."""
    from ..turn_auth import from_turn
    if not from_turn(request.session.get("user")) or (body is not None and "signoff" not in body):
        return None
    r = next((x for x in B.rhythm_rows(store, bot) if int(x["id"]) == rid), None)
    if not r or not r["signoff"] or (body is not None and body["signoff"] is True):
        return None
    return _only_the_person()


def _only_the_person() -> JSONResponse:
    return JSONResponse({"error": "human_tap_only",
                         "detail": "Only the person can let a bot act without asking."}, status_code=403)


def _unavailable(e: Exception) -> JSONResponse:
    return JSONResponse({"error": "bots_unavailable", "detail": str(e)}, status_code=503)


@router.get("/labs")
def api_labs(request: Request):
    email = _user_from_session(request)
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    return JSONResponse({B.LABS_KEY: B.labs_enabled(_store(request), email)})


@router.get("/bots")
def api_bots(request: Request):
    email, store, err = _gate(request)
    if err is not None:
        return err
    try:
        rows = B.ensure_seeded(store, email)
    except B.BotsUnavailable as e:
        return _unavailable(e)
    return JSONResponse({"bots": [B.summary(store, b) for b in rows]})


async def _body(request: Request):
    try:
        return await request.json()
    except Exception:  # noqa: BLE001
        return None


def _invalid(e: Exception) -> JSONResponse:
    return JSONResponse({"error": str(e)}, status_code=422)


@router.post("/bots")
async def api_create_bot(request: Request):
    """Hire a bot from the Create bot wizard -> 201 {"bot": BotSummary}."""
    email, store, err = _gate(request)
    if err is not None:
        return err
    body = await _body(request)
    refused = _turn_sets_auto(request, body)
    if refused:
        return refused
    try:
        bot = B.create_bot(store, email, body)
    except B.ValidationError as e:
        return _invalid(e)
    except B.BotsUnavailable as e:
        return _unavailable(e)
    return JSONResponse({"bot": B.summary(store, bot)}, status_code=201)


@router.post("/bots/draft")
async def api_draft_bot(request: Request):
    """One chat-wizard turn: {messages, draft?} -> {reply, ready, draft, ai}.
    Drafts only; nothing is created until POST /api/bots."""
    email, store, err = _gate(request)
    if err is not None:
        return err
    from neo.domain import bots_wizard as W  # noqa: WPS433
    import asyncio  # noqa: WPS433
    body = await _body(request)
    try:
        out = await asyncio.to_thread(W.turn, store, email, body)
    except B.ValidationError as e:
        return _invalid(e)
    return JSONResponse(out)


# task-index: the task list's bot badges in one call. Declared before
# /bots/{slug} so "task-index" is never read as a slug.
@router.get("/bots/task-index")
def api_bot_task_index(request: Request):
    email, store, err = _gate(request)
    if err is not None:
        return err
    idx = B.task_index(store, email)
    return JSONResponse({"tasks": {str(k): v for k, v in idx.items()}})


# by-task is declared before /bots/{slug} so "by-task" is never read as a slug.
@router.get("/bots/by-task/{task}")
def api_bot_by_task(task: int, request: Request):
    email, store, err = _gate(request)
    if err is not None:
        return err
    hit = B.bot_for_task(store, email, task)
    if hit is None:
        # 200 null, not 404: every thread open asks this, and "this thread is
        # not a bot's" is the normal answer, not an error. A 404 put a red
        # console line on every thread (user sweep). Someone
        # else's bot thread answers the same null, so nothing leaks.
        return JSONResponse(None)
    bot, role = hit
    return JSONResponse({"bot": B.summary(store, bot), "role": role})


@router.get("/bots/{slug}")
def api_bot(slug: str, request: Request):
    email, store, err = _gate(request)
    if err is not None:
        return err
    bot = B.get_bot(store, email, slug)
    if bot is None:
        return _nf()
    rounds = [B.refresh_round(store, bot, r) if r["state"] in ("running", "grading") else r
              for r in B.rounds(store, bot, limit=20)]
    return JSONResponse({
        "bot": B.summary(store, bot),
        "charter": B.charter(bot),
        "rhythms": B.rhythms(store, bot),
        "memory": B.memory(store, bot),
        "team": B.team(store, bot),
        "arcs": B.arcs(store, bot),
        "rounds": [B.round_summary(r) for r in rounds],
        "plan": B.latest_plan(store, bot),
    })


@router.post("/bots/{slug}/rounds")
async def api_run_round(slug: str, request: Request):
    email, store, err = _gate(request)
    if err is not None:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    kind = str((body or {}).get("kind") or "weekly_plan").strip()
    try:
        r = B.start_round(store, email, slug, kind, app=request.app)
    except B.RoundError as e:
        if e.status == 404:
            return _nf()
        return JSONResponse({"error": e.code, "detail": e.detail}, status_code=e.status)
    except B.BotsUnavailable as e:
        return _unavailable(e)
    return JSONResponse({"round": B.round_summary(r)})


@router.get("/bots/{slug}/rounds/{round_id}")
def api_round(slug: str, round_id: int, request: Request):
    email, store, err = _gate(request)
    if err is not None:
        return err
    bot = B.get_bot(store, email, slug)
    r = B.get_round(store, bot, round_id) if bot else None
    if r is None:
        return _nf()
    r = B.refresh_round(store, bot, r)
    return JSONResponse({"round": B.round_detail(r)})


def _set_state(slug: str, request: Request, state: str):
    email, store, err = _gate(request)
    if err is not None:
        return err
    bot = B.set_state(store, email, slug, state)
    if bot is None:
        return _nf()
    return JSONResponse({"bot": B.summary(store, bot)})


@router.post("/bots/{slug}/pause")
def api_pause(slug: str, request: Request):
    return _set_state(slug, request, "paused")


@router.post("/bots/{slug}/new-thread")
def api_new_thread(slug: str, request: Request):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    bot = B.new_home_thread(store, bot["owner_email"], slug)
    return JSONResponse({"bot": B.summary(store, bot)})


@router.post("/bots/{slug}/resume")
def api_resume(slug: str, request: Request):
    return _set_state(slug, request, "active")




def _bot_or_404(request: Request, slug: str):
    email, store, err = _gate(request)
    if err is not None:
        return None, store, err
    bot = B.get_bot(store, email, slug)
    if bot is None:
        return None, store, _nf()
    return bot, store, None


@router.patch("/bots/{slug}")
async def api_patch_bot(slug: str, request: Request):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    body = await _body(request)
    refused = _turn_sets_auto(request, body, bot)
    if refused:
        return refused
    try:
        bot = B.update_bot(store, bot["owner_email"], slug, body)
    except B.ValidationError as e:
        return _invalid(e)
    return JSONResponse({"bot": B.summary(store, bot), "charter": B.charter(bot)})


@router.post("/bots/{slug}/rhythms")
async def api_add_rhythm(slug: str, request: Request):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    from ..turn_auth import from_turn
    body = await _body(request)
    if (isinstance(body, dict) and body.get("signoff") is not True and bot.get("autonomy") != "ask"
            and from_turn(request.session.get("user"))
            and any(r["signoff"] for r in B.rhythm_rows(store, bot))):
        return _only_the_person()       # the same work under a new name, without the sign-off
    try:
        r = B.add_rhythm(store, bot, body)
    except B.ValidationError as e:
        return _invalid(e)
    return JSONResponse({"rhythm": B.rhythm_out(r)})


@router.patch("/bots/{slug}/rhythms/{rid}")
async def api_patch_rhythm(slug: str, rid: int, request: Request):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    body = await _body(request)
    refused = _turn_ends_signoff(request, store, bot, rid, body if isinstance(body, dict) else {})
    if refused:
        return refused
    try:
        r = B.update_rhythm(store, bot, rid, body)
    except B.ValidationError as e:
        return _invalid(e)
    if r is None:
        return _nf()
    return JSONResponse({"rhythm": B.rhythm_out(r)})


@router.delete("/bots/{slug}/rhythms/{rid}")
def api_delete_rhythm(slug: str, rid: int, request: Request):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    refused = _turn_ends_signoff(request, store, bot, rid)
    if refused:
        return refused
    if not B.delete_rhythm(store, bot, rid):
        return _nf()
    return JSONResponse({"ok": True})


@router.patch("/bots/{slug}/memory/{mid}")
async def api_patch_memory(slug: str, mid: int, request: Request):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    try:
        m = B.update_memory(store, bot, mid, await _body(request))
    except B.ValidationError as e:
        return _invalid(e)
    if m is None:
        return _nf()
    return JSONResponse({"memory": m})


@router.delete("/bots/{slug}/memory/{mid}")
def api_delete_memory(slug: str, mid: int, request: Request):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    if not B.delete_memory(store, bot, mid):
        return _nf()
    return JSONResponse({"ok": True})


@router.get("/bots/{slug}/team/live")
def api_team_live(slug: str, request: Request):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    return JSONResponse({"team": B.team_live(store, bot)})


@router.get("/bots/{slug}/events")
def api_events(slug: str, request: Request, limit: int = 50):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    return JSONResponse({"events": B.events(store, bot, limit)})


def _plan_error(e: "BL.PlanError") -> JSONResponse:
    if e.status == 404:
        return _nf()
    return JSONResponse({"error": e.detail}, status_code=e.status)


@router.post("/bots/{slug}/rounds/{round_id}/approve")
async def api_approve_plan(slug: str, round_id: int, request: Request):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    body = await _body(request)
    if body is not None and not isinstance(body, dict):
        return _invalid(ValueError("Send {\"note\": \"...\"} or nothing."))
    try:
        out = BL.approve_plan(store, bot, round_id, (body or {}).get("note"), app=request.app)
    except BL.PlanError as e:
        return _plan_error(e)
    except B.BotsUnavailable as e:
        return _unavailable(e)
    return JSONResponse(out)


@router.post("/bots/{slug}/rounds/{round_id}/changes")
async def api_request_changes(slug: str, round_id: int, request: Request):
    bot, store, err = _bot_or_404(request, slug)
    if err is not None:
        return err
    body = await _body(request)
    if not isinstance(body, dict):
        return _invalid(ValueError("Send {\"note\": \"what to change\"}."))
    try:
        rid = BL.request_changes(store, bot, round_id, body.get("note"), app=request.app)
    except BL.PlanError as e:
        return _plan_error(e)
    except B.BotsUnavailable as e:
        return _unavailable(e)
    return JSONResponse({"round_id": rid})


def register_router(app) -> None:
    app.include_router(router)
