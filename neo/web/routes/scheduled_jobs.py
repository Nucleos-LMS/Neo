"""``/api/scheduled-jobs`` — Neo's own schedules as a product surface (E1).

``GET  /api/scheduled-jobs``                 every job with its schedule in
                                              words, last run, status, error;
``POST /api/scheduled-jobs/{slug}/enabled``   pause/resume (super admin).

The rows are org-level ops data (which jobs this deployment runs), so any
signed-in user may read them; changing one is changing how Neo behaves for everyone, hence the super-admin gate
shared with self-modification.
"""
from __future__ import annotations

import logging
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from neo.core import units as _units

from .selfmod import _require_super_admin, _user_from_session

log = logging.getLogger("neo.web.scheduled_jobs")
router = APIRouter(prefix="/api")


def _store(request: Request):
    st = request.app.state.store
    return st


def _ago(ts, now: float) -> str | None:
    if not ts:
        return None
    d = max(0, int(now - int(ts)))
    if d < 60:
        return f"{d}s ago"
    if d < 3600:
        return f"{d // 60} min ago"
    if d < 86400:
        return f"{d // 3600} h ago"
    return f"{d // 86400} d ago"


def _shape(job: dict, now: float) -> dict:
    from neo.domain import scheduled_jobs as sj  # noqa: WPS433 — lazy, keeps route import light

    last = job.get("last_run_at")
    status = job.get("last_status")
    if not job.get("enabled", True):
        state = "paused"
    elif last is None:
        state = "never"
    elif status == "ok":
        # A job whose last run is older than two intervals is not running.
        stale = now - int(last) > 2 * int(job.get("every_secs") or 0) + 60
        state = "stale" if stale else "ok"
    else:
        state = status or "error"
    return {
        "slug": job["slug"],
        "display_name": job.get("display_name") or job["slug"],
        "schedule": sj.schedule_label(job),
        "enabled": bool(job.get("enabled", True)),
        "state": state,
        "last_run_at": last,
        "last_run": _ago(last, now),
        "last_status": status,
        "last_duration_ms": job.get("last_duration_ms"),
        "last_error": job.get("last_error"),
        "next_run_at": job.get("next_run_at"),
        "origin": job.get("origin"),
    }


@router.get("/scheduled-jobs")
def api_list_scheduled_jobs(request: Request):
    if not _user_from_session(request):
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        from neo.domain import scheduled_jobs as sj  # noqa: WPS433

        store = _store(request)
        sj.ensure_seeded(store)
        now = time.time()
        jobs = [_shape(j, now) for j in store.list_scheduled_jobs()]
    except Exception as e:  # noqa: BLE001 — the tab must render
        log.warning("scheduled-jobs: list failed", exc_info=True)
        return JSONResponse({"jobs": [], "error": f"{type(e).__name__}"}, status_code=502)
    return JSONResponse({"jobs": jobs, "runner": _units.unit("sessions")})


@router.post("/scheduled-jobs/{slug}/enabled")
async def api_set_scheduled_job_enabled(slug: str, request: Request):
    email, err = _require_super_admin(request)
    if err is not None:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    enabled = bool(body.get("enabled", True)) if isinstance(body, dict) else True
    from ..turn_auth import from_turn
    if enabled and from_turn(request.session.get("user")):
        # A running task may pause a job, as it may stop anything. Turning one on
        # makes it run for everybody from then on: a person does that.
        return JSONResponse({"error": "human_tap_only",
                             "detail": "Only a super admin can switch this on, not a running task."},
                            status_code=403)
    store = _store(request)
    if not store.set_scheduled_job_enabled(slug, enabled, actor=email):
        return JSONResponse({"error": "not_found"}, status_code=404)
    log.info("scheduled-jobs: %s %s by %s", slug, "resumed" if enabled else "paused", email)
    job = store.get_scheduled_job(slug)
    return JSONResponse({"ok": True, "job": _shape(job, time.time()) if job else None})


def register_router(app) -> None:
    app.include_router(router)
