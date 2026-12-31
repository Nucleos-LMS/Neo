"""Spot a crashed Chromium tab ("Aw, Snap!") on a home VM screenshot.

A tab on the home VM can crash while the thread keeps
working against the sad-tab page. Nothing attached to the browser can see a
renderer crash (the point of the VM is that nothing is attached), so the
signal has to come from the screenshot.

CHEAP FIRST. The web process has no image library, so the prefilter is the
JPEG's SIZE: the sad-tab page is a near-empty flat page and compresses to a
fraction of a real page (``suspect``; ``NEO_VM_SADTAB_MAX_BYTES``, default
60 KB for the 1440x900 display at quality 70). Only a suspect frame is
CONFIRMED, by one tiny fast-tier model call (purpose ``home_vm_sadtab``,
ledgered to the requester's payer like the pilot) that answers YES/NO. A
verdict is cached per image digest and each tab is checked at most once per
CHECK_GAP_SECS, so a blank page being looked at repeatedly costs one call.
A false NO only means no auto-reload; a reload is never done on the size
alone. ``NEO_VM_SADTAB_CHECK=0`` turns it off.

``goto`` needs nothing: it navigates from the address bar, and a fresh
navigation replaces a crashed renderer.
"""
from __future__ import annotations

import base64
import hashlib
import logging
import threading
import time
from typing import Any, Callable

log = logging.getLogger(__name__)

PURPOSE = "home_vm_sadtab"
MAX_BYTES = 60_000
MIN_BYTES = 8_000     # below this it is no 1440x900 frame (a blank or broken shot)
CHECK_GAP_SECS = 30.0
_CACHE_MAX = 64

PROMPT = ("This is a screenshot of a Linux desktop showing a Chromium browser window. "
          "Is the page area showing Chromium's crashed-tab page (\"Aw, Snap!\", "
          "\"Something went wrong while displaying this webpage\", \"He's dead, Jim\", "
          "or an error code such as SIGKILL, Out of Memory or STATUS_*)? "
          "Answer with exactly YES or NO.")

_verdicts: dict[str, bool] = {}
_last: dict[tuple, float] = {}
_lock = threading.Lock()


def _setting(name: str, default: str) -> str:
    try:
        from neo.core.config import setting
        return setting(name, default) or default
    except Exception:  # noqa: BLE001
        return default


def suspect(jpeg: bytes | None) -> bool:
    """Small enough to be a near-empty page: worth confirming."""
    if (not jpeg or not jpeg.startswith(b"\xff\xd8") or len(jpeg) < MIN_BYTES
            or _setting("VM_SADTAB_CHECK", "1").strip() == "0"):
        return False
    try:
        limit = int(_setting("VM_SADTAB_MAX_BYTES", str(MAX_BYTES)))
    except ValueError:
        limit = MAX_BYTES
    return len(jpeg) <= limit


def crashed(jpeg: bytes, *, key: tuple, requester: str | None,
            confirm: Callable[[bytes], bool] | None = None,
            clock: Callable[[], float] = time.monotonic) -> bool:
    """True only when the model CONFIRMED a sad tab. ``key`` is the tab
    (device, window) for the per-tab check gap. Never raises."""
    if not suspect(jpeg):
        return False
    digest = hashlib.sha256(jpeg).hexdigest()
    now = clock()
    with _lock:
        if digest in _verdicts:
            return _verdicts[digest]
        if now - _last.get(key, -1e18) < CHECK_GAP_SECS:
            return False
        _last[key] = now
    try:
        yes = bool((confirm or _model_confirm(requester))(jpeg))
    except Exception:  # noqa: BLE001 - a failed check is "not known crashed"
        log.warning("vm_sadtab: confirm failed", exc_info=True)
        return False
    with _lock:
        if len(_verdicts) >= _CACHE_MAX:
            _verdicts.pop(next(iter(_verdicts)))
        _verdicts[digest] = yes
    if yes:
        log.warning("vm_sadtab: crashed tab confirmed on %s", key)
    return yes


def _model_confirm(requester: str | None) -> Callable[[bytes], bool]:
    from neo.core import intelligence as intel
    cli, dec = intel._cached("sync", 30.0, requester)  # noqa: SLF001
    if cli is None:
        return lambda _jpeg: False
    model = intel.model_for(PURPOSE, "fast")

    def confirm(jpeg: bytes) -> bool:
        kwargs: dict[str, Any] = {
            "model": model, "max_tokens": 5,
            "messages": [{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                             "data": base64.b64encode(jpeg).decode()}},
                {"type": "text", "text": PROMPT}]}]}
        resp = intel._create(cli, dec, PURPOSE, model, kwargs, timeout=20.0)  # noqa: SLF001
        content = getattr(resp, "content", None) or (resp.get("content") if isinstance(resp, dict) else [])
        text = "".join((getattr(b, "text", None) or (b.get("text") if isinstance(b, dict) else "") or "")
                       for b in content or [])
        return text.strip().upper().startswith("YES")
    return confirm
