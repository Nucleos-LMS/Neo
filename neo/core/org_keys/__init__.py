"""Per-workstream org_config key registries.

Every module in this package exports ``KEYS = {key: (type, default,
description, admin_only)}`` -- the same shape as ``org_config.REGISTRY``.
``org_config`` merges every module here into REGISTRY at import time
(``load_all``), so adding an org setting is adding a file or a row here, never
an edit to a shared dict (five workstreams add keys at once).

A module may also export ``MAX_LEN = {key: chars}`` to lift the default
2000-char cap on one of ITS string keys (a JSON map that is data, e.g. a
redirect table). The cap is never lifted past ``org_config.STR_MAX_CEILING``.

A key defined in two modules is a bug: the first one loaded (sorted by module
name) wins and the clash is reported by ``load_all(strict=True)`` in tests.
"""
from __future__ import annotations

import importlib
import pkgutil
from typing import Any


def iter_modules() -> list[str]:
    return sorted(m.name for m in pkgutil.iter_modules(__path__)
                  if not m.name.startswith("_"))


def load_all(*, strict: bool = False) -> dict[str, tuple[Any, Any, str, bool]]:
    """{key: spec} across every org_keys module. ``strict`` raises on a key
    defined twice with different specs."""
    out: dict[str, tuple[Any, Any, str, bool]] = {}
    for name in iter_modules():
        try:
            mod = importlib.import_module(f"{__name__}.{name}")
        except Exception:  # noqa: BLE001 -- one bad file must not hide the rest
            if strict:
                raise
            continue
        for key, spec in (getattr(mod, "KEYS", None) or {}).items():
            if key in out and out[key] != tuple(spec) and strict:
                raise ValueError(f"org key {key!r} defined twice (org_keys.{name})")
            out.setdefault(key, tuple(spec))
    return out


def load_max_len() -> dict[str, int]:
    """{key: max chars} from every module's optional ``MAX_LEN``, only for
    keys that module itself defines (a module can't widen someone else's)."""
    out: dict[str, int] = {}
    for name in iter_modules():
        try:
            mod = importlib.import_module(f"{__name__}.{name}")
        except Exception:  # noqa: BLE001
            continue
        own = getattr(mod, "KEYS", None) or {}
        for key, n in (getattr(mod, "MAX_LEN", None) or {}).items():
            if key in own and isinstance(n, int) and n > 0:
                out.setdefault(key, n)
    return out
