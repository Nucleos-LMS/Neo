"""Which app supplies the provider-specific half of a unified mechanism.

The unified layer (the outbound door, the sensitivity gate, card rendering,
destination labels) names no provider. A provider plugs in the way any app
would: it ships a RECORD (``neo/domain/app_records/<slug>.json``) and a
capability module ``neo.domain.app_plugins.<slug>`` that registers the
behaviour only that provider has (how bytes are put on its wire, how a card
looks there, how its ids read to a person).

Resolution is DERIVED, never read from an editable record field: the slug must
be well-formed, a SHIPPED record file must exist for it (a record created at
runtime cannot conjure code), and the module must declare the same ``SLUG``.
Anything else is "no plugin" -- callers treat that as "this app has none of
that behaviour", never as an error.
"""
from __future__ import annotations

import importlib
import logging
import re
from pathlib import Path
from types import ModuleType
from typing import Any, Callable, Optional

log = logging.getLogger("neo.app_plugins")

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
PACKAGE = "neo.domain.app_plugins"
_RECORDS = Path(__file__).resolve().parents[1] / "domain" / "app_records"

_cache: dict[str, Optional[ModuleType]] = {}


_PLUGINS = Path(__file__).resolve().parents[1] / "domain" / "app_plugins"


def _committed(slug: str) -> bool:
    """A COMMITTED registry row (``integrations_registry.REGISTRY``) is as
    trusted as a shipped record: both are files in the release, never data an
    org or a model can create. It lets an app whose connection is still a
    registry row (it needs a start route a record cannot carry) keep its code
    in its own plugin instead of in the core."""
    try:
        from neo.core.integrations_registry import REGISTRY  # noqa: WPS433
        return any(i.slug == slug for i in REGISTRY)
    except Exception:  # noqa: BLE001
        return False


def _shipped(slug: str) -> bool:
    return (_RECORDS / f"{slug}.json").is_file() or (
        (_PLUGINS / slug / "__init__.py").is_file() and _committed(slug))


def plugin_slugs() -> list[str]:
    """Every slug that may have a plugin: shipped records plus plugin packages
    backed by a committed registry row. Names only; nothing is imported."""
    out = set(shipped_slugs())
    try:
        out |= {p.parent.name for p in _PLUGINS.glob("*/__init__.py")
                if _SLUG_RE.fullmatch(p.parent.name) and _committed(p.parent.name)}
    except OSError:
        pass
    return sorted(out)


def shipped_slugs() -> list[str]:
    """Slugs that ship a record file, sorted -- the apps that MAY have a
    plugin. Derived from the files' names only; their contents are not read."""
    try:
        return sorted(p.stem for p in _RECORDS.glob("*.json")
                      if _SLUG_RE.fullmatch(p.stem))
    except OSError:
        return []


def plugin(slug: Any) -> Optional[ModuleType]:
    """The capability module for ``slug``, or None. Never raises."""
    if not isinstance(slug, str) or not _SLUG_RE.fullmatch(slug):
        return None
    if slug in _cache:
        return _cache[slug]
    if not _shipped(slug):
        return None          # not cached: a model-named type must not grow it
    mod: Optional[ModuleType] = None
    try:
        cand = importlib.import_module(f"{PACKAGE}.{slug}")
        if getattr(cand, "SLUG", None) == slug:
            mod = cand
        else:
            log.warning("app_plugins: %s does not declare SLUG=%r", slug, slug)
    except ModuleNotFoundError as e:
        if e.name not in (f"{PACKAGE}.{slug}", PACKAGE):
            log.warning("app_plugins: %s failed to import", slug, exc_info=True)
    except Exception:  # noqa: BLE001 — a broken plugin is "no plugin"
        log.warning("app_plugins: %s failed to import", slug, exc_info=True)
    _cache[slug] = mod
    return mod


def hook(slug: Any, name: str) -> Optional[Callable[..., Any]]:
    """``plugin(slug).<name>`` when it is callable, else None."""
    mod = plugin(slug)
    fn = getattr(mod, name, None) if mod is not None else None
    return fn if callable(fn) else None


def reset() -> None:
    _cache.clear()
