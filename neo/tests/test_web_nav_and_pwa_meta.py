"""Pin the nav cleanup + PWA meta updates from
the CSP / UX tech-debt cleanup #5b/#5c.

- ``/clickup`` is no longer a top-level nav tab (it 301s into
  ``/tasks?source=clickup`` for backward compat).
- ``base.html`` carries the unprefixed ``mobile-web-app-capable`` meta
  alongside the deprecated apple-prefixed one — current Safari +
  Chromium read the unprefixed name, older iOS Safari still wants the
  apple-prefixed one.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

BASE_HTML = _REPO_ROOT / "neo" / "web" / "templates" / "base.html"


def test_base_html_drops_clickup_tab_from_topnav():
    """The topnav must not link to /clickup as its own tab anymore.

    We scan for a `<a ...>ClickUp</a>` link inside the topnav block;
    the link copy ("ClickUp") is the easiest invariant — even a route
    rename would still surface it here.
    """
    text = BASE_HTML.read_text()
    assert "topnav-link" in text, "topnav class missing — file structure changed"
    # No <a> tag with display text "ClickUp" should remain.
    assert ">ClickUp<" not in text, (
        "base.html still renders a <a>ClickUp</a> nav link. Per ticket "
        "the CSP / UX tech-debt cleanup #5b, the tab is retired; "
        "/clickup stays as a 301 redirect only."
    )


def test_base_html_topnav_still_includes_tasks_and_integrations():
    """Sanity: confirm the remaining tabs survive the cleanup."""
    text = BASE_HTML.read_text()
    assert ">Tasks<" in text
    assert ">Integrations<" in text


def test_base_html_has_unprefixed_mobile_web_app_capable_meta():
    """The Safari console warns the apple-prefixed name is deprecated.

    Both forms must coexist during the transition — older iOS Safari
    only reads the apple-prefixed one.
    """
    text = BASE_HTML.read_text()
    assert 'name="mobile-web-app-capable"' in text, (
        "base.html must include <meta name=\"mobile-web-app-capable\" "
        "content=\"yes\"> alongside the apple-prefixed meta to silence "
        "the Safari deprecation warning."
    )
    # Apple-prefixed survives for legacy iOS compatibility.
    assert 'name="apple-mobile-web-app-capable"' in text, (
        "apple-mobile-web-app-capable must NOT be removed — older iOS "
        "Safari still needs it for home-screen install standalone mode."
    )
