"""The tabs a THREAD owns in its right-pane browser.

Avery: "You should be able to know what browser you're opening for me and
which one you're using. So there isn't a mismatch." And: "browser remote
cards need to be tied to threads, a thread can kick off multiple and is
responsible for keeping them alive and closing via a dead hand if thread no
longer wants it after three hours ... there has to be a mechanism to choose
tabs if a thread is using multiple tabs."

Before this the pane picked its tab by GUESSING: the last page in
``context.pages`` on the same registrable domain (bugs/browser-card-opens-
wrong-tab.md) or one whose URL equalled the start link. On a person's real
Chrome that is routinely one of THEIR tabs, or a sibling the thread never
meant. Now every tab Neo opens or adopts for task N is recorded here by its
CDP target id, and every surface (the pane, a connect card, a turn's
pane_act) binds to THAT id. A tab that is gone is reported gone, with the
reason; it is never silently replaced by another tab that happens to match.

Pure, in-memory, no I/O: browser_session.py does the browser work and calls
in here. Same durability as the parked panes it sits next to (a restart
forgets both; the tabs themselves stay open in Chrome).

Each tab: {id, requester, platform, runtime, device_id, url, title, origin,
opened_at, touched_at}. ``platform`` None means "any surface may show it" (a
tab a turn handed off without naming a connect card).
"""
from __future__ import annotations

import os
import time
from typing import Any

DEAD_HAND_DEFAULT_SECS = 3 * 3600  # Avery: "after three hours"

# task -> target id -> record
_TABS: dict[int, dict[str, dict[str, Any]]] = {}
# (task, requester) -> the target id the thread is working in now
_CURRENT: dict[tuple[int, str], str] = {}
# (task, requester) -> the last tab that went away and why, for pane_status
_GONE: dict[tuple[int, str], dict[str, Any]] = {}
# (task, requester, device key) -> the tab the thread is working in ON THAT
# BROWSER (Avery: "different devices may be on different
# urls, history for back button etc, that should be subordinate to device and
# not shared"). Switching the pane to a device shows THIS tab there.
_CURRENT_DEV: dict[tuple[int, str, str], str] = {}


def dev_key(rec: dict[str, Any] | None) -> str:
    """Which browser ``rec`` lives in: ``"desktop:<device_id>"`` for a tab
    in someone's own Chrome, ``"server"`` for this server's Chromium, ``""``
    when unknown. Works on a thread tab record ({runtime, device_id}) and on
    a parked pane entry ({desktop, device_id} or a server context)."""
    if not rec:
        return ""
    if rec.get("desktop") or rec.get("runtime") == "desktop":
        return f"desktop:{rec.get('device_id') or ''}"
    if rec.get("runtime") == "server" or "context" in rec or "page" in rec:
        return "server"
    return ""


def _now() -> float:
    return time.time()


def dead_hand_secs() -> float:
    raw = (os.environ.get("BROWSER_PANE_DEAD_HAND_SECS") or "").strip()
    try:
        val = float(raw) if raw else float(DEAD_HAND_DEFAULT_SECS)
    except ValueError:
        val = float(DEAD_HAND_DEFAULT_SECS)
    return max(val, 0.0)


def clear() -> None:
    _TABS.clear()
    _CURRENT.clear()
    _GONE.clear()
    _CURRENT_DEV.clear()


def register(task: int, requester: str, target_id: str, *,
             platform: str | None = None, runtime: str | None = None,
             device_id: str | None = None, url: str = "", title: str = "",
             origin: str = "", current: bool = True) -> dict[str, Any] | None:
    """Record ``target_id`` as one of the thread's tabs (idempotent).

    A target already owned by ANOTHER requester is refused (None): a tab id
    never moves between people."""
    if not (task and requester and target_id):
        return None
    task = int(task)
    tabs = _TABS.setdefault(task, {})
    rec = tabs.get(target_id)
    if rec is not None and rec.get("requester") != requester:
        return None
    now = _now()
    if rec is None:
        rec = {"id": target_id, "requester": requester, "opened_at": now,
               "origin": origin or "pane"}
        tabs[target_id] = rec
    for k, v in (("platform", platform), ("runtime", runtime),
                 ("device_id", device_id), ("url", url), ("title", title)):
        if v:
            rec[k] = v
    rec.setdefault("platform", platform)
    rec["touched_at"] = now
    if current or (task, requester) not in _CURRENT:
        _CURRENT[(task, requester)] = target_id
    dk = dev_key(rec)
    if dk and (current or (task, requester, dk) not in _CURRENT_DEV):
        _CURRENT_DEV[(task, requester, dk)] = target_id
    return rec


