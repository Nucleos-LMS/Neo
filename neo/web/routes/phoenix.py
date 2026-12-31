"""HTTP surface for the Phoenix button (engine: neo/web/phoenix.py).

  POST /api/tasks/{n}/phoenix[?dry_run=1]  owner or super admin
  POST /api/tasks/{n}/phoenix?async=1      same, but returns 202 + a job id
                                           at once (the button's progress UI)
  GET  /api/tasks/{n}/phoenix/jobs/{id}    that job's REAL stage (the engine
                                           reports each step as it starts),
                                           then its result or error. Only
                                           the person who started it may read.
  GET  /api/tasks/{n}/health               owner, sharee or super admin —
                                           score + reasons + lineage links
                                           (the button's tooltip and glow)

Phoenix is OWNER-or-super-admin, deliberately narrower than _can_access: a
person a thread was merely SHARED with can read it but must not be able to
retire it and move its owner's reminders.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
import uuid

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .api import _busts_task_list, _forget_task_list, _can_access, _is_primary_scope, _not_found, _scope, _unauth
from .auth import _user_from_session

router = APIRouter(prefix="/api")
log = logging.getLogger("neo.web.phoenix")


def _is_super_admin(email: str, base) -> bool:
    if not email:
        return False  # requester_is_super_admin treats "no identity" as yes
    try:
        from neo.core import workspace_guard
        return bool(workspace_guard.requester_is_super_admin(email, base))
    except Exception:  # noqa: BLE001 — a lookup failure is not a yes
        return False


def _may_phoenix(task: dict, request: Request, email: str, base) -> bool:
    owner = (task.get("owner_email") or "").strip().lower()
    if owner and owner == email:
        return True
    scope = _scope(request)
    if scope is None and not owner:
        return True  # single-tenant mode: the signed-in user owns everything
    if not owner and _is_primary_scope(scope):
        return True
    return _is_super_admin(email, base)


@router.post("/tasks/{task_number}/phoenix")
@_busts_task_list
async def api_task_phoenix(task_number: int, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    base = request.app.state.store
    base = getattr(base, "_base", base)
    task = base.get_task(task_number)
    email = (user.get("email") or "").strip().lower()
    if not task or not (_can_access(task, request) or _is_super_admin(email, base)):
        return _not_found()
    if not _may_phoenix(task, request, email, base):
        return JSONResponse({"error": "owner_or_super_admin_only"}, status_code=403)
    dry = (request.query_params.get("dry_run") or "").lower() in ("1", "true", "yes")
    if (request.query_params.get("async") or "").lower() in ("1", "true", "yes"):
        job = _start_job(base, dict(task), requester=email, app=request.app, dry_run=dry)
        return JSONResponse(_job_view(job), status_code=202)
    from neo.web import phoenix
    try:
        # Two model calls + SQLite: off the event loop.
        out = await asyncio.to_thread(phoenix.phoenix, base, dict(task),
                                      requester=email, app=request.app, dry_run=dry)
    except Exception as e:  # noqa: BLE001
        log.exception("phoenix failed task=%s", task_number)
        return JSONResponse({"error": "phoenix_failed", "detail": str(e)[:200]},
                            status_code=500)
    return JSONResponse(out)


# --------------------------------------------------------------------------- #
# Async jobs: the button polls a REAL stage instead of staring at a spinner.   #
# In-process (the Phoenix itself runs in this process), so a restart drops    #
# the job record; the client then gets 404 and shows its error toast, and    #
# the Phoenix is idempotent if they tap again.                                #
# --------------------------------------------------------------------------- #

_JOBS: dict[str, dict] = {}
_JOBS_LOCK = threading.Lock()
_JOB_TTL_SECS = 15 * 60


def _prune(now: float) -> None:
    for jid in [j for j, v in _JOBS.items()
                if v["state"] != "running" and now - v["updated"] > _JOB_TTL_SECS]:
        _JOBS.pop(jid, None)


def _job_view(job: dict) -> dict:
    from neo.web import phoenix
    keys = [k for k, _ in phoenix.STAGES]
    stage = job["stage"]
    idx = keys.index(stage) if stage in keys else -1
    done = keys if job["state"] == "done" else keys[:max(idx, 0)]
    out = {
        "job": job["id"], "task_number": job["task_number"], "state": job["state"],
        "stage": stage, "stage_index": idx, "done": done,
        "stages": [{"key": k, "label": label} for k, label in phoenix.STAGES],
        "elapsed_ms": int(((job["finished"] or time.time()) - job["started"]) * 1000),
    }
    if job["state"] == "done":
        out["result"] = job["result"]
    elif job["state"] == "error":
        out["error"] = job["error"]
    return out


def _start_job(base, task: dict, *, requester: str, app, dry_run: bool) -> dict:
    from neo.web import phoenix
    tn = int(task["task_number"])
    now = time.time()
    with _JOBS_LOCK:
        _prune(now)
        # A double tap joins the running job instead of racing a second one.
        for j in _JOBS.values():
            if (j["task_number"] == tn and j["state"] == "running"
                    and j["dry_run"] == dry_run):
                return j
        job = {"id": uuid.uuid4().hex, "task_number": tn, "requester": requester,
               "dry_run": dry_run, "state": "running", "stage": phoenix.STAGES[0][0],
               "started": now, "updated": now, "finished": None,
               "result": None, "error": None}
        _JOBS[job["id"]] = job

    def progress(key: str) -> None:
        with _JOBS_LOCK:
            job["stage"] = key
            job["updated"] = time.time()

    def run() -> None:
        try:
            out = phoenix.phoenix(base, task, requester=requester, app=app,
                                  dry_run=dry_run, progress=progress)
            upd = {"state": "done", "result": out}
        except Exception as e:  # noqa: BLE001
            log.exception("phoenix job failed task=%s", tn)
            upd = {"state": "error",
                   "error": {"error": "phoenix_failed", "detail": str(e)[:200]}}
        finally:
            try:
                _forget_task_list()
            except Exception:  # noqa: BLE001
                pass
        with _JOBS_LOCK:
            job.update(upd)
            job["finished"] = job["updated"] = time.time()

    # A plain thread, like the sync path's to_thread: two model calls + SQLite.
    threading.Thread(target=run, name=f"phoenix-{tn}", daemon=True).start()
    return job


@router.get("/tasks/{task_number}/phoenix/jobs/{job_id}")
def api_task_phoenix_job(task_number: int, job_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    email = (user.get("email") or "").strip().lower()
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        view = _job_view(job) if job else None
        mine = bool(job) and job["requester"] == email and job["task_number"] == task_number
    if not view or not mine:
        return _not_found()
    return JSONResponse(view, headers={"Cache-Control": "no-store"})


@router.get("/tasks/{task_number}/health")
def api_task_health(task_number: int, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    base = request.app.state.store
    base = getattr(base, "_base", base)
    task = base.get_task(task_number)
    email = (user.get("email") or "").strip().lower()
    if not task or not (_can_access(task, request) or _is_super_admin(email, base)):
        return _not_found()
    from neo.web import phoenix
    h = phoenix.thread_health(base, dict(task))
    h["successor"] = phoenix.successor_of(base, task_number)
    h["parent"] = phoenix.parent_of(base, task_number)
    h["can_phoenix"] = _may_phoenix(task, request, email, base)
    if h["parent"]:
        pm = phoenix.postmortem_for_child(base, task_number) or {}
        h["postmortem"] = {k: pm.get(k) for k in ("upset", "liked", "keep_doing",
                                                  "dont", "first_work_item")}
    return JSONResponse(h, headers={"Cache-Control": "no-store"})


def register_router(app) -> None:
    app.include_router(router)
