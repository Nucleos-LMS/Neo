"""Pin that base.html loads the @alpinejs/csp build, not the default.

The default Alpine CDN bundle (``alpinejs@3.x.x``) evaluates
``x-data``, ``@click``, ``x-show`` expressions through
``new Function(...)`` — needs ``'unsafe-eval'`` in the CSP.

The CSP-safe build (``@alpinejs/csp@3.x.x``) only resolves to
components registered via ``Alpine.data()``; no eval needed. We pair it
with ``/static/js/alpine-init.js`` which registers ``kebab`` and
``rotateKey`` for the /integrations page.

If a future "fix" reverts the import to the default build (e.g. while
debugging a CSP issue), this test fails before the regression hits prod
and silently re-requires unsafe-eval.

Ticket: the web app CSP and UX cleanup, item #2.
"""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]

BASE_HTML = _REPO_ROOT / "neo" / "web" / "templates" / "base.html"
ALPINE_INIT_JS = _REPO_ROOT / "neo" / "web" / "static" / "js" / "alpine-init.js"


def test_base_html_loads_alpinejs_csp_build():
    # Vendored locally because script-src
    # no longer admits unpkg, so the @alpinejs/csp build is served from
    # /static/js/alpine-csp-<version>.min.js.
    text = BASE_HTML.read_text()
    assert "/static/js/alpine-csp-" in text, (
        "base.html must load the vendored @alpinejs/csp build "
        "(/static/js/alpine-csp-<version>.min.js). The default alpinejs "
        "build needs 'unsafe-eval' in script-src."
    )
    assert "unpkg.com" not in text, "base.html must not load from unpkg"


def test_base_html_does_not_load_default_alpine_cdn():
    text = BASE_HTML.read_text()
    # The default bundle's URL ends with `alpinejs@3.x.x/dist/...`.
    # Pin against THAT specifically; the @alpinejs/csp URL is the
    # allowed form.
    bad = "unpkg.com/alpinejs@"
    assert bad not in text, (
        f"base.html must not load the default Alpine bundle (matches "
        f"{bad!r}). Use the vendored /static/js/alpine-csp-*.min.js."
    )


def test_alpine_init_registers_kebab_and_rotate_key_components():
    """The CSP-safe build refuses inline x-data literals; every
    component referenced by name in a template must be registered via
    Alpine.data(). Pin that the two we use exist."""
    assert ALPINE_INIT_JS.exists(), (
        f"{ALPINE_INIT_JS} missing — extracted Alpine components must "
        f"live in this file and be loaded from base.html."
    )
    text = ALPINE_INIT_JS.read_text()
    assert "Alpine.data('kebab'" in text, (
        "alpine-init.js must register the 'kebab' component (used by "
        "/integrations card secondary-actions menu)."
    )
    assert "Alpine.data('rotateKey'" in text, (
        "alpine-init.js must register the 'rotateKey' component (used "
        "by api_key integrations' Rotate-key inline form)."
    )


def test_base_html_loads_alpine_init_script_with_src():
    """Belt-and-suspenders: confirm base.html loads alpine-init.js via
    src= so it executes under the strict CSP."""
    text = BASE_HTML.read_text()
    assert "/static/js/alpine-init.js" in text, (
        "base.html must reference /static/js/alpine-init.js so the "
        "@alpinejs/csp build can find the registered components."
    )


def test_vendored_assets_are_real_builds():
    """With unpkg out of the CSP, every script
    base.html references must be a real vendored build. htmx.min.js was
    a 394-byte stub (window.__htmxStub) from the v1 scaffold while
    clickup.html already uses hx-get/hx-trigger; pin that both bundles
    are the genuine minified libraries."""
    alpine = _REPO_ROOT / "neo" / "web" / "static" / "js" / "alpine-csp-3.17.6.min.js"
    htmx = _REPO_ROOT / "neo" / "web" / "static" / "htmx.min.js"
    for path, needle in ((alpine, "Alpine"), (htmx, "htmx")):
        assert path.exists(), f"{path} missing — base.html references it"
        text = path.read_text()
        assert len(text) > 10_000, (
            f"{path.name} is {len(text)} bytes — a stub, not a real "
            f"{needle} build. Vendor the pinned upstream minified file."
        )
        assert "__htmxStub" not in text, f"{path.name} is still the scaffold stub"
