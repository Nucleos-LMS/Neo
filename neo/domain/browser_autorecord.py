"""Every remote-browser automation gets a live player card. Always.

WHY: "it doesn't even show up at all anymore
unless I ask for it ... that's gotta just be on by default when any remote
browser actions are taking place." The card posted itself only when a script
built a ``BrowserRecorder`` (browser_recorder.py), and that was the model's
choice — so most runs had no card. A rule in the prompt had already failed;
this makes it impossible to skip.

HOW: ``arm()`` (run from the turn's sitecustomize) installs an import hook.
When a script imports ``playwright.sync_api``, the hook wraps the Page methods
that DRIVE a page (goto, click, fill, ...). The first such call starts one
recorder for the process; later calls on a different page move the screencast
to that page, so the card always shows the page actually being driven — the
bridge's other tabs (the user's own browsing) are never streamed.

ONE CARD PER SEQUENCE: back-to-back scripts within ``REUSE_SECS`` resume the
previous auto run (same run_id, same card) instead of stacking a card each.

A script that builds its own ``BrowserRecorder`` wins: ``attach()`` calls
``yield_to_manual()``, the auto screencast stops and the auto card finishes.

Async Playwright and Node scripts are not covered yet.
Off switch: ECHO_AUTORECORD=0.
"""
from __future__ import annotations

import atexit
import os
import sys
import threading
import time
from pathlib import Path
from neo.core.config import env_get

#: An auto run idle for less than this is resumed by the next script.
REUSE_SECS = 600

#: Page methods that drive the page. Read-only calls (content, url, title)
#: don't start a recording on their own.
DRIVE_METHODS = (
    "goto", "click", "dblclick", "fill", "type", "press", "check", "uncheck",
    "select_option", "hover", "tap", "set_input_files", "reload", "go_back",
    "go_forward", "wait_for_url", "wait_for_load_state", "wait_for_selector",
    "bring_to_front", "evaluate", "dispatch_event", "drag_and_drop",
)

_state: dict = {"rec": None, "page": None, "manual": False, "busy": False,
                "failed": False}
_lock = threading.RLock()
_armed = False


def attachments_dir() -> Path | None:
    """Where this turn's recordings go: ECHO_AUTORECORD_DIR (set per turn by
    the engine), else ``./attachments`` when cwd is a thread workspace."""
    d = env_get("NEO_AUTORECORD_DIR") or ""
    if d:
        return Path(d)
    cwd = Path.cwd()
    if cwd.name.startswith("thread-"):
        return cwd / "attachments"
    return None


def _run_id(adir: Path) -> str:
    """Resume the newest auto run if it was touched recently, else a new one."""
    try:
        now = time.time()
        recent = sorted(
            (p for p in adir.glob("bw_auto-*.json")
             if now - p.stat().st_mtime < REUSE_SECS),
            key=lambda p: p.stat().st_mtime, reverse=True)
        if recent:
            return recent[0].name[len("bw_"):-len(".json")]
    except Exception:  # noqa: BLE001
        pass
    return "auto-" + time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}"


def _title(page) -> str:
    try:
        from urllib.parse import urlparse
        host = urlparse(page.url or "").hostname or ""
        if host and host != "about":
            return f"Remote browser: {host}"
    except Exception:  # noqa: BLE001
        pass
    return "Remote browser session"


def follow(page) -> None:
    """Make ``page`` the one being streamed (start the recorder on first use)."""
    if _state["manual"] or _state["busy"]:
        return
    with _lock:
        if _state["manual"] or _state["page"] is page:
            return
        _state["busy"] = True
        try:
            rec = _state["rec"]
            if rec is None:
                adir = attachments_dir()
                if adir is None:
                    _state["manual"] = True  # nowhere to post: stay out of the way
                    return
                from neo.domain.browser_recorder import BrowserRecorder
                rec = BrowserRecorder(adir, run_id=_run_id(adir), title=_title(page),
                                      auto=True)
                _state["rec"] = rec
            # attach() stops the previous page's screencast itself.
            rec.attach(page)
            _state["page"] = page
        except Exception:  # noqa: BLE001 — never break the script
            pass
        finally:
            _state["busy"] = False


def yield_to_manual() -> None:
    """A script attached its own BrowserRecorder: stop and close the auto run."""
    with _lock:
        _state["manual"] = True
        rec = _state["rec"]
        _state["rec"] = None
        _state["page"] = None
    if rec is not None:
        try:
            rec.finish()
        except Exception:  # noqa: BLE001
            pass


def _finish_at_exit() -> None:
    rec = _state.get("rec")
    if rec is None:
        return
    try:
        if _state["failed"]:
            rec.finish(outcome="failed", error="script exited with an error")
        else:
            rec.finish()
    except Exception:  # noqa: BLE001
        pass


def _wrap(cls, name: str) -> None:
    orig = getattr(cls, name, None)
    if orig is None or getattr(orig, "_echo_autorecord", False):
        return

    def wrapper(self, *a, **kw):
        follow(self)
        return orig(self, *a, **kw)

    wrapper._echo_autorecord = True  # type: ignore[attr-defined]
    wrapper.__name__ = getattr(orig, "__name__", name)
    wrapper.__doc__ = getattr(orig, "__doc__", None)
    setattr(cls, name, wrapper)


def patch_page_class(cls) -> None:
    for n in DRIVE_METHODS:
        _wrap(cls, n)


def _patch_sync_api(mod) -> None:
    try:
        patch_page_class(mod.Page)
    except Exception:  # noqa: BLE001
        pass


class _Finder:
    """Meta-path hook: patch playwright.sync_api right after it loads."""

    def find_spec(self, fullname, path=None, target=None):
        if fullname != "playwright.sync_api":
            return None
        import importlib.machinery as _m
        for f in sys.meta_path:
            if f is self or not hasattr(f, "find_spec"):
                continue
            spec = f.find_spec(fullname, path, target)
            if spec is not None and spec.loader is not None:
                loader = spec.loader
                orig_exec = loader.exec_module

                def exec_module(module, _orig=orig_exec):
                    _orig(module)
                    _patch_sync_api(module)

                try:
                    loader.exec_module = exec_module  # type: ignore[method-assign]
                except Exception:  # noqa: BLE001
                    return spec
                return spec
            if spec is not None:
                return spec
        del _m
        return None


def arm() -> bool:
    """Install the hook once per process. True when armed."""
    global _armed
    if _armed or env_get("NEO_AUTORECORD", "1") == "0":
        return _armed
    _armed = True
    if "playwright.sync_api" in sys.modules:
        _patch_sync_api(sys.modules["playwright.sync_api"])
    else:
        sys.meta_path.insert(0, _Finder())
    prev_hook = sys.excepthook

    def _hook(t, v, tb):
        _state["failed"] = True
        prev_hook(t, v, tb)

    sys.excepthook = _hook
    atexit.register(_finish_at_exit)
    return True
