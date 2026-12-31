"""``/api/vm/<task>/...``: a thread's handle on its requester's home VM.

The HTTP side of ``neo vm`` (tools/neo_vm.py), shaped like
``/api/browser-pane/<task>``: status, tabs (open / switch / close), one
action per call in the thread's OWN tab, an exclusive lease for whole-screen
work, a background pilot, and a human handoff card. The logic lives in
``neo.domain.vm_pool``; this file is auth and wire format.

WHO. The caller is the session user: a person's browser, a turn token, or a
job credential (``job_credential.allowed`` admits ``/api/vm/<its task>``).
The VM is always the CALLER's own (vm_pool picks only from devices they own),
so one requester never reaches another's VM or its signed-in sessions. The
task in the path is who holds tabs and leases: a turn or job token may name
only ITS OWN task (a turn cannot take a lease in another thread's name); a
person may name any task they can open.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import threading
import time
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/vm")

PILOT_MAX_STEPS = 40
_pilots: dict[int, dict] = {}   # task -> running pilot (one per task)
_pilots_lock = threading.Lock()


def _who(request: Request) -> tuple[str | None, int | None]:
    """(caller email, the task their token is bound to or None for a person)."""
    try:
        user = request.session.get("user")
    except Exception:  # noqa: BLE001
        return None, None
    if not isinstance(user, dict):
        return None, None
    email = (user.get("email") or "").strip().lower() or None
    bound = user.get("_turn_token")
    try:
        # isinstance, not `in (True, False)`: 1 == True would unbind task 1.
        bound = None if bound is None or bound == "" or isinstance(bound, bool) else int(bound)
    except (TypeError, ValueError):
        bound = None
    return email, bound


def _gate(request: Request, task: int) -> tuple[str | None, JSONResponse | None]:
    who, bound = _who(request)
    if not who:
        return None, JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)
    if bound is not None:
        if bound != int(task):
            return None, JSONResponse(
                {"ok": False, "error": "wrong_task",
                 "detail": f"this token belongs to task {bound}, not {task}"}, status_code=403)
        return who, None
    try:
        store = request.app.state.store
        row = store.get_task(int(task))
        from .tasks import _can_access_task
        if not row or not _can_access_task(dict(row), request):
            raise LookupError
    except Exception:  # noqa: BLE001
        return None, JSONResponse({"ok": False, "error": "no_such_task"}, status_code=404)
    return who, None


async def _turn_needs_yes(request: Request, who: str, task: int) -> JSONResponse | None:
    """A TURN clicks or types in the home VM only with the person's yes
    (neo.domain.browser_rule). None when it may, or when a person is asking."""
    from ..browser_broker_glue import from_turn
    if not from_turn(request):
        return None
    from neo.domain import browser_rule
    no = await asyncio.to_thread(browser_rule.may_act, request.app.state.store, who, int(task),
                                 [browser_rule.HOME_VM])
    return JSONResponse(no, status_code=409) if no else None


def _fail(e: Exception) -> JSONResponse:
    from neo.domain.home_vm import HomeVMError
    from neo.domain.vm_pool import VmRefused
    if isinstance(e, VmRefused):
        body = {"ok": False, "error": str(e)}
        body.update({k: v for k, v in e.extra.items() if v is not None})
        return JSONResponse(body, status_code=e.code)
    if isinstance(e, HomeVMError):
        return JSONResponse({"ok": False, "error": str(e)[:400]}, status_code=502)
    if isinstance(e, (ValueError, TypeError, KeyError)):
        return JSONResponse({"ok": False, "error": f"bad request: {str(e)[:200]}"}, status_code=400)
    log.exception("vm route failed")
    return JSONResponse({"ok": False, "error": "internal error"}, status_code=500)


async def _body(request: Request) -> dict:
    try:
        b = await request.json()
    except Exception:  # noqa: BLE001
        return {}
    return b if isinstance(b, dict) else {}


def _session(who: str, task: int, device: str | None):
    from neo.domain import vm_pool
    return vm_pool.Session(vm_pool.pick(who, device), task)


async def _run(request: Request, task: int, device: str | None, fn):
    """Gate, pick the VM, then ``fn(session)`` in a thread; JSON either way."""
    who, err = _gate(request, task)
    if err:
        return err
    try:
        def work():
            return fn(_session(who, task, device))
        out = await asyncio.to_thread(work)
    except Exception as e:  # noqa: BLE001
        return _fail(e)
    if isinstance(out, JSONResponse):
        return out
    out = dict(out or {})
    out.setdefault("ok", True)
    return out


def _resources(who: str, device_id: str, st: dict, probe: bool) -> dict:
    """Guest memory + windows for one VM. ``probe`` asks the VM
    (agent link, else terminal; cached GUEST_FRESH_SECS); otherwise only the
    last reading this process has, so the pane's 10 s poll never reaches
    the Mac."""
    from neo.domain import home_vm, vm_lease, vm_pool
    guest = None
    if probe:
        vm, why = home_vm.owned_vm(who, device_id)
        guest = vm_pool.guest_health(vm, timeout=15) if vm else {"error": why}
    else:
        guest = vm_pool.cached_guest_health(device_id)
    return {"guest": guest, "owned_windows": len(st.get("tabs") or {}),
            "max_windows": vm_lease.max_windows(),
            "tab_idle_hours": round(vm_lease.idle_secs() / 3600, 2),
            "warning": (guest or {}).get("warning")}


@router.get("/leases")
async def vm_lease_overview(request: Request, health: int = 0):
    """For the pane: every VM of the caller with its lease and tab owners.
    ``?health=1`` (``neo vm leases``) also reads each guest's memory."""
    from neo.domain import vm_lease, vm_pool
    who, _bound = _who(request)
    if not who:
        return JSONResponse({"ok": False, "error": "not_signed_in"}, status_code=401)

    def work():
        rows = []
        for d in vm_pool.devices(who):
            st = vm_lease.state(d["device_id"], who)
            pub = vm_lease.public(st)
            pub.update(device_id=d["device_id"], label=d.get("label"),
                       tabs={w: r.get("task") for w, r in st["tabs"].items()},
                       resources=_resources(who, d["device_id"], st, bool(health)))
            rows.append(pub)
        return rows
    return {"ok": True, "vms": await asyncio.to_thread(work)}


