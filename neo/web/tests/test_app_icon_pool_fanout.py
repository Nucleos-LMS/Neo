"""A page of app icons cannot starve the rest of the app.

One gallery paint fired ~40 GET /api/org/apps/<slug>/icon.
They were sync ``def`` routes, so each held one of anyio's 40 threadpool
tokens while it ran org_apps.can_view (about six SQLite opens on a 4.78 GB
state.db) -- even for a 304 -- and /api/tasks, /messages and /notifications
queued behind them for seconds.

What these pin:
  * a warm icon (same viewer, same slug, inside the window) does not call
    can_view again, 304s included; another viewer gets its own check;
  * a non-viewer still gets 404, and the check expires with the window;
  * a warm icon answers with ZERO free threadpool tokens (it is async and
    only goes to a thread on a miss);
  * after startup anyio's limiter is as wide as the default executor (64).

Mutation check: put ``oa.can_view`` back unconditionally, make the route a
sync ``def`` again, or drop the ``total_tokens = n`` line in app.py, and
these fail.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

_ROOT = Path(__file__).resolve().parents[3]
for _p in (str(_ROOT),):
    if _p not in sys.path:
        sys.path.insert(0, _p)

MEMBER_A = "member_a@example.com"
BOB = "bob@example.com"
SVG = (b"<svg xmlns='http://www.w3.org/2000/svg'/>", "image/svg+xml", "own")


class _FakeOrgApps:
    def __init__(self):
        self.calls: list[tuple[str, str]] = []
        self.viewers = {("acme", MEMBER_A)}

    def can_view(self, slug, viewer):
        self.calls.append((slug, viewer))
        return (slug, viewer) in self.viewers

    def get_spec(self, slug):
        return {"slug": slug, "kind": "service"}


@pytest.fixture
def icon_api(monkeypatch, tmp_path):
    monkeypatch.setenv("NEO_STATE_DB", str(tmp_path / "icons.db"))
    monkeypatch.setenv("VULCAN_ALLOWED_EMAILS", MEMBER_A)
    monkeypatch.setenv("VULCAN_SESSION_SECRET", "test-secret-do-not-use-in-prod")
    monkeypatch.delenv("VULCAN_THREAD_POOL", raising=False)
    import neo.web.routes.org as org_routes
    fake = _FakeOrgApps()
    monkeypatch.setattr(org_routes, "_org_apps_mod", lambda: fake)
    who = {"email": MEMBER_A}
    monkeypatch.setattr(org_routes, "_user_from_session",
                        lambda req: dict(who) if who.get("email") else None)
    renders = {"n": 0}

    def fake_resolve(store, spec):
        renders["n"] += 1
        return SVG

    from neo.web import app_icons
    monkeypatch.setattr(app_icons, "resolve", fake_resolve)
    getattr(org_routes, "_icon_view", {}).clear()
    org_routes._icon_memo.clear()
    from neo.web.app import create_app
    with TestClient(create_app()) as c:
        yield type("Api", (), {"c": c, "oa": fake, "who": who,
                               "renders": renders, "routes": org_routes})
    getattr(org_routes, "_icon_view", {}).clear()
    org_routes._icon_memo.clear()


URL = "/api/org/apps/acme/icon?v=abc123"


def test_a_warm_icon_does_not_recheck_visibility(icon_api):
    c = icon_api.c
    r = c.get(URL)
    assert r.status_code == 200 and r.content == SVG[0]
    etag = r.headers["etag"]
    for _ in range(5):
        assert c.get(URL).status_code == 200
        assert c.get(URL, headers={"If-None-Match": etag}).status_code == 304
    assert icon_api.oa.calls == [("acme", MEMBER_A)], "one check per viewer per window"
    assert icon_api.renders["n"] == 1


def test_another_viewer_is_checked_on_their_own(icon_api):
    assert icon_api.c.get(URL).status_code == 200
    icon_api.who["email"] = BOB
    assert icon_api.c.get(URL).status_code == 404, "a non-viewer still gets 404"
    assert icon_api.c.get(URL).status_code == 404
    assert icon_api.oa.calls == [("acme", MEMBER_A), ("acme", BOB)]
    icon_api.who["email"] = None
    assert icon_api.c.get(URL).status_code == 401


def test_the_window_expires(icon_api, monkeypatch):
    monkeypatch.setattr(icon_api.routes, "_ICON_VIEW_TTL_SECS", -1.0, raising=False)
    icon_api.c.get(URL)
    icon_api.c.get(URL)
    assert len(icon_api.oa.calls) == 2
    # A revoked share is honoured once the window passes.
    icon_api.oa.viewers.clear()
    assert icon_api.c.get(URL).status_code == 404


def test_the_anyio_limiter_matches_the_executor(icon_api):
    import anyio.to_thread
    tokens = icon_api.c.portal.call(
        lambda: anyio.to_thread.current_default_thread_limiter().total_tokens)
    assert tokens == 64 == icon_api.c.app.state.thread_pool_size


def test_warm_icons_answer_with_every_thread_token_taken(icon_api):
    """The burst itself: with the whole limiter held, warm icons still answer."""
    import anyio.to_thread
    c = icon_api.c
    assert c.get(URL).status_code == 200            # warm the caches
    limiter = icon_api.c.portal.call(anyio.to_thread.current_default_thread_limiter)
    holder = object()

    async def take_all():
        limiter.total_tokens = 1
        await limiter.acquire_on_behalf_of(holder)

    async def give_back():
        limiter.release_on_behalf_of(holder)
        limiter.total_tokens = 64

    c.portal.call(take_all)
    try:
        results: list[int] = []
        threads = [threading.Thread(target=lambda: results.append(c.get(URL).status_code),
                                    daemon=True)
                   for _ in range(40)]
        for t in threads:
            t.start()
        deadline = time.monotonic() + 5
        for t in threads:
            t.join(timeout=max(0.0, deadline - time.monotonic()))
        done = list(results)
    finally:
        c.portal.call(give_back)
    for t in threads:          # with tokens back, any stragglers finish
        t.join(timeout=10)
    assert done == [200] * 40, "warm icons must not wait for a thread token"
    assert icon_api.oa.calls == [("acme", MEMBER_A)]
