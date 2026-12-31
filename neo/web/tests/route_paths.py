"""``mounted_paths(app)`` — every URL path the app actually serves.

FastAPI 0.141 stopped flattening ``include_router()`` into ``app.routes``.
An included router is now kept as a single lazy ``_IncludedRouter`` node and
only expanded at match time, so the old
``{r.path for r in app.routes}`` idiom sees three entries (``/openapi.json``,
``/static``, ``''``) no matter how many routers are registered. Five
"routes are mounted" tests were failing on that alone, which is a false
alarm: the routes were mounted the whole time.

Recursing through the include nodes gives the real path set again, prefix
included, and keeps working if a later FastAPI goes back to flattening.
"""

from __future__ import annotations

from typing import Any


def mounted_paths(app: Any) -> set[str]:
    """Return the set of path templates reachable on ``app``."""
    out: set[str] = set()

    def walk(routes: Any, prefix: str = "") -> None:
        for r in routes or ():
            inner = getattr(r, "original_router", None)
            if inner is not None:  # FastAPI >= 0.141 lazy include node
                ctx = getattr(r, "include_context", None)
                walk(inner.routes, prefix + (getattr(ctx, "prefix", "") or ""))
                continue
            path = getattr(r, "path", None)
            if path is None:
                continue
            out.add(prefix + path)
            sub = getattr(r, "routes", None)  # Mount / sub-application
            if sub:
                walk(sub, prefix + path)

    walk(getattr(app, "routes", ()))
    return out
