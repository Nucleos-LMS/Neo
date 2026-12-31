"""Tests for /clickup route in the web app.

The route used to render a standalone grid (bug: echo-clickup-route).
Since the CSP / UX tech-debt cleanup the
ClickUp grid was retired in favor of source-filtered tasks inside
``/tasks``. The route survives as a 301 redirect so existing bookmarks
+ PWA shortcuts keep landing somewhere useful.

These tests pin the redirect contract; the grid implementation lives in
``neo/web/routes/clickup.py::_legacy_clickup_view`` as reference code,
intentionally unwired from the router.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

pytest.importorskip("authlib")

from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture
def web_env(monkeypatch, tmp_path):
    db_path = tmp_path / "web-test.db"
    monkeypatch.setenv("NEO_STATE_DB", str(db_path))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "m-id")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "m-secret")
    return db_path


@pytest.fixture
def web_app(web_env):
    import importlib

    import neo.web.app as web_app_mod
    importlib.reload(web_app_mod)
    import neo.web.routes.clickup as clickup_route_mod
    importlib.reload(clickup_route_mod)
    return web_app_mod.create_app()


@pytest.fixture
def client(web_app):
    return TestClient(web_app, base_url="https://testserver")


def test_clickup_redirects_to_tasks_with_source_chip(client):
    """Acceptance: /clickup → 301 /tasks?source=clickup.

    Permanent (301) not temporary (302/303) because the grid is gone
    for good — browsers + PWA shortcut caches can update the bookmark
    to the new path. The query param lets /tasks render with the
    ClickUp source filter pre-selected when it grows that surface.
    """
    r = client.get("/clickup", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == "/tasks?source=clickup"


def test_clickup_redirect_does_not_depend_on_auth(client):
    """Unauthenticated /clickup also redirects (then /tasks handles login).

    Pinning this so a future "tighten auth" change can't silently make
    /clickup bounce to /login first, which would leak the URL surface
    for anyone PWA-installed before the redirect landed.
    """
    r = client.get("/clickup", follow_redirects=False)
    assert r.status_code == 301
    assert r.headers["location"] == "/tasks?source=clickup"
