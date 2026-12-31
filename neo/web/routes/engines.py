"""``/api/engines`` — the coding-engine delegate choke point (G2 step 5).

A turn cannot launch the engine sandbox itself: ``engines.delegate`` starts a
transient systemd unit, and a turn's OS user (``echo`` or an ``neo-turn-NN``
pool account) gets "Interactive authentication required" from systemd. The web app
runs as root, so the launch happens HERE and the turn calls over loopback
with its ``X-Neo-Turn-Token`` (``turn_auth`` — loopback only, signs the
request in as the token's requester, never wider).

The role gate is the same one that offers ``delegate_code`` in the first
place: super admin, via the promote engine's ``_is_super_admin`` — "who may
change Neo" and "who may run a coding engine against a checkout" must not
drift apart. The engine itself still runs in the app sandbox with egress
only to its own model API; the ONLY artifact is a patch file, written into
the calling turn's workspace and chowned to the workspace owner so the turn
can read, apply and delete it.

``GET  /api/engines``           enabled flag + per-engine availability
``POST /api/engines/delegate``  run one engine; BLOCKS until it finishes
                                 (engine runs are minutes long — the caller
                                 must set its HTTP timeout accordingly)
"""
from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .selfmod import _require_super_admin

log = logging.getLogger("neo.web.engines")
router = APIRouter(prefix="/api")

MAX_TIMEOUT_S = 3600
MAX_TURNS_CAP = 100


def _chown_to_workspace_owner(patch: Path, workspace: Path) -> None:
    """The web app runs as root; the patch must belong to whoever owns the
    workspace (the turn's OS user) or the turn can read but not manage it."""
    try:
        st = workspace.stat()
        os.chown(patch, st.st_uid, st.st_gid)
    except OSError:  # noqa: BLE001 — ownership is a nicety, the patch exists
        log.warning("could not chown %s to workspace owner", patch)


@router.get("/engines")
def api_engines_status(request: Request):
    email, err = _require_super_admin(request)
    if err is not None:
        return err
    from neo.core import engines  # noqa: WPS433 — lazy, same rule as selfmod
    return JSONResponse({"enabled": engines.enabled(),
                         "engines": engines.status(email)})


@router.post("/engines/delegate")
async def api_engines_delegate(request: Request):
    email, err = _require_super_admin(request)
    if err is not None:
        return err
    from neo.core import engines, turn_user  # noqa: WPS433
    from ..browser_broker_glue import from_turn
    if from_turn(request) and turn_user.enabled():
        # The turn names both folders, and this service would read one and write
        # the other with rights the turn's own account does not have.
        return JSONResponse(
            {"error": "not_for_turns",
             "detail": "Turns run under their own account here, so a turn cannot hand Neo a "
                       "folder to run a coding engine on. Make the change in the turn."},
            status_code=403)
    if not engines.enabled():
        return JSONResponse(
            {"error": "engines_disabled",
             "detail": "coding engines are disabled (org setting "
                       "code_engines_enabled is off and NEO_CODE_ENGINES "
                       "is not set)"}, status_code=409)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            raise ValueError
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "bad_json"}, status_code=400)
    repo = Path(str(body.get("repo") or ""))
    workspace = Path(str(body.get("workspace") or ""))
    if not repo.is_absolute() or not (repo / ".git").exists():
        return JSONResponse(
            {"error": "bad_repo",
             "detail": "repo must be an absolute path to a git checkout"},
            status_code=400)
    if not workspace.is_absolute() or not workspace.is_dir():
        return JSONResponse(
            {"error": "bad_workspace",
             "detail": "workspace must be an absolute path to an existing "
                       "directory"}, status_code=400)
    try:
        timeout_s = max(30, min(int(body.get("timeout_s")
                                    or engines.DEFAULT_TIMEOUT_S), MAX_TIMEOUT_S))
        max_turns = max(1, min(int(body.get("max_turns") or 40), MAX_TURNS_CAP))
    except (TypeError, ValueError):
        return JSONResponse(
            {"error": "bad_numbers",
             "detail": "timeout_s and max_turns must be integers"},
            status_code=400)
    engine = str(body.get("engine") or "")
    log.info("delegate via route: engine=%s repo=%s by=%s", engine, repo, email)
    # to_thread: the run blocks for minutes and must not stall the web app's loop
    # (the stall watchdog would os._exit the whole service).
    res = await asyncio.to_thread(
        engines.delegate, engine, str(body.get("instruction") or ""),
        repo=repo, workspace=workspace, user=email,
        base_ref=str(body.get("base_ref") or "HEAD"),
        timeout_s=timeout_s, max_turns=max_turns)
    if res.patch_path:
        _chown_to_workspace_owner(Path(res.patch_path), workspace)
    return JSONResponse({
        "ok": res.ok, "engine": res.engine, "status": res.status,
        "patch_path": res.patch_path, "diffstat": res.diffstat,
        "files_changed": res.files_changed, "error": res.error,
        "denied_hosts": res.denied_hosts, "cost_usd": res.cost_usd,
        "seconds": res.seconds, "for_model": res.for_model(),
    })


def register_router(app) -> None:
    app.include_router(router)