@router.get("/{task}")
async def vm_status(request: Request, task: int, device: str | None = None,
                    health: int = 0):
    """The VM this thread would use, its lease ("in use by task N"), the
    queue and this thread's tabs. No device round trip: cheap to poll."""
    from neo.domain import vm_pool
    who, err = _gate(request, task)
    if err:
        return err
    try:
        pool = await asyncio.to_thread(vm_pool.devices, who)
        if not pool:
            raise vm_pool.VmRefused("No home VM on any of your devices.", 404)
        s = await asyncio.to_thread(_session, who, task, device)
        st = await asyncio.to_thread(s.state)
    except Exception as e:  # noqa: BLE001
        return _fail(e)
    try:
        from neo.domain import vm_lease
        lst = await asyncio.to_thread(vm_lease.state, s.device, who)
        st["resources"] = await asyncio.to_thread(_resources, who, s.device, lst, bool(health))
    except Exception:  # noqa: BLE001 - resources never break a status read
        log.warning("vm status: resources failed", exc_info=True)
    with _pilots_lock:
        p = _pilots.get(int(task))
    st.update(ok=True, devices=[{"device_id": d["device_id"], "label": d.get("label")}
                                for d in pool],
              pilot=({"goal": p["goal"], "since": int(p["since"])} if p else None))
    return st


@router.post("/{task}/ensure")
async def vm_ensure(request: Request, task: int):
    b = await _body(request)
    from neo.domain import vm_pool
    return await _run(request, task, b.get("device"),
                      lambda s: vm_pool.ready(s.vm, force=True) | {"device_id": s.device,
                                                                    "label": s.vm.label})


@router.get("/{task}/tabs")
async def vm_tabs(request: Request, task: int, device: str | None = None):
    return await _run(request, task, device, lambda s: {"tabs": s.tabs()})


@router.post("/{task}/tabs")
async def vm_new_tab(request: Request, task: int):
    b = await _body(request)
    url = str(b.get("url") or "").strip()
    if not url:
        return JSONResponse({"ok": False, "error": "url required"}, status_code=400)
    profile = str(b.get("profile") or "").strip() or None   # None -> scratch
    return await _run(request, task, b.get("device"), lambda s: s.new_tab(url, profile))


@router.post("/{task}/tabs/{tab}/switch")
async def vm_switch(request: Request, task: int, tab: str):
    b = await _body(request)
    return await _run(request, task, b.get("device"), lambda s: s.switch(tab))


@router.delete("/{task}/tabs/{tab}")
async def vm_close(request: Request, task: int, tab: str, device: str | None = None):
    return await _run(request, task, device, lambda s: s.close(tab))


