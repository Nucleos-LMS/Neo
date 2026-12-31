"""Run an app's stored script — loopback for Neo's turns, session-authed for
the app UI. The sandbox is app_runner's; this route only decides WHO is asking
and hands back what the run produced (result, cards, log, denied egress).

Why the run is launched from THIS process: it holds the run's egress proxy and
browser relay, and it is the one that may start the sandbox unit: directly when
it runs as root, else through the root-owned launcher (neo.domain.app_launch).
Neo's sessions reach it over loopback, the same way the draft broker works. The
script itself runs as the dedicated sandbox user, seeing nothing of this process.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import sys
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from neo.core import safe_files
from neo.web.browser_broker_glue import from_turn

log = logging.getLogger("neo.web.apps_run")
router = APIRouter()


def _is_local(request: Request) -> bool:
    host = (request.client.host if request.client else "") or ""
    if host not in ("127.0.0.1", "::1"):
        return False
    for h in ("x-forwarded-for", "x-forwarded-host", "x-real-ip", "forwarded"):
        if request.headers.get(h):
            return False
    return True


def _payload(res) -> dict:
    from neo.domain import app_runner  # noqa: WPS433
    return app_runner.public_result(res)


def _approved_files(task: dict | None, names) -> list[str]:
    """Resolve the caller's file NAMES against this task's own attachments.

    Names, never paths. The caller is a turn, and a turn that could name
    ``<creds dir>/…`` would be handing a sandboxed
    script a credential to upload somewhere. So the only files an app can be
    given are the ones already attached to the task the run belongs to — the
    same files the human can see in the thread, which is what makes "a file
    a human approved" true rather than aspirational.
    """
    if not names:
        return []
    if not isinstance(names, list) or len(names) > 25:
        raise ValueError("files must be a list of at most 25 attachment names")
    if not task:
        raise ValueError("files need a task — they come from its attachments")
    from neo.web.routes.tasks import _resolve_workspace  # lazy: avoids a cycle

    base = _resolve_workspace(dict(task)) / "attachments"
    out: list[str] = []
    for n in names:
        name = os.path.basename(str(n or "").strip())
        if not name or name.startswith("."):
            raise ValueError(f"{n!r} is not an attachment name")
        try:
            safe_files.open_read(base / name).close()
        except OSError:
            raise ValueError(f"no attachment {name!r} on this task") from None
        out.append(str(base / name))
    return out


async def _run(slug: str, *, requester: str | None, task_number: int | None,
               params: dict, device_host: str | None, files: list[str] | None = None,
               device_id: str | None = None):
    from neo.domain import app_runner  # noqa: WPS433
    return await asyncio.to_thread(
        app_runner.run, slug, requester=requester, task_number=task_number,
        params=params, device_host=device_host, device_id=device_id, files=files)


def _read_file(path: str) -> bytes:
    """The turn can swap the file for a link after the check, so look again."""
    with safe_files.open_read(Path(path)) as f:
        return f.read()


@router.post("/internal/apps/run")
async def internal_run(request: Request):
    """From a turn (tools/app_run.py). Body: {slug, task_number, params, device_host, device}.
    Answers like /internal/turn/send: the run's outcome is in ``result`` once sent.

    ``device`` pins the run to one paired machine (device_id or label); omit it
    and the app's own record decides, which is where a browser_session app's
    device belongs.
    The requester comes from the turn's token, never from the body, so a turn
    cannot run as someone else."""
    if not _is_local(request):
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    slug = str((body or {}).get("slug") or "").strip()
    tn = (body or {}).get("task_number")
    if not slug or not isinstance(tn, int):
        return JSONResponse({"ok": False, "error": "slug and task_number required"}, status_code=400)
    store = request.app.state.store
    base = store._base if hasattr(store, "_base") else store
    task = base.get_task(tn)
    if not task:
        return JSONResponse({"ok": False, "error": "task_not_found"}, status_code=404)
    # The turn's token decides whose task this is — not the body.
    from .broker import turn_principal  # noqa: WPS433 — the one check, shared
    _principal, err = turn_principal(request, base, tn)
    if err is not None:
        return err
    # Whose credential and whose device: the TURN's verified requester, from its
    # own token, never whoever posted last in a shared thread. A turn that needs
    # another person's session asks THAT person's turn; it never borrows.
    from neo.core import service_send as S  # noqa: WPS433
    from .service_send import _caller  # noqa: WPS433
    try:
        caller = _caller(request)
        if isinstance(caller, JSONResponse):
            return caller
        params = (body or {}).get("params") or {}
        files = [{"name": os.path.basename(p), "data_b64": base64.b64encode(await asyncio.to_thread(
            _read_file, p)).decode()} for p in _approved_files(dict(task), (body or {}).get("files"))]
        # A run uses the person's key, so it asks, unless they gave this app
        # and this script a standing approval (neo/domain/app_sends.py).
        out = await asyncio.to_thread(S.hold, caller, "app.run", {
            "slug": slug, "params": params, "device_host": (body or {}).get("device_host") or None,
            "device": (body or {}).get("device") or None}, files)
    except S.Refused as e:
        return JSONResponse({"ok": False, "error": e.code, "message": str(e)}, status_code=e.status)
    except (ValueError, OSError) as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    log.info("app run slug=%s task=%s requester=%s: %s", slug, tn, caller.requester, out.get("status"))
    return {"ok": True, **out}


def _producer_for(slug: str) -> str:
    """Refreshing a card means running whatever PRODUCES it.

    A stat card's record carries the dashboard spec; the script and the
    ``schedule.writes`` that fill it live on a DIFFERENT record. Refresh ran
    the card's own slug, which has no script, so the button under the number
    could never move it — for anyone, shared or not. Fall through to the
    producer, and only when this record genuinely has no script of its own so
    an app that runs itself is untouched. app_runner still refuses a slug the
    requester may not see, so this redirects WHAT runs, never WHETHER they
    may run it.
    """
    try:
        from neo.domain import app_automations  # noqa: WPS433
        from neo.domain import org_apps  # noqa: WPS433
        if app_automations.get_automation(slug):
            return slug
        producer = (org_apps.card_feed(slug) or {}).get("slug")
    except Exception as e:  # noqa: BLE001 — never turn a lookup into a 500
        log.warning("could not resolve a producer for %s: %s", slug, e)
        return slug
    return producer if isinstance(producer, str) and producer.strip() else slug


def _store_result(slug: str, requester: str, res, stamp) -> None:
    """Land a hand-run's result in the card its record writes to.

    The scheduled tick already does this. Without it here, pressing Refresh
    on a card would re-run the script and then throw the answer away — the
    number would sit unchanged and the button would be a lie.
    """
    if not getattr(res, "ok", False):
        return
    try:
        from neo.web.automations import land_result
        note = land_result(slug, stamp, requester, getattr(res, "result", None))
        if note.startswith("result not stored"):
            log.warning("app %s: %s", slug, note)
    except Exception as e:  # noqa: BLE001 — the run itself still succeeded
        log.warning("app %s ran but its result did not land: %s", slug, e)


@router.post("/api/apps/{slug}/run")
async def api_run(slug: str, request: Request):
    """From the app UI: the signed-in user is the requester."""
    user = request.session.get("user")
    email = (user.get("email") if isinstance(user, dict) else user) or ""
    email = str(email).strip().lower()
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    tn = (body or {}).get("task_number")
    task = None
    if isinstance(tn, int):
        store = request.app.state.store
        base_store = store._base if hasattr(store, "_base") else store
        row = base_store.get_task(tn)
        task = dict(row) if row else None
        # The run is shown in this task and gets its files: only for someone
        # who can open it, and for a turn only the task it works in.
        from neo.web.routes.tasks import _can_access_task  # lazy: avoids a cycle
        own = user.get("_turn_token") if isinstance(user, dict) else None
        if not task or not _can_access_task(task, request) or own not in (None, tn):
            return JSONResponse({"error": "not_found"}, status_code=404)
    try:
        files = _approved_files(task, (body or {}).get("files"))
    except ValueError as e:
        return JSONResponse({"error": "refused", "detail": str(e)}, status_code=400)
    target = _producer_for(slug)
    from neo.domain import org_apps  # noqa: WPS433
    from neo.web.automations import landing_facts  # noqa: WPS433
    stamp = landing_facts(target, email)
    params = dict((body or {}).get("params") or {})
    if (params or files) and from_turn(request):
        from neo.web.turn_routes import card_readers  # noqa: WPS433
        if card_readers((org_apps.get_spec(target) or {}).get("schedule"), email):
            return JSONResponse({"error": "refused", "detail":
                                 "Other people see what this run writes, so a turn can only start "
                                 "it as its schedule does: without params or files."}, status_code=403)
    res = await _run(target, requester=email, task_number=tn,
                     params=params,
                     device_host=(body or {}).get("device_host") or None,
                     device_id=(body or {}).get("device") or None,
                     files=files)
    _store_result(target, email, res, stamp)
    return _payload(res)


@router.get("/api/apps/{slug}/automation")
def api_get_automation(slug: str, request: Request):
    user = request.session.get("user")
    email = str((user.get("email") if isinstance(user, dict) else user) or "").strip().lower()
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    from neo.domain import org_apps  # noqa: WPS433
    # The script source, version history and run records are the app's
    # internals — readable only by someone the app itself is visible to,
    # the same live per-request rule the app-UI host applies. 404 rather
    # than 403 so a slug can't be probed for existence.
    if not org_apps.can_view(slug, email):
        return JSONResponse({"error": "not_found"}, status_code=404)
    from neo.domain import app_automations as store  # noqa: WPS433
    from neo.domain.app_runner import without_paths  # noqa: WPS433
    a = store.get_automation(slug)
    return {"automation": a, "versions": store.list_versions(slug) if a else [],
            "runs": [without_paths({k: v for k, v in r.items() if k != "run_dir"},
                                   str(r.get("run_dir") or ""))
                     for r in store.recent_runs(slug, limit=10)]}


@router.put("/api/apps/{slug}/automation")
async def api_set_automation(slug: str, request: Request):
    user = request.session.get("user")
    email = str((user.get("email") if isinstance(user, dict) else user) or "").strip().lower()
    if not email:
        return JSONResponse({"error": "unauthenticated"}, status_code=401)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    from neo.domain import app_automations as store  # noqa: WPS433
    try:
        out = store.set_automation(slug, str((body or {}).get("source") or ""), actor=email,
                                   kind=str((body or {}).get("kind") or "playwright-python"),
                                   note=str((body or {}).get("note") or ""))
    except ValueError as e:
        return JSONResponse({"error": "refused", "detail": str(e)}, status_code=400)
    return out


def register_router(app) -> None:
    app.include_router(router)
