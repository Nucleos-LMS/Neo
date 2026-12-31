"""The web app's side of the ONE browser path.

``neo.domain.browser_broker`` holds the rules and the file-backed state; this
module applies them where the web app touches a browser:

* ``step_gate`` / ``step_after`` around every pane step a TURN takes
  (``POST /api/browser-pane/<task>/act``): the 3-strikes stop and its
  needs-you card, the signed-in tab protection on reload/goto, and the
  "visible step clears a script block" rule;
* ``sync_tick`` in the pane's dead-hand loop (every 60s): every tab a lease
  registered is put into the thread's tab list (so the pane shows each page
  and popup of an app run), and the lifecycle sweep closes what it says to;
* ``device_command_gate`` on the device command route.

Every function here is best-effort around the broker's STATE (a broken
store must not take the pane down) but a refusal, once decided, is final.
"""
from __future__ import annotations

import logging
import time
from typing import Any, Awaitable, Callable, Optional

from neo.domain import browser_broker as bb

log = logging.getLogger(__name__)

# The pane-list origins whose url/title the BROKER is the source of (a lease's
# pages and popups). Every other origin is described by the pane session.
BROKER_ORIGINS = ("app_run", "app_popup")


def from_turn(request: Any) -> bool:
    """True when this request is a turn's (or a detached job's) token, not a
    person's own session — a token is never a tap."""
    try:
        user = (getattr(request, "session", None) or {}).get("user") or {}
    except Exception:  # noqa: BLE001
        return False
    return isinstance(user, dict) and (user.get("_turn_token") is not None or bool(user.get("_job_cred")))


def step_gate(request: Any, task: int, who: str, tab: Optional[str],
              body: dict) -> Optional[tuple[int, dict]]:
    """``(status, body)`` to refuse this step, or None to let it run."""
    if not tab or not from_turn(request):
        return None
    try:
        why = bb.step_allowed(task, tab)
        if why:
            return 409, {"ok": False, "error": "needs_human", "why": why,
                         "msg": "Stop and wait for the human: the needs-you card "
                                "is in the thread."}
        action = str(body.get("action") or "")
        if action == "reload":
            why = bb.protected_act(tab, "reload")
        elif action == "goto":
            why = bb.protected_act(tab, "navigate", str(body.get("url") or ""))
        else:
            why = None
        if why:
            return 409, {"ok": False, "error": "signed_in_tab", "why": why,
                         "msg": "Open a NEW tab for this (action new_tab) or ask the "
                                "human to tap Allow on the pane."}
    except Exception:  # noqa: BLE001
        log.warning("broker step gate failed", exc_info=True)
    return None


def step_after(request: Any, task: int, who: str, tab: Optional[str], body: dict,
               code: int, out: dict, tab_rec: Optional[dict],
               post_card: Callable[[dict], Any]) -> Optional[dict]:
    """Count the step; on the 3rd failure in a row post the needs-you card
    (returned, so the turn can re-emit it). A successful step that lands on
    a site clears that site's script block (a visible step is the retry the
    block asks for). A vault sign-in marks the tab as a signed-in session."""
    if not tab:
        return None
    try:
        action = str(body.get("action") or "")
        ok = code < 400 and (not isinstance(out, dict) or out.get("ok") is not False)
        if tab_rec is not None and bb.get_tab(tab) is None:
            bb.adopt_tab(task=task, requester=who, target_id=tab,
                         surface=("device" if tab_rec.get("runtime") == "desktop"
                                  else "server"),
                         device_id=tab_rec.get("device_id"),
                         url=str((out or {}).get("url") or tab_rec.get("url") or ""))
        if ok and action in ("vault_signin", "vault_fill", "vault_otp"):
            bb.adopt_tab(task=task, requester=who, target_id=tab, surface="device"
                         if (tab_rec or {}).get("runtime") == "desktop" else "server",
                         device_id=(tab_rec or {}).get("device_id"),
                         url=str((out or {}).get("url") or ""), human_session=True)
        if ok and isinstance(out, dict) and out.get("url"):
            bb.update_tab(tab, url=str(out["url"]), title=out.get("title"))
            bb.clear_script_block(who, str(out["url"]), by="visible pane step")
        if not from_turn(request):
            return None
        if action in ("read", "screenshot", "wait"):
            ok = ok or code < 500   # an empty read is not a failed attempt
        if bb.step_result(task, tab, ok):
            card = {"type": "pane", "draft_id": f"stuck-{int(task)}-{tab[:12]}",
                    "task": int(task), "tab": tab,
                    "runtime": (tab_rec or {}).get("runtime"),
                    "device_id": (tab_rec or {}).get("device_id"),
                    "url": str((out or {}).get("url") or (tab_rec or {}).get("url") or "")[:500],
                    "kind": "stuck", "site": bb.site_of((tab_rec or {}).get("url"))[:80],
                    "ask": (f"Neo tried {bb.STEP_FAIL_LIMIT} steps here and each failed. "
                            "Take over in the pane, or tell Neo what to do.")[:200],
                    "title": "Neo is stuck — your turn", "state": "waiting_on_you"}
            bb.mark_review(tab, True)   # waiting on the human: never idle-closed
            try:
                post_card(card)
            except Exception:  # noqa: BLE001
                log.warning("needs-you card post failed", exc_info=True)
            return card
    except Exception:  # noqa: BLE001
        log.warning("broker step accounting failed", exc_info=True)
    return None


def note_human_input(tab: Optional[str], typed: bool = False) -> None:
    """The human's own hand in the pane (a click, a key): the sweep never
    closes this tab while it is recent, and typing marks it signed-in."""
    if not tab:
        return
    try:
        bb.note_human(tab, signed_in=typed)
    except Exception:  # noqa: BLE001
        log.debug("note_human failed", exc_info=True)


