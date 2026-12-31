"""A bridge device whose Chrome stops DRAWING.

The symptom: on one laptop the pane shows "Opening <host>..."
forever, and ``neo pane screenshot`` hangs and answers a
bare "timed out". DOM and navigation work, but every frame path is dead: raw CDP ``Page.captureScreenshot`` (with and without
``fromSurface``) times out on every tab, ``requestAnimationFrame`` never
fires, and a freshly restarted bridge Chrome on that Mac draws nothing either,
while another device answers the same calls at once. Chrome on macOS takes
its BeginFrames from the display, so when that Mac's display is asleep (lid
closed, display sleep) the compositor never ticks and nothing on Neo's side
can make a picture.

What this module does: it gives that state a NAME. The screencast's starve
check and the screenshot step both record "device X is not drawing" here,
the first real frame from X clears it, and callers turn it into a message the
user and the turn can act on (wake that Mac, or use another device) instead
of an endless spinner or a generic timeout.

In-process only (neo-web is one process); a stall is forgotten after
``STALL_TTL`` seconds so a Mac that woke up is never blamed for long.
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Any, Awaitable

# A screenshot that takes longer than this on a desktop bridge is a dead
# compositor, not a slow page (a healthy one answers in well under 2 s).
SHOT_TIMEOUT = 12.0
# After the starve check has surfaced the tab, how much longer to wait for a
# first frame before telling the viewer the device isn't drawing.
STARVE_GRACE = 6.0
STALL_TTL = 600.0
ERROR = "no_frames"

_LOCK = threading.Lock()
_STALLS: dict[str, float] = {}


def note_stall(device_id: str | None, now: float | None = None) -> None:
    if not device_id:
        return
    with _LOCK:
        _STALLS[str(device_id)] = now if now is not None else time.time()


def clear(device_id: str | None) -> None:
    """A frame arrived from this device: it draws again. Cheap enough for
    the per-frame path (a dict pop only when a stall is on record)."""
    if not device_id or device_id not in _STALLS:
        return
    with _LOCK:
        _STALLS.pop(str(device_id), None)


def stalled(device_id: str | None, now: float | None = None) -> bool:
    if not device_id:
        return False
    with _LOCK:
        at = _STALLS.get(str(device_id))
        if at is None:
            return False
        if ((now if now is not None else time.time()) - at) > STALL_TTL:
            _STALLS.pop(str(device_id), None)
            return False
    return True


def message(label: str | None) -> str:
    who = (label or "").split(" · ")[0].strip() or "this device"
    return (f"Chrome on {who} isn't drawing any frames, so there is no picture "
            "to show. Its display is most likely asleep or the lid is closed. "
            "The page itself still works (read, click and goto all run). Wake "
            f"{who}, or switch Runs on to another device.")


def error_body(label: str | None) -> dict[str, Any]:
    return {"ok": False, "error": ERROR, "msg": message(label)}


async def bounded(aw: Awaitable[Any], timeout: float = SHOT_TIMEOUT) -> Any:
    """``await aw`` for at most ``timeout`` seconds; raises
    ``asyncio.TimeoutError`` (the caller turns that into ``error_body``)."""
    return await asyncio.wait_for(aw, timeout)
