"""``neo.example.org.`` is ``neo.example.org``: a browser opens the same site.

So an app's own hostname is still seen as one, and Neo's own origin is still Neo's."""
from __future__ import annotations

import pytest

NEO, APP = "neo.example.org", "shop.apps.example.org"


@pytest.fixture(autouse=True)
def names(monkeypatch):
    for k in ("NEO_ALLOWED_ORIGINS", "NEO_LEGACY_HOSTS", "NEO_FEED_HOST"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("NEO_APPS_HOST_TEMPLATE", "{slug}.apps.example.org")


@pytest.mark.parametrize("raw,want", [
    (f"https://{NEO}.:8443", f"{NEO}:8443"), (f"{NEO}.", NEO), (f"{NEO}.:", f"{NEO}:"),
    ("[::1]:8443", "[::1]:8443"), ("[::1]", "[::1]"), ("null", "null"), ("", ""), (".", "")])
def test_the_name_an_origin_is_compared_by(raw, want):
    from neo.web.origin_guard import _netloc
    assert _netloc(raw) == want


def test_an_origin_with_the_dot_is_neo_and_no_other_site_is():
    from neo.web.origin_guard import origin_ok
    for ok in (f"https://{NEO}.:8443", f"https://{NEO}.", f"https://{NEO}"):
        assert origin_ok({"host": f"{NEO}:8443", "origin": ok}), ok
    for bad in ("null", "", ".", f"https://{APP}.", f"https://{APP}.:8443",
                f"https://{NEO}.evil.example.:8443", "https://evil.example.:8443"):
        assert not origin_ok({"host": f"{NEO}:8443", "origin": bad}), bad


@pytest.mark.parametrize("host", [f"{APP}.", f"{APP}.:8443", APP.upper() + ".", APP])
def test_an_app_host_never_serves_neo_and_never_sees_its_cookie(host):
    from starlette.applications import Starlette
    from starlette.responses import PlainTextResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from neo.web.routes import app_ui

    async def answer(req):
        return PlainTextResponse("cookie:" + req.headers.get("cookie", ""))
    app = Starlette(routes=[Route("/{p:path}", answer)])
    app.add_middleware(app_ui.AppHostMiddleware)
    c = TestClient(app)
    h = {"host": host, "cookie": "vulcan_session=s"}
    assert app_ui.slug_from_host(host.split(":")[0]) == "shop"
    assert c.get("/api/me", headers=h).status_code == 404
    assert c.get("/healthz", headers=h).text == "cookie:"
    assert c.get("/api/me", headers={**h, "host": NEO + "."}).text == "cookie:vulcan_session=s"


def test_a_host_that_only_looks_like_an_apps_is_not_one():
    from neo.web.routes.app_ui import slug_from_host
    for h in (NEO, NEO + ".", "apps.example.org.", f"{APP}.evil.example.", ".", ""):
        assert slug_from_host(h) is None, h