def device_command_gate(request: Any, requester: str, device_id: str, cmd: str,
                        pane_open: bool) -> Optional[dict]:
    try:
        why = bb.device_command_refusal(requester, device_id, cmd, from_turn(request),
                                        pane_open=pane_open)
    except Exception:  # noqa: BLE001 — unreadable state: a turn is refused
        why = (f"{cmd} from a turn is refused: the broker could not confirm no "
               "human session is open on that device")
        if not from_turn(request):
            why = None
    if why:
        return {"ok": False, "error": "human_tap_required", "why": why}
    return None


async def sync_tick(tabs_mod: Any, close: Callable[[int, str, str, str], Awaitable[bool]],
                    close_unlisted: Callable[[dict], Awaitable[bool]],
                    broadcast: Callable[[int, str], Awaitable[None]],
                    now: Optional[float] = None,
                    look: Optional[Callable[[list[dict]], Awaitable[dict]]] = None
                    ) -> dict:
    """One pass: register every open broker tab into its thread's pane list,
    drop every tab the broker has closed from it, clear the record of tabs on
    Neo's own page that are gone or elsewhere by now, then close whatever the
    lifecycle sweep returns. Never a tab that shows Neo: a person took it
    there. ``look``: what these tabs show now, by id ({} when one is gone, None
    when its device does not say), with one connection per device."""
    out = {"registered": 0, "closed": 0, "dropped": 0}
    touched: set[tuple[int, str]] = set()
    try:
        for t in bb.open_tabs():
            task, who = t.get("task"), t.get("requester") or ""
            if not task or not who:
                continue
            have = tabs_mod.get(int(task), who, t["id"])
            if have is not None:
                # An app run's tab: the broker learns its URL as it navigates
                # and the pane follows — url AND title together, off the same
                # record. A tab the PANE owns (its own, a popup it followed, a
                # handed-off one) is the pane's to describe: the broker's copy
                # lags (it only hears a turn's steps), and copying it over
                # paired one page's URL with another page's title.
                if have.get("origin") in BROKER_ORIGINS and t.get("url") and (
                        have.get("url") != t["url"]
                        or have.get("title") != (t.get("title") or "")):
                    tabs_mod.update(int(task), t["id"], url=t["url"],
                                    title=t.get("title") or "")
                    touched.add((int(task), who))
                continue
            rec = tabs_mod.register(
                int(task), who, t["id"], platform=None,
                runtime=("desktop" if t.get("surface") == "device" else
                         "home_vm" if t.get("surface") == "vm" else "server"),
                device_id=t.get("device_id"), url=t.get("url") or "",
                title=t.get("title") or "",
                origin=("app_popup" if t.get("popup") else "app_run"), current=False)
            if rec is not None:
                out["registered"] += 1
                touched.add((int(task), who))
        # a tab the broker closed (lease end, a dead run's cleanup, destroyed)
        # leaves the pane's list too: the pane never shows a dead tab
        for t in (bb.snapshot().get("tabs") or {}).values():
            task, who = t.get("task"), t.get("requester") or ""
            if not t.get("closed") or not task or not who:
                continue
            if tabs_mod.get(int(task), who, t["id"]) is not None:
                tabs_mod.forget(int(task), t["id"], f"broker_{t.get('closed_why') or 'closed'}")
                out["dropped"] += 1
                touched.add((int(task), who))
    except Exception:  # noqa: BLE001
        log.warning("broker sync failed", exc_info=True)
    due: list[dict] = []
    seen: dict[str, Optional[dict]] = {}
    try:
        due = bb.sweep(now=now, mem_pressure=bb.memory_pressure())
        on_neo = bb.neo_tabs_open()
        ask = {t["id"]: t for t in (*due, *on_neo) if t.get("surface") == "device"}
        drove = bb.drove_tabs() if ask else []    # those devices are asked anyway
        on = {t.get("device_id") for t in ask.values()}
        drove = [t for t in drove if t.get("device_id") in on]
        ask = {**{t["id"]: t for t in drove}, **ask}
        if look and ask:
            seen = await look(list(ask.values()))
        for t in on_neo:
            info = seen.get(t["id"])
            if info == {}:
                bb.neo_tab_gone(t["id"])
                bb.tab_closed(t["id"], "gone")
            elif info:
                bb.neo_tab_shows(t["id"], str(info.get("url") or ""))
        bb.looked_at(drove, seen)
    except Exception:  # noqa: BLE001
        log.warning("broker check of tabs on Neo failed", exc_info=True)
    try:
        for t in due:
            info = seen.get(t["id"])
            if info and bb.shows_neo(info.get("url")):
                bb.update_tab(t["id"], url=str(info["url"]), active=False)
                continue
            task, who = t.get("task"), t.get("requester") or ""
            why = f"broker_{t.get('closing') or 'idle'}"
            done = False
            if look and t.get("surface") == "device" and not info:
                pass                              # gone, or it could be on Neo by now
            elif task and tabs_mod.get(int(task), who, t["id"]) is not None:
                done = await close(int(task), who, t["id"], why)
            else:
                done = await close_unlisted(t)
            bb.tab_closed(t["id"], why)
            out["closed"] += int(bool(done))
            if task:
                touched.add((int(task), who))
    except Exception:  # noqa: BLE001
        log.warning("broker sweep failed", exc_info=True)
    for task, who in touched:
        try:
            await broadcast(task, who)
        except Exception:  # noqa: BLE001
            pass
    return out


def stamp() -> float:
    return time.time()
