"""POST /api/apps/<slug>/ui/token must not 500 right after a restart.

What broke (prod journal, twice): ``AttributeError: module 'app_ui' has no
attribute 'entry_for'`` from ``api_ui_token`` in the first seconds after a
restart — Home app cards showed "Couldn't open this app's view". The route
reached the module through a bare ``import app_ui`` compatibility shim that
swapped itself out of ``sys.modules``, and a second importer racing the first
was handed the half-initialised shim.

The shims are gone; what stays pinned is that the route imports the
canonical ``neo.domain`` modules directly, never a bare top-level name.
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_the_token_route_uses_the_canonical_module_not_the_shim():
    for p in (str(ROOT),):
        if p not in sys.path:
            sys.path.insert(0, p)
    import neo.domain.app_ui as canonical_ui
    import neo.domain.org_apps as canonical_apps
    from neo.web.routes import app_ui as route

    org_apps, app_ui = route._mods()
    assert app_ui is canonical_ui
    assert org_apps is canonical_apps
    src = Path(route.__file__).read_text()
    body = src[src.index("def _mods("):src.index("\n\n\n", src.index("def _mods("))]
    assert "import app_ui" not in body.replace("neo.domain import app_ui", "")
