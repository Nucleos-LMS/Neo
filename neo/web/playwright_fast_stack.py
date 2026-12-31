"""Cheap call-stack capture for Playwright API calls made in this process.

Every Playwright API call goes through ``Connection.wrap_api_call`` (and its
sync twin) in ``playwright/_impl/_connection.py``, which records the caller's
stack with ``inspect.stack(0)``. ``inspect.stack`` resolves a source file and
a module for EVERY frame (getframeinfo -> getsourcefile -> getmodule), and in
neo-web that costs ~14 ms of event-loop CPU per call. An open browser pane
makes calls nonstop (the 2.5 s card scan in ``vault_card.scan`` and one
``Page.screencastFrameAck`` per streamed frame), so for a quarter of an hour once
the loop sat 60-100% busy in stack capture and every request waited up to 8 s.

Playwright reads only ``filename``, ``lineno``, ``frame`` (``f_locals`` and
``f_code.co_name``) from each record. ``install()`` swaps the ``inspect``
name inside ``playwright._impl._connection`` for a proxy whose ``stack()``
builds the same ``inspect.FrameInfo`` records straight from the frame chain
(no source or module lookup, no code context); every other attribute is the
real ``inspect``. Playwright's apiName and stack metadata are unchanged.

Fails OPEN: if playwright is missing or its module no longer looks the way
this was written against, ``install()`` logs and leaves playwright alone.
Idempotent.
"""
from __future__ import annotations

import inspect as _inspect
import logging
import sys
import types

log = logging.getLogger("neo.playwright_fast_stack")

_TARGET = "playwright._impl._connection"


class _FastFrameInfo(_inspect.FrameInfo):
    """An ``inspect.FrameInfo`` (isinstance holds, same fields) built with
    one C-level ``tuple.__new__``; ``positions`` is None like a frame
    with no position info."""

    __slots__ = ()
    positions = None


_new_tuple = tuple.__new__


def fast_stack(context: int = 1) -> list:
    """``inspect.stack()`` minus the source lookups: same frames, same
    filename / lineno / function; ``code_context`` and ``index`` are None.

    ``filename`` is ``co_filename``; ``inspect`` returns ``getsourcefile()``
    or that same ``co_filename``, which agree for every normal ``.py``
    module. ``context`` is accepted for signature parity and ignored."""
    out = []
    append = out.append
    new, cls = _new_tuple, _FastFrameInfo
    frame = sys._getframe(1)
    while frame is not None:
        code = frame.f_code
        append(new(cls, (frame, code.co_filename, frame.f_lineno,
                         code.co_name, None, None)))
        frame = frame.f_back
    return out


class _FastInspect(types.ModuleType):
    """Stand-in for the ``inspect`` module: ``stack`` is fast, the rest is
    the real ``inspect``."""

    def __init__(self, real: types.ModuleType) -> None:
        super().__init__(real.__name__, real.__doc__)
        self.__dict__["_real"] = real
        self.__dict__["stack"] = fast_stack
        self.__dict__["__neo_fast_stack__"] = True

    def __getattr__(self, name: str):
        return getattr(self.__dict__["_real"], name)


def is_installed(mod: types.ModuleType | None = None) -> bool:
    if mod is None:
        mod = sys.modules.get(_TARGET)
    return bool(mod is not None
                and getattr(getattr(mod, "inspect", None), "__neo_fast_stack__", False))


def install(mod: types.ModuleType | None = None) -> bool:
    """Patch Playwright's connection module. Returns True when the fast
    stack is in place (now or already), False when it was left untouched."""
    try:
        if mod is None:
            import importlib
            mod = importlib.import_module(_TARGET)
        if is_installed(mod):
            return True
        cur = getattr(mod, "inspect", None)
        conn = getattr(mod, "Connection", None)
        ok = (
            cur is _inspect
            and callable(getattr(mod, "_extract_stack_trace_information_from_stack", None))
            and conn is not None
            and callable(getattr(conn, "wrap_api_call", None))
            and "inspect" in getattr(conn.wrap_api_call, "__code__",
                                     types.SimpleNamespace(co_names=())).co_names
        )
        if not ok:
            log.warning("playwright fast stack NOT installed: %s does not have the "
                        "expected shape (inspect=%r); leaving playwright untouched",
                        _TARGET, cur)
            return False
        mod.inspect = _FastInspect(_inspect)
        log.info("playwright fast stack installed on %s", _TARGET)
        return True
    except ImportError:
        log.info("playwright fast stack: playwright not installed; nothing to patch")
        return False
    except Exception:  # noqa: BLE001 - fail open, never break boot
        log.warning("playwright fast stack: install failed; leaving playwright "
                    "untouched", exc_info=True)
        return False
