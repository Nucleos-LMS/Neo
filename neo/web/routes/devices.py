"""Device sharing API (``/api/devices``) — Phase G of the identity model.

Devices (desktop-bridge boxes) are PERSONAL-mode resources: owned by whoever
registered them, DEFAULT PRIVATE, shareable per-person. This router is the
management surface behind the "My devices" section on /integrations:

  * ``GET  /api/devices``                    — devices visible to the caller
    (owned, with their share lists; plus shared-with-me, read-only);
  * ``POST /api/devices/{id}/share``         — owner-only: grant an email
    (guests allowed by design — sharing a box with an external collaborator
    like sam.personal@example.com is exactly the intended case);
  * ``POST /api/devices/{id}/revoke``        — owner-only: remove a grant.

Enforcement of USE lives at the runtime choke point
(``neo.core.devices.pick_device`` via routes/browser_session.py) — this
router only manages grants.
"""
from __future__ import annotations

import logging
import sys
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import _user_from_session

router = APIRouter(prefix="/api/devices")
log = logging.getLogger("neo.web.devices")


def _devices():
    from neo.core import devices  # noqa: WPS433
    return devices


def _require_user(request: Request):
    user = _user_from_session(request)
    if not user:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    return user, None


def _caller_email(user) -> str:
    return (user.get("email") or "").strip().lower()


def _is_owner(dv, device_id: str, email: str) -> bool:
    row = dv.get_device(device_id)
    if not row:
        return False
    return row.get("owner_email") == (dv._canon(email) or email)  # noqa: SLF001


def _is_super(request: Request, email: str) -> bool:
    """DB-backed super-admin check (same rule as /api/org)."""
    try:
        row = request.app.state.store.get_user(email) or {}
    except Exception:  # noqa: BLE001 — absent row = not super
        return False
    return (row.get("role") or "").strip().lower() in ("super_admin", "owner")


@router.get("")
def list_devices(request: Request):
    user, err = _require_user(request)
    if err:
        return err
    dv = _devices()
    me = _caller_email(user)
    out = []
    for d in dv.visible_devices(me):
        item = {
            "device_id": d["device_id"],
            "label": d["label"],
            "owner_email": d["owner_email"],
            "online": d["online"],
            "bridge_ready": bool(d.get("bridge_ready")),
            "owned": d["owned"],
            "last_seen": d.get("last_seen"),
        }
        if d["owned"]:
            item["shares"] = dv.list_shares(d["device_id"])
            item["permissions"] = _ctl().permissions(d["device_id"])
        out.append(item)
    return {"devices": out, "default": "private",
            "permission_catalog": _ctl().describe(),
            "note": "Devices are private to their owner by default; grants "
                    "are per-person and revocable."}


