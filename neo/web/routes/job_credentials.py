"""Mint and revoke a detached job's credential.

``POST /api/job-credentials`` — called by ``tools/detach.py launch`` (and
``rearm``) over loopback with the TURN's token, never by a person or a job.
Body ``{"job": "<detach name>", "ttl_s"?: int}``. Answers ``{"token", "jti",
"expires_at", "task_number"}``; the token is bound to the turn's own task and
requester (see ``neo.core.job_credential``). A job credential cannot mint
another one, and guests have no vault, so they get none.

``POST /api/job-credentials/revoke`` — the job's own credential revokes
itself when its command exits (detach ``_run``). Idempotent.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger("neo.web.job_credentials")

router = APIRouter()


def _store(request: Request):
    st = getattr(request.app.state, "store", None)
    return getattr(st, "_base", None) or st


def _audit(request: Request, event: str, task, who, detail: str) -> None:
    try:
        st = _store(request)
        if st is not None:
            st.log_turn_audit(event, task_number=task, requester=who, detail=detail)
    except Exception:  # noqa: BLE001 — an audit row never fails a request
        log.debug("%s audit failed", event, exc_info=True)


@router.post("/api/job-credentials")
async def mint_job_credential(request: Request):
    from neo.core import job_credential as jc
    from neo.web.turn_auth import INJECTED_MARK, JOB_MARK
    user = (getattr(request, "session", None) or {}).get("user") or {}
    if not isinstance(user, dict) or not user.get(INJECTED_MARK):
        return JSONResponse({"ok": False, "error": "turn_token_required"}, status_code=403)
    if user.get(JOB_MARK):
        return JSONResponse({"ok": False, "error": "job_cannot_mint"}, status_code=403)
    who = (user.get("email") or "").strip().lower()
    if (user.get("role") or "").strip().lower() == "guest":
        return JSONResponse({"ok": False, "error": "guest_no_vault"}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    body = body if isinstance(body, dict) else {}
    task = int(user[INJECTED_MARK])
    try:
        out = jc.mint(task, who, str(body.get("job") or ""),
                      ttl_secs=int(body.get("ttl_s") or jc.DEFAULT_TTL_SECS))
    except (TypeError, ValueError) as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    _audit(request, "job_cred_mint", task, who,
           f"job={body.get('job')} jti={out['jti']} exp={out['expires_at']}")
    log.info("job credential minted: task %s job %s jti %s by %s", task,
             body.get("job"), out["jti"], who)  # never the token
    return JSONResponse({"ok": True, "task_number": task, **out})


@router.post("/api/job-credentials/revoke")
def revoke_job_credential(request: Request):
    from neo.core import job_credential as jc
    from neo.web.turn_auth import job_of, INJECTED_MARK
    me = job_of(request)
    if not me:
        return JSONResponse({"ok": False, "error": "job_token_required"}, status_code=403)
    jc.revoke(str(me["jti"]))
    # The job is over: so is its hold on every tab it opened.
    # Kept tabs run out their own short TTL; the pane's ownership sweep
    # closes the rest. Fail-open: the revoke itself already happened.
    released = 0
    try:
        from neo.core import tab_owners as _to
        released = len(_to.release_owner(f"job:{me['jti']}", why="job_ended"))
        if released:
            from neo.web.routes.browser_session import _arm_tab_owner_sweep
            _arm_tab_owner_sweep()
    except Exception:  # noqa: BLE001
        log.warning("tab-owner release on job revoke failed", exc_info=True)
    user = request.session.get("user") or {}
    _audit(request, "job_cred_revoke", user.get(INJECTED_MARK), user.get("email"),
           f"job={me.get('job')} jti={me['jti']} tabs_released={released}")
    return JSONResponse({"ok": True, "revoked": me["jti"], "tabs_released": released})
