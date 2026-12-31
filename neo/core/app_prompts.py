"""Prompt text an app contributes to the unified prompts.

The unified prompt builders (``neo.core.shared_prompts``) name no provider.
Where a sentence needs one ("the surface you were reached on", "the owned
wrappers", "the card types"), the text carries a slot placeholder::

    <<APP:name>>            filled from every contributing app, in slug order
    <<APP:name|fallback>>   ... or ``fallback`` when no app contributes

and each app that SHIPS a record plus a capability module
(``neo.core.app_plugins``) may contribute to a slot through its
``prompt_slots()`` hook. Contributions are concatenated as written, so a
contribution carries its own separator ("Acme, ").

Prompt text is CODE, never record data: the slot text comes only from the
plugin module resolved through ``app_plugins.plugin`` (slug -> shipped record
file -> module declaring the same SLUG). No field of any record -- shipped
or stored, however edited -- is ever read here, so a record edit cannot
become prompt injection.

Composers an app owns outright (its own surface's prompt) are served at the
unified module's old names through :func:`export`: a plugin lists the names in
``PROMPT_EXPORTS`` and resolves them through its ``prompt_export(name)`` hook.
"""
from __future__ import annotations

import logging
import re
from typing import Any, Optional

from neo.core import app_plugins

log = logging.getLogger("neo.app_prompts")

SLOT_RE = re.compile(r"<<APP:([a-z][a-z0-9_]{0,40})(?:\|([^<>|]*))?>>")


def _plugins() -> list:
    out = []
    for slug in app_plugins.shipped_slugs():
        mod = app_plugins.plugin(slug)
        if mod is not None:
            out.append(mod)
    return out


def _slots(mod) -> dict:
    fn = getattr(mod, "prompt_slots", None)
    if not callable(fn):
        return {}
    try:
        got = fn()
    except Exception:  # noqa: BLE001 — a broken plugin contributes nothing
        log.warning("app_prompts: %s prompt_slots failed",
                    getattr(mod, "SLUG", "?"), exc_info=True)
        return {}
    return got if isinstance(got, dict) else {}


def slot(name: str, fallback: str = "") -> str:
    """Every contributing app's text for slot ``name``, in slug order."""
    parts = []
    for mod in _plugins():
        val = _slots(mod).get(name)
        if isinstance(val, str):
            parts.append(val)
    return "".join(parts) if parts else fallback


def fill(text: str) -> str:
    """Resolve every ``<<APP:...>>`` placeholder in ``text``."""
    if "<<APP:" not in text:
        return text
    return SLOT_RE.sub(lambda m: slot(m.group(1), m.group(2) or ""), text)


def skill_labels() -> dict[str, str]:
    """``skill name -> label`` for the skills toggle, from every app."""
    out: dict[str, str] = {}
    for mod in _plugins():
        fn = getattr(mod, "skill_labels", None)
        if not callable(fn):
            continue
        try:
            got = fn()
        except Exception:  # noqa: BLE001
            continue
        if isinstance(got, dict):
            out.update({k: v for k, v in got.items()
                        if isinstance(k, str) and isinstance(v, str)})
    return out


def _merged(hook: str, kind: type) -> list:
    out = []
    for mod in _plugins():
        fn = getattr(mod, hook, None)
        if not callable(fn):
            continue
        try:
            got = fn()
        except Exception:  # noqa: BLE001
            log.warning("app_prompts: %s %s failed",
                        getattr(mod, "SLUG", "?"), hook, exc_info=True)
            continue
        if isinstance(got, kind):
            out.append(got)
    return out


def procedure_index() -> dict[str, tuple[str, str]]:
    """Skill-index rows (``skill -> (trigger, guardrail)``) apps ship for
    their own procedure skills (``skills_loader.PROCEDURE_INDEX``)."""
    out: dict[str, tuple[str, str]] = {}
    for got in _merged("procedure_index", dict):
        for k, v in got.items():
            if (isinstance(k, str) and isinstance(v, tuple) and len(v) == 2
                    and all(isinstance(x, str) for x in v)):
                out[k] = v
    return out


def tool_access_skills() -> tuple[str, ...]:
    """Skills that teach a turn to reach an app through its own client."""
    return tuple(s for got in _merged("tool_access_skills", tuple)
                 for s in got if isinstance(s, str))


def known_tools() -> dict[str, tuple[str, str, tuple[str, ...]]]:
    """``key -> (label, logo domain, words for it)`` for the tools-used chips
    (``neo.web.turn_meta``) and the live status line."""
    out: dict[str, tuple[str, str, tuple[str, ...]]] = {}
    for got in _merged("known_tools", dict):
        for k, v in got.items():
            if isinstance(k, str) and isinstance(v, tuple) and len(v) == 3:
                out[k] = v
    return out


def indexed_surfaces() -> list[str]:
    """Surface names apps compose prompts for whose model can read a file
    (``skills_loader._INDEXED_SURFACES``)."""
    return [s for got in _merged("indexed_surfaces", tuple)
            for s in got if isinstance(s, str)]


_MISSING = object()


def export(name: str) -> Any:
    """The plugin-owned prompt object published under ``name``, else
    :data:`_MISSING`. Only names a plugin DECLARES in ``PROMPT_EXPORTS`` are
    resolved, so a typo or a dunder probe never imports anything."""
    if not isinstance(name, str) or name.startswith("_"):
        return _MISSING
    for mod in _plugins():
        if name not in getattr(mod, "PROMPT_EXPORTS", ()):
            continue
        fn: Optional[Any] = getattr(mod, "prompt_export", None)
        if callable(fn):
            return fn(name)
    return _MISSING


def exported_names() -> list[str]:
    out: list[str] = []
    for mod in _plugins():
        out.extend(n for n in getattr(mod, "PROMPT_EXPORTS", ())
                   if isinstance(n, str))
    return out