@router.post("/{device_id}/share")
async def share(device_id: str, request: Request):
    user, err = _require_user(request)
    if err:
        return err
    from neo.domain import share_cards as _sc
    if _sc.is_turn_request(user):
        # Granting access is the owner's tap on a share card, never a turn's
        # own call.
        return JSONResponse({"error": "share_needs_owner_card",
                             "detail": _sc.TURN_SHARE_REFUSAL}, status_code=403)
    dv = _devices()
    me = _caller_email(user)
    if not _is_owner(dv, device_id, me):
        return JSONResponse({"error": "owner_only"}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    email = str((body or {}).get("email") or "").strip().lower()
    if "@" not in email:
        return JSONResponse({"error": "invalid_email"}, status_code=422)
    if not dv.share_device(device_id, email, shared_by=me):
        return JSONResponse({"error": "share_failed"}, status_code=500)
    log.info("device %s shared with %s by %s", device_id, email, me)
    return {"ok": True, "shares": dv.list_shares(device_id)}


@router.post("/{device_id}/revoke")
async def revoke(device_id: str, request: Request):
    user, err = _require_user(request)
    if err:
        return err
    dv = _devices()
    me = _caller_email(user)
    if not _is_owner(dv, device_id, me):
        return JSONResponse({"error": "owner_only"}, status_code=403)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    email = str((body or {}).get("email") or "").strip().lower()
    dv.revoke_device_share(device_id, email)
    log.info("device %s share revoked for %s by %s", device_id, email, me)
    return {"ok": True, "shares": dv.list_shares(device_id)}


@router.delete("/{device_id}")
def unpair(device_id: str, request: Request):
    """Unpair a device: drop its registry row and every share of it.

    Ported from prod (DELETE /api/desktop/devices/{label}) with the
    authorization fixed. Prod keyed on the human LABEL and only asked "is
    anyone signed in?", so any signed-in user could unpair anybody's box —
    the same forgery shape Phase G closed for device selection. Here it is
    keyed on device_id and restricted to the OWNER (or a super-admin, who can
    clean up a box whose owner has left).
    """
    user, err = _require_user(request)
    if err:
        return err
    dv = _devices()
    me = _caller_email(user)
    if not (_is_owner(dv, device_id, me) or _is_super(request, me)):
        return JSONResponse({"error": "owner_only"}, status_code=403)
    removed = dv.delete_device(device_id)
    log.info("device %s unpaired by %s (rows=%s)", device_id, me, removed)
    return {"ok": True, "removed": removed}


# --- per-device permissions + remote commands --------

def _ctl():
    _devices()  # puts the repo on sys.path
    from neo.core import device_control  # noqa: WPS433
    return device_control


def _owned_or_403(request: Request, device_id: str):
    user, err = _require_user(request)
    if err:
        return None, None, err
    dv = _devices()
    me = _caller_email(user)
    if not dv.get_device(device_id):
        return None, None, JSONResponse({"error": "not_found"}, status_code=404)
    return me, _is_owner(dv, device_id, me), None


@router.post("/{device_id}/permissions")
async def set_permission(device_id: str, request: Request):
    """Body ``{"permission": "terminal", "enabled": true}``. Owner turns
    anything on or off; a super admin may only turn things off."""
    me, owner, err = _owned_or_403(request, device_id)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    perm = str((body or {}).get("permission") or "")
    enabled = bool((body or {}).get("enabled"))
    from ..turn_auth import from_turn
    if enabled and from_turn(_user_from_session(request)):
        return JSONResponse({"error": "human_tap_only",
                             "detail": "Only the owner can switch this on."}, status_code=403)
    ctl = _ctl()
    try:
        perms = ctl.set_permission(device_id, perm, enabled, actor=me,
                                   actor_is_owner=owner,
                                   actor_is_super=_is_super(request, me))
    except ctl.PermissionRefused as e:
        return JSONResponse({"error": str(e)}, status_code=403)
    log.warning("device %s permission %s -> %s by %s", device_id, perm, enabled, me)
    return {"ok": True, "permissions": perms}


@router.post("/{device_id}/commands")
async def run_command(device_id: str, request: Request):
    """Queue a shell command for the device. Owner only, terminal granted.
    Body ``{"command", "cwd"?, "timeout_secs"?, "as_admin"?, "task_number"?}``."""
    me, owner, err = _owned_or_403(request, device_id)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    body = body if isinstance(body, dict) else {}
    ctl = _ctl()
    try:
        task = body.get("task_number")
        row = ctl.enqueue(device_id, str(body.get("command") or ""), requested_by=me,
                          is_owner=owner, cwd=(str(body["cwd"]) if body.get("cwd") else None),
                          timeout_secs=body.get("timeout_secs"),
                          as_admin=bool(body.get("as_admin")),
                          task_number=(int(task) if str(task or "").isdigit() else None))
    except ctl.PermissionRefused as e:
        return JSONResponse({"error": str(e)}, status_code=403)
    log.warning("device %s command %s queued by %s (task=%s admin=%s): %.200s",
                device_id, row["id"], me, row["task_number"], row["as_admin"], row["command"])
    return {"ok": True, "command": row}


@router.get("/{device_id}/commands")
def list_commands(device_id: str, request: Request):
    me, owner, err = _owned_or_403(request, device_id)
    if err:
        return err
    if not owner:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    rows = _ctl().recent(device_id)
    for r in rows:
        r["output"] = (r["output"] or "")[-4000:]
    return {"commands": rows}


@router.get("/{device_id}/commands/{cid}")
def get_command(device_id: str, cid: str, request: Request):
    me, owner, err = _owned_or_403(request, device_id)
    if err:
        return err
    row = _ctl().get(cid)
    if not owner or not row or row["device_id"] != device_id:
        return JSONResponse({"error": "not_found"}, status_code=404)
    return {"command": row}


# --- the home VM as a pane tab ----------------------
# Avery: "give me a way to control the vm in the same browser panes we already
# use like another tab". The pane lists the requester's VMs, long-polls the
# newest frame and posts input; neo.domain.home_vm holds the why (screenshots
# over the terminal, owner only). Typed text is never logged: these handlers
# log the input KIND, and home_vm keeps the text out of device_commands.

VM_FRAME_WAIT_SECS = 2.5


def _home_vm():
    _devices()  # puts the repo on sys.path
    from neo.domain import home_vm  # noqa: WPS433
    return home_vm


@router.get("/home-vm/list")
async def home_vm_list(request: Request):
    import asyncio
    user, err = _require_user(request)
    if err:
        return err
    me = _caller_email(user)
    hv = _home_vm()
    vms = await asyncio.to_thread(hv.vm_devices, me)
    return {"vms": vms}


async def _vm_or_error(request: Request, device_id: str):
    import asyncio
    user, err = _require_user(request)
    if err:
        return None, err
    me = _caller_email(user)
    hv = _home_vm()
    vm, why = await asyncio.to_thread(hv.owned_vm, me, device_id)
    if vm is None:
        code = (404 if why == hv.NO_SUCH_DEVICE
                else 503 if why == hv.LOOKUP_FAILED else 403)
        return None, JSONResponse({"error": why}, status_code=code)
    return vm, None


@router.get("/{device_id}/vm/frame")
async def home_vm_frame(device_id: str, request: Request, after: int = 0):
    """The VM's newest frame as image/jpeg once it is newer than ``after``
    (held up to VM_FRAME_WAIT_SECS). ``X-Frame-Seq`` is the next ``after``;
    204 = nothing new yet; a JSON body with ``error`` = the VM isn't answering
    (the Mac asleep, Neo Desktop closed), with the device's words."""
    import asyncio
    from fastapi.responses import Response
    vm, err = await _vm_or_error(request, device_id)
    if err:
        return err
    st = _home_vm().frame_stream(vm)
    st.touch()
    loop = asyncio.get_event_loop()
    deadline = loop.time() + VM_FRAME_WAIT_SECS
    while True:
        seq, jpeg, error = st.snapshot()
        if seq > after or loop.time() >= deadline:
            break
        await asyncio.sleep(0.04)
    headers = {"X-Frame-Seq": str(seq), "Cache-Control": "no-store"}
    if error and seq > after:
        return JSONResponse({"error": error, "seq": seq}, status_code=502, headers=headers)
    if seq <= after or not jpeg:
        return Response(status_code=204, headers=headers)
    return Response(content=jpeg, media_type="image/jpeg", headers=headers)


@router.post("/{device_id}/vm/input")
async def home_vm_input(device_id: str, request: Request):
    """One input: ``{"kind": "click"|"drag"|"move"|"down"|"up"|"key"|"type"|"scroll"|"open"
    |"clip_set"|"clip_get", ...}``. Coordinates are on the VM screen (1440x900).
    Never logs ``text`` either way: ``clip_get`` answers ``{"ok", "text"}`` to
    the owner and nothing of it is logged or kept (its command row is dropped)."""
    import asyncio
    vm, err = await _vm_or_error(request, device_id)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    if not isinstance(body, dict):
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    hv = _home_vm()
    kind = str(body.get("kind") or "")[:20]
    try:
        out = await asyncio.to_thread(hv.pane_input, vm, body)
    except (hv.HomeVMError, ValueError, TypeError, KeyError) as e:
        msg = str(e)[:300]
        if kind == "type":
            msg = "typing failed on the VM"   # never echo anything near the text
        elif kind == "clip_set" and not isinstance(e, hv.HomeVMError):
            msg = "the VM clipboard refused that text (100 KB at most)"
        log.info("home_vm pane input %s on %s failed", kind, device_id)
        return JSONResponse({"ok": False, "error": msg}, status_code=400)
    hv.frame_stream(vm).touch()
    try:  # the person may have changed the front window: tabs re-focus
        from neo.domain import vm_windows
        vm_windows.forget_focus(device_id)
    except Exception:  # noqa: BLE001
        pass
    if kind == "clip_get":
        return {"ok": True, "text": str(out.get("text") or "")}
    return {"ok": bool(out.get("ok", True))}


# The device side: the desktop app long-polls for its commands and streams
# output back. Device-token authed, like the heartbeat; outbound-only from the
# Mac, so no port opens on the machine.
desktop_router = APIRouter(prefix="/api/desktop/commands")
POLL_HOLD_SECS = 25


def _device_ident(payload) -> dict | None:
    from .browser_session import _auth_device
    if not isinstance(payload, dict):
        return None
    return _auth_device(str(payload.get("secret") or ""))


@desktop_router.post("/poll")
async def desktop_poll(request: Request):
    import asyncio
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400)
    ident = await asyncio.to_thread(_device_ident, payload)  # device file/DB: off the loop
    if ident is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    ctl = _ctl()
    did = ident["device_id"]
    hold = POLL_HOLD_SECS if payload.get("wait", True) else 0
    deadline = asyncio.get_event_loop().time() + hold
    loop = asyncio.get_event_loop()
    while True:
        seen = ctl.generation(did)
        cmds = await asyncio.to_thread(ctl.claim, did)
        if cmds or loop.time() >= deadline:
            break
        # Re-read the queue once a second (a command from another process),
        # but wake within ~50ms when THIS process queues one for the device
        # (the home VM pane's frames and clicks). A dict read per
        # tick, no thread and no DB while it waits.
        tick_end = min(loop.time() + 1.0, deadline)
        while loop.time() < tick_end and ctl.generation(did) == seen:
            await asyncio.sleep(0.05)
    perms = await asyncio.to_thread(ctl.permissions, did)
    return JSONResponse({"ok": True, "commands": cmds, "permissions": perms})


@desktop_router.post("/report")
async def desktop_report(request: Request):
    import asyncio
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400)
    ident = await asyncio.to_thread(_device_ident, payload)  # device file/DB: off the loop
    if ident is None:
        return JSONResponse({"ok": False, "error": "unauthorized"}, status_code=401)
    code = payload.get("exit_code")
    ok = await asyncio.to_thread(
        _ctl().report, ident["device_id"], str(payload.get("id") or ""),
        chunk=str(payload.get("chunk") or ""), done=bool(payload.get("done")),
        exit_code=(int(code) if isinstance(code, (int, float)) else None),
        error=(str(payload.get("error"))[:500] if payload.get("error") else None))
    return JSONResponse({"ok": ok})


def register_router(app) -> None:
    app.include_router(router)
    app.include_router(desktop_router)