@router.post("/{task}/act")
async def vm_act(request: Request, task: int):
    """One step: ``{"action": screenshot|click|double_click|right_click|type|
    key|scroll|move|drag|goto, "tab"?: id, ...args}``. A screenshot answers
    ``jpeg_b64``. Typed text is never echoed or logged."""
    b = await _body(request)
    action = str(b.pop("action", "") or "")
    tab = str(b.pop("tab", "") or "").strip() or None
    device = b.pop("device", None)
    from neo.domain.browser_rule import VM_FREE
    if action not in VM_FREE:
        who, err = _gate(request, task)
        err = err or await _turn_needs_yes(request, who, task)
        if err:
            return err

    def fn(s):
        out = s.act(action, b, tab)
        jpeg = out.pop("jpeg", None)
        if jpeg is not None:
            out["jpeg_b64"] = base64.b64encode(jpeg).decode()
        if action == "type":
            out["msg"] = f"typed {len(str(b.get('text') or ''))} chars"
        return out
    resp = await _run(request, task, device, fn)
    if action == "type" and isinstance(resp, JSONResponse) and resp.status_code == 502:
        return JSONResponse({"ok": False, "error": "typing failed on the VM"}, status_code=502)
    return resp


@router.post("/{task}/lease")
async def vm_take_lease(request: Request, task: int):
    """Exclusive use of the whole screen: ``{"why", "ttl"?, "wait"?}``. Busy →
    423 naming the holder ("in use by task N") and our place in the queue."""
    b = await _body(request)
    return await _run(request, task, b.get("device"),
                      lambda s: {"lease": s.lease(str(b.get("why") or "")[:120],
                                                  float(b.get("ttl") or 600),
                                                  float(b.get("wait") or 0))})


@router.post("/{task}/reap")
async def vm_reap(request: Request, task: int):
    """Close stale windows now (``{"dry_run"?: bool}``): a task with no VM
    step for VM_TAB_IDLE_HOURS loses its windows, then the oldest idle ones
    go until VM_MAX_WINDOWS remain. Never a window of a task that holds or
    waits for the lease or stepped in the last 10 minutes."""
    b = await _body(request)
    from neo.domain import vm_pool
    return await _run(request, task, b.get("device"),
                      lambda s: vm_pool.reap(s.vm, dry_run=bool(b.get("dry_run"))))


@router.post("/{task}/resize")
async def vm_resize(request: Request, task: int):
    """Restart the VM at the size its Mac warrants (half its RAM, 4..8 GiB;
    half its cores, 2..4). Closes every window; refused while other tasks
    are using the VM. A stopped VM is resized on its next start anyway."""
    b = await _body(request)
    who, err = _gate(request, task)
    if err:
        return err
    try:
        s = await asyncio.to_thread(_session, who, task, b.get("device"))
        await asyncio.to_thread(s.resize_refusal)
    except Exception as e:  # noqa: BLE001
        return _fail(e)
    app = request.app

    def go():
        from .browser_session import _wake_thread
        try:
            out = s.resize()
            text = f"[home VM resize] {s.vm.label}: {out.get('msg')}"
        except Exception as e:  # noqa: BLE001
            log.warning("vm resize failed task=%s", task, exc_info=True)
            text = f"[home VM resize] failed on {s.vm.label}: {str(e)[:400]}"
        try:
            _wake_thread(app, int(task), who, text)
        except Exception:  # noqa: BLE001
            log.warning("vm resize wake failed task=%s", task, exc_info=True)

    threading.Thread(target=go, name=f"vm-resize-{task}", daemon=True).start()
    return JSONResponse({"ok": True, "resize": "started", "device": s.vm.label,
                         "note": "the VM restarts (about 1-2 min); this thread is woken "
                                 "with the result"}, status_code=202)


@router.delete("/{task}/lease")
async def vm_drop_lease(request: Request, task: int, device: str | None = None):
    return await _run(request, task, device, lambda s: {"released": s.unlease()})


# -- vault fill ------------------------------------------------------

VAULT_FIELDS = ("both", "username", "password", "otp")


