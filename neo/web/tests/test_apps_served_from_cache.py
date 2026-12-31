"""The Apps page, its icons and the task list answer from memory when
nothing changed.

One afternoon the apps list cost 290 sqlite connections and 2,900
statements per call (half a second idle, 1–36s under load); every icon paint
resolved the file from disk and re-rendered the glass variant (0.8–21s);
the 300KB task list was re-sent to every tab every few seconds. Tiles cannot
draw an icon before the list returns, so nothing ever reached the browser's
cache. The registry cache had been written for this and nothing read it.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
SVC = {"kind": "service", "identity_mode": "org", "category": "Support",
       "start_command": "node dist/server/index.js", "health_path": "/healthz", "db": "sqlite"}
if str(REPO / "neo" / "domain") not in sys.path:
    sys.path.insert(0, str(REPO / "neo" / "domain"))


@pytest.fixture()
def oa(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    from neo.domain import org_apps
    org_apps._bump_registry_cache()
    return org_apps


def test_the_apps_list_is_read_once_per_window(oa, monkeypatch):
    oa.add_app({**SVC, "slug": "opsboard", "display_name": "Product13"}, created_by="alex@example.com")
    reads = {"n": 0}
    real = oa._list_specs_uncached

    def counted(*a, **kw):
        reads["n"] += 1
        return real(*a, **kw)

    monkeypatch.setattr(oa, "_list_specs_uncached", counted)
    a = oa.list_specs(viewer="alex@example.com")
    b = oa.list_specs(viewer="alex@example.com")
    assert [r["slug"] for r in a] == ["opsboard"] == [r["slug"] for r in b]
    assert reads["n"] == 1
    # Each caller gets its own copy: annotating one never leaks into the next.
    a[0]["_icon_url"] = "/x"
    assert "_icon_url" not in oa.list_specs(viewer="alex@example.com")[0]
    # A different viewer is a different answer.
    oa.list_specs(viewer="gray@example.com")
    assert reads["n"] == 2


def test_a_write_in_this_process_shows_on_the_very_next_read(oa):
    oa.add_app({**SVC, "slug": "one", "display_name": "One"}, created_by="alex@example.com")
    assert [r["slug"] for r in oa.list_specs()] == ["one"]
    oa.add_app({**SVC, "slug": "two", "display_name": "Two"}, created_by="alex@example.com")
    assert [r["slug"] for r in oa.list_specs()] == ["one", "two"]


def test_a_write_from_another_process_shows_through_the_sentinel(oa, tmp_path):
    oa.add_app({**SVC, "slug": "one", "display_name": "One"}, created_by="alex@example.com")
    assert len(oa.list_specs()) == 1
    # Another process: write straight to the table, then touch the sentinel.
    conn = oa._conn()
    try:
        conn.execute("UPDATE org_apps SET archived_at = 1 WHERE slug = 'one'")
        conn.commit()
    finally:
        conn.close()
    assert oa.list_specs()[0]["_archived"] is False  # still the cached answer
    p = oa._registry_version_path()
    p.touch()
    os.utime(p, (p.stat().st_atime + 5, p.stat().st_mtime + 5))
    assert oa.list_specs()[0]["_archived"] is True


def test_a_second_database_file_is_never_served_the_first_ones_rows(oa, monkeypatch, tmp_path):
    oa.add_app({**SVC, "slug": "here", "display_name": "Here"}, created_by="alex@example.com")
    assert [r["slug"] for r in oa.list_specs()] == ["here"]
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "other.db"))
    assert oa.list_specs() == []


class _FakeOAuthClient:
    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    async def authorize_access_token(self, request):
        return {"userinfo": dict(self.userinfo)}


class _FakeOAuth:
    """The shape the Google callback expects, pre-filled (see test_api_chat)."""

    def __init__(self, userinfo: dict):
        self.userinfo = userinfo

    def create_client(self, name: str):
        return _FakeOAuthClient(self.userinfo)


@pytest.fixture()
def api(monkeypatch, tmp_path):
    from fastapi.testclient import TestClient
    from neo.web import app as vulcan_app_mod

    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "state.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", "alex@example.com")
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "g-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "g-secret")
    from neo.domain import org_apps
    org_apps._bump_registry_cache()
    from neo.web.routes import org as org_routes
    org_routes._icon_memo.clear()
    app = vulcan_app_mod.create_app()
    client = TestClient(app, base_url="https://testserver")
    app.state.oauth = _FakeOAuth({"email": "alex@example.com", "name": "Test User"})
    r = client.get("/auth/google/callback?code=x", follow_redirects=False)
    assert r.status_code == 302, r.text
    return client


def test_the_task_list_answers_304_when_nothing_changed(api):
    r1 = api.get("/api/tasks")
    assert r1.status_code == 200 and r1.headers.get("etag")
    r2 = api.get("/api/tasks", headers={"If-None-Match": r1.headers["etag"]})
    assert r2.status_code == 304
    assert r2.headers.get("etag") == r1.headers["etag"]
    assert not r2.content


def test_an_icon_is_rendered_once_and_revalidates_with_304(api, monkeypatch):
    from neo.domain import org_apps
    from neo.web.routes import org as org_routes
    from neo.web import app_icons

    org_apps.add_app({**SVC, "slug": "opsboard", "display_name": "Product13"},
                     created_by="alex@example.com")
    svg = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><rect width="512" height="512" fill="#123"/><circle cx="256" cy="256" r="100" fill="#fff"/></svg>'
    resolves = {"n": 0}

    def fake_resolve(store, spec):
        resolves["n"] += 1
        return svg, "image/svg+xml", "own"

    monkeypatch.setattr(app_icons, "resolve", fake_resolve)
    url = "/api/org/apps/opsboard/icon?v=1.abc123&glass=1"
    r1 = api.get(url)
    assert r1.status_code == 200 and r1.headers["etag"] == '"opsboard.1.abc123.g"'
    r2 = api.get(url)
    assert r2.status_code == 200 and r2.content == r1.content
    assert resolves["n"] == 1
    r3 = api.get(url, headers={"If-None-Match": r1.headers["etag"]})
    assert r3.status_code == 304 and not r3.content
    # The plain variant is its own entry and its own ETag.
    r4 = api.get("/api/org/apps/opsboard/icon?v=1.abc123")
    assert r4.status_code == 200 and r4.headers["etag"] == '"opsboard.1.abc123.p"'
    assert resolves["n"] == 2
    assert ("opsboard", "1.abc123", True) in org_routes._icon_memo


def test_a_refill_that_asks_for_the_list_again_does_not_deadlock(oa, monkeypatch):
    oa.add_app({**SVC, "slug": "one", "display_name": "One"}, created_by="alex@example.com")
    real = oa._list_specs_uncached
    depth = {"n": 0}

    def reentrant(*a, **kw):
        depth["n"] += 1
        if depth["n"] == 1:
            oa.list_specs(viewer="gray@example.com")  # a helper asking again
        return real(*a, **kw)

    monkeypatch.setattr(oa, "_list_specs_uncached", reentrant)
    import threading

    out: list = []
    t = threading.Thread(target=lambda: out.append(oa.list_specs(viewer="alex@example.com")))
    t.start()
    t.join(timeout=10)
    assert not t.is_alive(), "list_specs deadlocked on its own fill lock"
    assert [r["slug"] for r in out[0]] == ["one"]