def get(task: int, requester: str, target_id: str | None) -> dict[str, Any] | None:
    """The requester's own tab ``target_id`` in ``task`` (never another's)."""
    if not (task and target_id):
        return None
    rec = (_TABS.get(int(task)) or {}).get(str(target_id))
    if rec is None or rec.get("requester") != requester:
        return None
    return rec


def owner(task: int, target_id: str | None) -> str | None:
    rec = (_TABS.get(int(task or 0)) or {}).get(str(target_id or ""))
    return (rec or {}).get("requester")


def registered(target_id: str | None) -> bool:
    """True when ANY thread of ANY requester lists ``target_id``. A yes/no
    only: never says whose it is."""
    return bool(target_id) and any(str(target_id) in tabs
                                   for tabs in list(_TABS.values()))


def update(task: int, target_id: str | None, **fields: Any) -> bool:
    """Write the given fields. True when the url or title a tab strip shows
    changed, so the caller knows to tell the live surfaces."""
    rec = (_TABS.get(int(task or 0)) or {}).get(str(target_id or ""))
    if rec is None:
        return False
    before = (rec.get("url") or "", rec.get("title") or "")
    for k, v in fields.items():
        if v is not None:
            rec[k] = v
    dk = dev_key(rec)
    who = rec.get("requester") or ""
    if dk and (int(task), who, dk) not in _CURRENT_DEV:
        _CURRENT_DEV[(int(task), who, dk)] = rec["id"]
    return (rec.get("url") or "", rec.get("title") or "") != before


def touch(task: int, requester: str, target_id: str | None = None) -> None:
    """The thread used a tab (a step, a status read, a human looking at it):
    the dead hand starts over for it. ``None`` touches every tab of the
    thread (a status read: the thread is still there and still cares)."""
    tabs = _TABS.get(int(task or 0)) or {}
    now = _now()
    for tid, rec in tabs.items():
        if rec.get("requester") != requester:
            continue
        if target_id is None or tid == target_id:
            rec["touched_at"] = now


def current(task: int, requester: str, platform: str | None = None
            ) -> dict[str, Any] | None:
    """The tab a surface for ``platform`` should show: the thread's current
    tab when it may show there, else the most recently touched one that may.
    ``platform`` None: the current tab, whatever it is."""
    tabs = _TABS.get(int(task or 0)) or {}
    mine = [r for r in tabs.values() if r.get("requester") == requester]
    if not mine:
        return None
    cur = tabs.get(_CURRENT.get((int(task), requester), ""))

    def fits(r: dict[str, Any]) -> bool:
        return platform is None or r.get("platform") in (None, platform)
    if cur is not None and cur.get("requester") == requester and fits(cur):
        return cur
    fit = [r for r in mine if fits(r)]
    if not fit:
        return None
    return max(fit, key=lambda r: float(r.get("touched_at") or 0))


def current_on(task: int, requester: str, dev: str, platform: str | None = None
               ) -> dict[str, Any] | None:
    """The tab a surface on browser ``dev`` (a ``dev_key``) should show: that
    browser's own current tab, else its most recently touched one, else None.
    Never a tab on another device: each device keeps its own tab, URL and
    history."""
    tabs = _TABS.get(int(task or 0)) or {}
    mine = [r for r in tabs.values()
            if r.get("requester") == requester and dev_key(r) == dev
            and (platform is None or r.get("platform") in (None, platform))]
    if not mine:
        return None
    cur = tabs.get(_CURRENT_DEV.get((int(task), requester, dev), ""))
    if cur is not None and cur in mine:
        return cur
    return max(mine, key=lambda r: float(r.get("touched_at") or 0))


def current_id(task: int, requester: str) -> str | None:
    rec = current(task, requester)
    return rec["id"] if rec else None


def switch(task: int, requester: str, target_id: str) -> dict[str, Any] | None:
    rec = get(task, requester, target_id)
    if rec is None:
        return None
    _CURRENT[(int(task), requester)] = target_id
    dk = dev_key(rec)
    if dk:
        _CURRENT_DEV[(int(task), requester, dk)] = target_id
    rec["touched_at"] = _now()
    return rec