def _vault_audit(request: Request, task: int, who: str, *, entry: str, field: str,
                 device: str | None, tab: str | None, result: str) -> None:
    """One ``vm_vault_use`` row per VM vault fill, refused ones too (the
    pane's ``job_vault_use``, for every caller). Ids only, never a value."""
    try:
        from neo.web import turn_auth as _ta
        me = None
        try:
            me = _ta.job_of(request)
        except Exception:  # noqa: BLE001
            me = None
        st = getattr(request.app.state, "store", None)
        st = getattr(st, "_base", None) or st
        if st is None or not hasattr(st, "log_turn_audit"):
            return
        job = f" job={me.get('job')} jti={me.get('jti')}" if me else ""
        st.log_turn_audit(
            "vm_vault_use", task_number=int(task), requester=who,
            detail=(f"field={field} entry={entry} device={device or '-'} "
                    f"tab={tab or '-'} result={result}{job}"))
    except Exception:  # noqa: BLE001 - an audit row never fails the step
        log.debug("vm_vault_use audit failed", exc_info=True)


def _vault_plan(entry_id: str, field: str):
    """The keystrokes for ``field``, revealed only when called (after the
    site check). ``both`` = username, Tab, password."""
    from neo.domain.vm_pool import VmRefused
    from . import vault as _vr

    def plan() -> list[tuple[str, str, str]]:
        vault = _vr._vault_module()
        if field == "otp":
            left = 30 - (time.time() % 30)
            if left < 4.0:            # about to roll: type the next one
                time.sleep(left + 0.3)
            return [("type", "otp", vault.totp_now(entry_id))]
        e = vault.reveal(entry_id)
        try:
            if e.get("kind") not in (None, "login"):
                raise VmRefused("not_a_login", 400)
            user, pw = str(e.get("username") or ""), str(e.get("password") or "")
        finally:
            e = None  # noqa: F841 - drop the plaintext
        if field in ("both", "username") and not user:
            raise VmRefused("entry_has_no_username", 400)
        if field in ("both", "password") and not pw:
            raise VmRefused("entry_has_no_password", 400)
        if field == "username":
            return [("type", "username", user)]
        if field == "password":
            return [("type", "password", pw)]
        return [("type", "username", user), ("key", "", "Tab"), ("type", "password", pw)]
    return plan


@router.post("/{task}/vault")
async def vm_vault_fill(request: Request, task: int):
    """Fill a vault secret into THIS thread's VM tab, server-side (``neo vm
    vault-fill`` / ``vault-otp``). ``{"entry_id", "field": both|username|
    password|otp, "tab"?, "device"?, "x"?, "y"?}``.

    Same gates as the pane's vault steps: the entry must be the caller's own
    or shared with them, no guests (``_pane_vault_resolve``), and the tab's
    page -- its REAL address, read from the VM browser's address bar -- must
    be on one of the entry's sites (``_vault_site_refusal``; an entry with no
    site is refused). Then it clicks the field (``x``/``y``, default: where
    the pointer is) and types. Answers ``{ok, filled: [fields]}``: never a
    value, and the text is never logged. Every attempt writes an audit row."""
    from neo.domain.home_vm import HomeVMError
    from neo.domain.vm_pool import VmRefused
    from .browser_session import _pane_vault_resolve, _vault_site_refusal
    b = await _body(request)
    who, err = _gate(request, task)
    if err:
        return err
    if no := await _turn_needs_yes(request, who, task):   # it clicks where it is told to
        return no
    field = str(b.get("field") or "both").strip().lower()
    if field not in VAULT_FIELDS:
        return JSONResponse({"ok": False, "error": f"field is one of {', '.join(VAULT_FIELDS)}"},
                            status_code=400)
    action = "vault_otp" if field == "otp" else "vault_fill"
    probe = {"action": action, "entry_id": str(b.get("entry_id") or "").strip()}
    tab = str(b.get("tab") or "").strip() or None
    device = b.get("device")
    audit = dict(entry=probe["entry_id"][:80] or "-", field=field, device=device, tab=tab)
    refusal = _pane_vault_resolve(request, who, probe, int(task))
    if refusal is not None:
        _vault_audit(request, task, who, result="refused:entry", **audit)
        return refusal
    eid = probe["_vault_entry"]
    audit["entry"] = eid
    at = None
    if b.get("x") is not None or b.get("y") is not None:
        try:
            at = (int(b["x"]), int(b["y"]))
        except (KeyError, TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "x and y go together, as integers"},
                                status_code=400)

    class _At:   # what _vault_site_refusal reads: the page's url
        def __init__(self, url: str):
            self.url = url

    def check(url: str) -> str | None:
        why = _vault_site_refusal(_At(url), eid, action, human_tap=False)
        if why is not None:
            log.warning("vm vault fill refused: %s (entry %s task %s)", why, eid, task)
        return why

    def work():
        s = _session(who, task, device)
        audit["device"] = s.device
        return s.fill_secret(tab, check, _vault_plan(eid, field), at)
    try:
        out = await asyncio.to_thread(work)
    except VmRefused as e:
        _vault_audit(request, task, who, result=f"refused:{e.extra.get('refused') or e.code}",
                     **audit)
        return _fail(e)
    except HomeVMError:
        _vault_audit(request, task, who, result="failed:vm", **audit)
        return JSONResponse({"ok": False, "error": "vault fill failed on the VM"},
                            status_code=502)
    except Exception as e:  # noqa: BLE001 - the type only: a message could echo input
        _vault_audit(request, task, who, result=f"failed:{type(e).__name__}", **audit)
        log.warning("vm vault fill failed task=%s entry=%s: %s", task, eid, type(e).__name__)
        return JSONResponse({"ok": False, "error": f"vault fill failed ({type(e).__name__})"},
                            status_code=500)
    filled = [str(f) for f in out.get("filled") or []]
    _vault_audit(request, task, who, result="ok:" + "+".join(filled), **audit)
    log.info("vm vault fill: entry %s task %s by %s filled=%s", eid, task, who, filled)
    return {"ok": bool(out.get("ok")), "filled": filled, "tab": out.get("tab")}


