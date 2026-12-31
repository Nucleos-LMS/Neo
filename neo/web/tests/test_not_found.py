"""The friendly-404 handler (neo/web/app.py).

A stray or old URL (e.g. /skills.json) used to return raw
`{"detail":"Not Found"}`, which on mobile reads like a crashed site (Safari
even offers to "download" the JSON body). The handler serves a themed HTML
page to browsers while preserving the JSON body for API/fetch clients, so
nothing programmatic changes.
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

VULCAN_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = VULCAN_DIR.parent
for p in (str(REPO_ROOT),):
    if p not in sys.path:
        sys.path.insert(0, p)


@pytest.fixture()
def client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-not-prod")

    from neo.web.app import create_app

    app = create_app()
    return TestClient(app, raise_server_exceptions=False)


def test_browser_404_gets_themed_html(client):
    r = client.get("/skills.json", headers={"accept": "text/html"})
    assert r.status_code == 404
    assert "text/html" in r.headers["content-type"]
    assert "Page not found" in r.text
    # The offending path is shown so the user knows what they hit.
    assert "/skills.json" in r.text


def test_api_404_keeps_json_body(client):
    r = client.get("/skills.json", headers={"accept": "application/json"})
    assert r.status_code == 404
    assert r.json() == {"detail": "Not Found"}


def test_real_route_unaffected(client):
    # A real route still resolves (redirects to login when unauthed) — the
    # handler must not swallow legitimate routing.
    r = client.get("/skills", follow_redirects=False)
    assert r.status_code in (302, 307)