def forget(task: int, target_id: str | None, why: str = "closed"
           ) -> dict[str, Any] | None:
    """Drop a tab (closed, gone, dead hand). The thread's current tab moves
    to its most recently touched remaining one — never to a tab it does not
    own."""
    tabs = _TABS.get(int(task or 0)) or {}
    rec = tabs.pop(str(target_id or ""), None)
    if rec is None:
        return None
    who = rec.get("requester") or ""
    key = (int(task), who)
    _GONE[key] = {"id": rec["id"], "why": why, "url": rec.get("url") or "",
                  "at": _now()}
    if _CURRENT.get(key) == rec["id"]:
        rest = [r for r in tabs.values() if r.get("requester") == who]
        if rest:
            _CURRENT[key] = max(rest, key=lambda r: float(r.get("touched_at") or 0))["id"]
        else:
            _CURRENT.pop(key, None)
    dk = dev_key(rec)
    dkey = (int(task), who, dk)
    if dk and _CURRENT_DEV.get(dkey) == rec["id"]:
        rest = [r for r in tabs.values() if r.get("requester") == who and dev_key(r) == dk]
        if rest:
            _CURRENT_DEV[dkey] = max(rest, key=lambda r: float(r.get("touched_at") or 0))["id"]
        else:
            _CURRENT_DEV.pop(dkey, None)
    if not tabs:
        _TABS.pop(int(task), None)
    return rec


def gone(task: int, requester: str) -> dict[str, Any] | None:
    return _GONE.get((int(task or 0), requester))


def listing(task: int, requester: str, *, bound: str | None = None,
            device: str | None = None) -> list[dict[str, Any]]:
    """The thread's tabs for pane_status / the pane's tab strip, oldest
    first so ids keep their place. ``active`` is the thread's current tab;
    ``shown`` the one a live surface is streaming (``bound``).

    ``device`` (a ``dev_key``): only the tabs in THAT browser, and ``active``
    is that device's own current tab (the strip shows the tabs of
    the device the pane is on, never another computer's)."""
    tabs = _TABS.get(int(task or 0)) or {}
    if device is not None:
        cur = _CURRENT_DEV.get((int(task or 0), requester, device))
    else:
        cur = _CURRENT.get((int(task or 0), requester))
    now = _now()
    out = []
    for r in sorted((r for r in tabs.values() if r.get("requester") == requester
                     and (device is None or dev_key(r) == device)),
                    key=lambda r: float(r.get("opened_at") or 0)):
        out.append({
            "id": r["id"], "url": r.get("url") or "", "title": r.get("title") or "",
            "active": r["id"] == cur, "shown": r["id"] == bound,
            "platform": r.get("platform"), "runtime": r.get("runtime"),
            "device_id": r.get("device_id"), "origin": r.get("origin"),
            "dev": dev_key(r),
            "idle_secs": int(max(now - float(r.get("touched_at") or now), 0)),
        })
    return out


def list_requester_tabs(requester: str) -> list[dict[str, Any]]:
    """Every tab ``requester`` owns across ALL their threads (
    Avery: a thread keeps an index of the browser tabs on every
    device, and a pane can connect to any of them). Each entry is a copy of
    the record plus its ``task``, newest ``touched_at`` first. Never a tab
    another requester owns."""
    if not requester:
        return []
    out = [{**r, "task": task}
           for task, tabs in list(_TABS.items())
           for r in list(tabs.values()) if r.get("requester") == requester]
    out.sort(key=lambda r: float(r.get("touched_at") or 0), reverse=True)
    return out


def find_any(requester: str, target_id: str | None
             ) -> tuple[int, dict[str, Any]] | None:
    """``(task, record)`` for the requester's own tab ``target_id`` in ANY of
    their threads, or None. A tab another requester owns is None, exactly
    like an unknown id: a tab id never moves between people."""
    if not (requester and target_id):
        return None
    for task, tabs in list(_TABS.items()):
        rec = tabs.get(str(target_id))
        if rec is not None and rec.get("requester") == requester:
            return task, rec
    return None


def expired(now: float | None = None) -> list[tuple[int, dict[str, Any]]]:
    """Tabs the thread has not touched within the dead-hand window."""
    t = _now() if now is None else now
    limit = dead_hand_secs()
    return [(task, rec) for task, tabs in list(_TABS.items())
            for rec in list(tabs.values())
            if t - float(rec.get("touched_at") or 0) >= limit]