# -- human handoff -------------------------------------------------------------

def handoff_card(s, task: int, *, ask: str, url: str = "", site: str = "",
                 kind: str = "signin", tab: str | None = None,
                 state: str = "waiting_on_you") -> dict[str, Any]:
    """The "pane" card (cards/pane.md) aimed at a home VM tab: one tap opens
    the pane on THIS VM at this step."""
    did = f"vm-{int(task)}-{s.device}"
    return {"type": "pane", "draft_id": did, "task": int(task), "tab": tab,
            "runtime": "home_vm", "device_id": s.device, "device": s.vm.label,
            "url": url[:500], "kind": kind, "site": site[:80], "ask": ask[:200],
            "title": f"Your turn on {site or 'the home VM'}"[:80], "state": state}


def _announce(app: Any, who: str, task: int, card: dict) -> dict:
    from .browser_session import _notify_wall, _post_pane_card
    posted = False
    try:
        posted = _post_pane_card(app, int(task), card)
    except Exception:  # noqa: BLE001
        log.warning("vm handoff card post failed task=%s", task, exc_info=True)
    note = _notify_wall(app, int(task), who, card)
    return {"card_posted": posted, **note}


@router.post("/{task}/handoff")
async def vm_handoff(request: Request, task: int):
    """A step needs the human (password, 2SV, captcha): post the pane card for
    this VM into the thread and push + bell the requester. ``{"ask", "url"?,
    "site"?, "tab"?}``. The card is also returned for the turn to re-emit."""
    b = await _body(request)
    who, err = _gate(request, task)
    if err:
        return err
    try:
        s = await asyncio.to_thread(_session, who, task, b.get("device"))
        tab = str(b.get("tab") or "").strip() or None
        if tab:
            await asyncio.to_thread(s.switch, tab)
        else:
            mine = s.state().get("my_tabs") or []
            if mine:
                tab = mine[0]
                await asyncio.to_thread(s.switch, tab)
    except Exception as e:  # noqa: BLE001
        return _fail(e)
    card = handoff_card(s, task, ask=str(b.get("ask") or "Neo needs you for this step."),
                        url=str(b.get("url") or ""), site=str(b.get("site") or ""),
                        kind=str(b.get("kind") or "signin")[:20], tab=tab)
    sent = await asyncio.to_thread(_announce, request.app, who, task, card)
    return {"ok": True, "card": card, **sent}


# -- pilot ----------------------------------------------------------------------

