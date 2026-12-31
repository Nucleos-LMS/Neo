"""A home VM's TABS: one Chromium window per thread, addressed by X window id.

WHY. ``HomeVM.open`` types into the address bar of whatever window is in
front, so two threads on one VM navigated each other's
page. Here a thread opens its OWN window (``newwin``) and every
action first brings that window to the front (``focus``). Window ids are
stable for the window's life, so a tab id survives across turns, and
ownership (which task opened which window) lives in ``vm_lease``.

Windows rather than Chromium tabs because a window can be focused by id from
outside the browser with nothing attached to it (xdotool); a tab inside one
window cannot without DevTools, and the point of the VM is that no automation
is attached to the browser Google sees.

All verbs run over ``HomeVM._step``/``_call``: the terminal path today, the
in-VM agent once it carries these ops. ``focus`` is skipped when this process
focused the same window within FOCUS_FRESH_SECS (the common case: a thread
doing several steps in a row) so a click costs one round trip, not two.
"""
from __future__ import annotations

import base64
import re
import threading
import time
from typing import Any

from neo.domain.home_vm import HOST_SCRIPT, HomeVM, HomeVMError, _URL_RE

FOCUS_FRESH_SECS = 8.0
# The 5th field (profile) is optional: a Mac still running the
# pre-profile homevm.sh prints four, and those rows read as profile None.
_WIN_RE = re.compile(r"^WIN:(\d+):([01]):([A-Za-z0-9+/=]*)(?::([a-z0-9_?-]{1,40}))?$")
_WID_RE = re.compile(r"^\d{1,12}$")

_focused: dict[str, tuple[str, float]] = {}   # device_id -> (wid, when)
_focus_lock = threading.Lock()


def valid_wid(wid: Any) -> str:
    w = str(wid or "").strip()
    if not _WID_RE.match(w):
        raise HomeVMError(f"bad tab id {wid!r}")
    return w


def list_windows(vm: HomeVM) -> list[dict]:
    """Every visible browser window: ``[{id, active, title, profile}]``.

    ``profile`` is the Chromium profile that owns the window (``default``,
    ``scratch``, an app's name), ``"?"`` for a browser homevm.sh did not
    start, or None when the Mac's homevm.sh predates profiles."""
    code, out = vm._call(f"{HOST_SCRIPT} wins", 60)  # noqa: SLF001
    rows = []
    for line in (out or "").splitlines():
        m = _WIN_RE.match(line.strip())
        if not m:
            continue
        try:
            title = base64.b64decode(m.group(3)).decode("utf-8", "replace").strip()
        except ValueError:
            title = ""
        rows.append({"id": m.group(1), "active": m.group(2) == "1", "title": title[:200],
                     "profile": m.group(4)})
    if code not in (0, None) and not rows:
        raise HomeVMError(f"wins on {vm.label}: {out.strip()[-300:] or f'exit {code}'}")
    return rows


def new_window(vm: HomeVM, url: str, profile: str = "default") -> str:
    """Open ``url`` in a NEW window of ``profile``'s own Chromium (started if
    it is not running) and return its id (it is left in front).

    A window in a non-default profile is CHECKED against ``wins``: a Mac
    whose homevm.sh predates profiles ignores the profile argument and opens
    the window in the original profile, which is exactly the shared cookie
    jar profiles exist to avoid. That window is closed again and the call
    refused, naming the fix, rather than handing back the wrong jar."""
    from neo.domain import vm_profiles
    if not _URL_RE.match(url or ""):
        raise HomeVMError("open needs an http(s) URL")
    try:
        profile = vm_profiles.valid(profile)
    except ValueError as e:
        raise HomeVMError(str(e)) from None
    if profile == vm_profiles.DEFAULT:
        got = vm._step("newwin", url, timeout=60)  # noqa: SLF001
    else:
        got = vm._step("newwin", url, profile, timeout=60)  # noqa: SLF001
    wid = valid_wid(got.get("msg"))
    _mark(vm.device_id, wid)
    if profile != vm_profiles.DEFAULT:
        row = next((w for w in list_windows(vm) if w["id"] == wid), None)
        seen = row.get("profile") if row else None
        if seen != profile:
            try:
                close_window(vm, wid)
            except HomeVMError:
                pass
            raise HomeVMError(
                f"the VM opened that window in profile {seen or 'unknown'!r}, not "
                f"{profile!r}: homevm.sh on {vm.label} predates profiles. Refresh it "
                "(HomeVM.install_agent) and retry.")
    return wid


def window_profile(vm: HomeVM, wid: str | None = None) -> str | None:
    """The profile of window ``wid`` (the front window when None); None when
    unknown (no such window, or a pre-profile homevm.sh)."""
    for w in list_windows(vm):
        if (wid and w["id"] == str(wid)) or (not wid and w["active"]):
            p = w.get("profile")
            return p if p and p != "?" else None
    return None


def focus(vm: HomeVM, wid: str, *, force: bool = False) -> None:
    wid = valid_wid(wid)
    if not force:
        with _focus_lock:
            last = _focused.get(vm.device_id)
        if last and last[0] == wid and time.monotonic() - last[1] < FOCUS_FRESH_SECS:
            _mark(vm.device_id, wid)
            return
    vm._step("focus", wid, timeout=30)  # noqa: SLF001
    _mark(vm.device_id, wid)


def close_window(vm: HomeVM, wid: str) -> None:
    wid = valid_wid(wid)
    vm._step("closewin", wid, timeout=30)  # noqa: SLF001
    with _focus_lock:
        _focused.pop(vm.device_id, None)


def forget_focus(device_id: str) -> None:
    """Something other than a tab action (the human in the pane, a pilot run)
    may have changed the front window: the next action re-focuses."""
    with _focus_lock:
        _focused.pop(device_id, None)


def _mark(device_id: str, wid: str) -> None:
    with _focus_lock:
        _focused[device_id] = (wid, time.monotonic())