@router.post("/{task}/pilot")
async def vm_pilot(request: Request, task: int):
    """Drive this thread's VM tab toward ``goal`` in the background:
    ``{"goal", "url"?, "tab"?, "profile"?, "max_steps"?}`` (``profile`` names
    the Chromium profile for the tab opened at ``url``; default scratch). Takes the exclusive lease for
    the run (other threads queue, seeing "in use by task N"), answers 202 at
    once and wakes this thread with the outcome. A step that needs a person
    posts the handoff card and keeps the lease (why: waiting on you) so
    nothing moves the screen under them; the thread releases it after."""
    b = await _body(request)
    who, err = _gate(request, task)
    if err:
        return err
    goal = str(b.get("goal") or "").strip()[:500]
    if not goal:
        return JSONResponse({"ok": False, "error": "goal required"}, status_code=400)
    if no := await _turn_needs_yes(request, who, task):
        return no
    from ..browser_broker_glue import from_turn
    by_turn = from_turn(request)

    def yes_ended() -> str | None:
        """Asked before every step of a turn's run: the yes has an end, the run does not."""
        from neo.domain import browser_rule
        no = browser_rule.may_act(request.app.state.store, who, int(task), [browser_rule.HOME_VM])
        return "the person's yes for the home VM has ended; they were asked again" if no else None

    with _pilots_lock:
        if int(task) in _pilots:
            return JSONResponse({"ok": False, "error": "pilot_running"}, status_code=409)
    try:
        s = await asyncio.to_thread(_session, who, task, b.get("device"))
        await asyncio.to_thread(s.lease, f"pilot: {goal[:80]}", 900.0, float(b.get("wait") or 0))
    except Exception as e:  # noqa: BLE001
        return _fail(e)
    run = {"goal": goal, "since": time.time()}
    with _pilots_lock:
        _pilots[int(task)] = run
    app = request.app
    steps = max(1, min(int(b.get("max_steps") or 30), PILOT_MAX_STEPS))
    url = str(b.get("url") or "").strip()
    tab = str(b.get("tab") or "").strip() or None
    profile = str(b.get("profile") or "").strip() or None

    def go():
        from neo.domain import home_vm, vm_windows
        from .browser_session import _wake_thread
        keep_lease = False
        try:
            target = tab
            if url and not target:
                target = s.new_tab(url, profile)["tab"]
            elif not target:
                target = (s.state().get("my_tabs") or [None])[0]
            if target:
                s.switch(target)
            out = home_vm.pilot(s.vm, goal, requester=who, max_steps=steps,
                                interrupt=yes_ended if by_turn else None)
            vm_windows.forget_focus(s.device)
            if out.get("needs_human"):
                keep_lease = True
                s.lease("waiting on you: " + out.get("text", "")[:60], 900.0, 0)
                card = handoff_card(s, task, ask=out.get("text") or "Neo needs you here.",
                                    tab=target, kind="pilot")
                _announce(app, who, task, card)
                text = ("[home VM pilot] stopped for a person: "
                        f"{out.get('text', '')[:600]}\nThe pane card for the VM is posted and "
                        "the requester was notified. The VM stays leased to this thread; "
                        "after they finish, check with `neo vm screenshot` and release with "
                        "`neo vm unlease`.")
            else:
                text = (f"[home VM pilot] {'done' if out.get('ok') else 'stopped'} after "
                        f"{out.get('steps')} steps on {s.vm.label}: {out.get('text', '')[:1500]}")
        except Exception as e:  # noqa: BLE001
            log.warning("vm pilot failed task=%s", task, exc_info=True)
            text = f"[home VM pilot] failed: {str(e)[:400]}"
        finally:
            if not keep_lease:
                try:
                    s.unlease()
                except Exception:  # noqa: BLE001
                    log.warning("vm pilot lease release failed", exc_info=True)
            with _pilots_lock:
                _pilots.pop(int(task), None)
        try:
            _wake_thread(app, int(task), who, text)
        except Exception:  # noqa: BLE001
            log.warning("vm pilot wake failed task=%s", task, exc_info=True)

    threading.Thread(target=go, name=f"vm-pilot-{task}", daemon=True).start()
    return JSONResponse({"ok": True, "pilot": "started", "device": s.vm.label,
                         "lease": "held by this task for the run"}, status_code=202)


def _watchdog_note(app: Any):
    """vm_watchdog's thread note: one line into the thread that
    holds the VM's lease, else the thread whose step stalled. A plain
    message, not a turn: nothing is woken for it."""
    def note(device_id: str, task: int | None, who: str | None, text: str) -> None:
        from neo.domain import vm_lease
        target = task
        if who:
            held = vm_lease.holder(device_id, who)
            if held and held.get("task"):
                target = int(held["task"])
        store = getattr(getattr(app, "state", None), "store", None)
        if store is None or not target:
            return
        store.append_vulcan_message(task_number=int(target), author="echo",
                                    source="vulcan", body=text[:400],
                                    now=int(time.time()))
    return note


def register_router(app) -> None:
    app.include_router(router)
    from neo.domain import vm_watchdog
    vm_watchdog.WATCHDOG.notifier = _watchdog_note(app)
