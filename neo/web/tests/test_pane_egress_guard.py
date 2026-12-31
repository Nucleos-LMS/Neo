"""The SERVER pane browser checks EVERY request (redirects,
subresources, fetch, popups, websockets) after resolution, not just the first
goto() URL, and refuses anything that lands on an internal address."""
from __future__ import annotations

import asyncio
import http.server
import sys
import threading
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from neo.web.routes import browser_session as bs  # noqa: E402


class _Req:
    def __init__(self, url):
        self.url = url


class _Route:
    def __init__(self, url):
        self.request = _Req(url)
        self.outcome = None

    async def abort(self, code=None):
        self.outcome = ("abort", code)

    async def continue_(self):
        self.outcome = ("continue", None)


class _WS:
    def __init__(self, url):
        self.url = url
        self.outcome = None

    async def close(self, **k):
        self.outcome = "close"

    def connect_to_server(self):
        self.outcome = "connect"


class _Ctx:
    def __init__(self):
        self.route_h = self.ws_h = None
        self.events = {}

    async def route(self, pattern, h):
        self.route_h = h

    async def route_web_socket(self, pattern, h):
        self.ws_h = h

    def on(self, ev, h):
        self.events[ev] = h


def _arm(resolve, monkeypatch, allow=""):
    monkeypatch.setenv("NEO_PANE_INTERNAL_HOSTS", allow)
    ctx = _Ctx()
    calls = []

    def res(h):
        calls.append(h)
        return resolve(h)
    cache = asyncio.run(bs._arm_egress_guard(ctx, resolve=res))
    return ctx, cache, calls


def _run(h, obj):
    asyncio.run(h(obj))
    return obj.outcome


def test_real_resolver_flags_metadata_loopback_private():
    for h in ("169.254.169.254", "127.0.0.1", "10.0.0.5", "192.168.1.1",
              "localhost", "::1", "::ffff:169.254.169.254", "metadata.internal"):
        assert bs._host_is_internal(h), h
    assert bs._host_is_internal("fd00::1") and not bs._host_is_internal("8.8.8.8")


def test_internal_requests_and_websockets_are_refused(monkeypatch):
    ctx, cache, calls = _arm(lambda h: h == "evil-rebind.test", monkeypatch)
    assert _run(ctx.route_h, _Route("http://evil-rebind.test/latest/meta-data")) == ("abort", "blockedbyclient")
    assert _run(ctx.route_h, _Route("https://example.com/x")) == ("continue", None)
    assert _run(ctx.ws_h, _WS("ws://evil-rebind.test/sock")) == "close"
    assert _run(ctx.ws_h, _WS("wss://example.com/sock")) == "connect"
    # Cached per host for the context's life: one resolution each.
    _run(ctx.route_h, _Route("http://evil-rebind.test/other"))
    assert calls.count("evil-rebind.test") == 1 and cache["evil-rebind.test"] is True
    assert "response" in ctx.events


def test_non_network_schemes_pass_and_resolver_errors_fail_closed(monkeypatch):
    def boom(h):
        raise OSError("dns down")
    ctx, _c, _calls = _arm(boom, monkeypatch)
    assert _run(ctx.route_h, _Route("data:text/html,hi")) == ("continue", None)
    assert _run(ctx.route_h, _Route("http://anything.test/")) == ("abort", "blockedbyclient")


def test_operator_allowlist_only(monkeypatch):
    ctx, _c, _calls = _arm(lambda h: True, monkeypatch, allow="intranet.corp, 10.1.2.3")
    assert _run(ctx.route_h, _Route("http://intranet.corp/")) == ("continue", None)
    assert _run(ctx.route_h, _Route("http://10.1.2.3:8080/")) == ("continue", None)
    assert _run(ctx.route_h, _Route("http://169.254.169.254/")) == ("abort", "blockedbyclient")


def test_server_launch_arms_the_guard_and_blocks_service_workers():
    src = Path(bs.__file__).read_text()
    i = src.index("context = await browser.new_context(**ctx_kw)")
    window = src[i - 400:i + 200]
    assert 'ctx_kw["service_workers"] = "block"' in window
    assert "await _arm_egress_guard(context, door=True)" in window
    # The door judges the address dialled; with it the look at the socket would see the door.
    assert "browser_door.launch(\n                    _pane_may_dial" in src


# --- a real Chromium -------------------------------------------------------------

def _serve():
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            body = b"<title>SECRET</title>instance-credentials"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, hits


def test_real_browser_redirect_to_internal_is_blocked(monkeypatch):
    pw_api = pytest.importorskip("playwright.async_api")
    srv, hits = _serve()
    port = srv.server_address[1]
    monkeypatch.setenv("NEO_PANE_INTERNAL_HOSTS", "")

    async def go():
        async with pw_api.async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(headless=True)
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            ctx = await browser.new_context(service_workers="block")
            await bs._arm_egress_guard(ctx)
            page = await ctx.new_page()
            # The "public" page is data:, which then redirects the frame to loopback.
            await page.goto(f"data:text/html,<script>location='http://127.0.0.1:{port}/meta'</script>")
            await page.wait_for_timeout(800)
            title = await page.title()
            content = await page.content()
            await browser.close()
            return title, content

    title, content = asyncio.run(go())
    srv.shutdown()
    assert hits == [], "the internal server must never be reached"
    assert "instance-credentials" not in content and title != "SECRET"


def test_real_browser_rebinding_answer_from_internal_ip_is_blanked(monkeypatch):
    """The name passed the check (DNS said public) but the socket Chromium
    used was internal -- a re-bind. The page is blanked right after."""
    pw_api = pytest.importorskip("playwright.async_api")
    srv, hits = _serve()
    port = srv.server_address[1]
    monkeypatch.setenv("NEO_PANE_INTERNAL_HOSTS", "")
    # "localhost" checks as public (the re-bound answer we were given);
    # the address it actually connected to (127.0.0.1) is internal.
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: h != "localhost")

    async def go():
        async with pw_api.async_playwright() as pw:
            try:
                browser = await pw.chromium.launch(headless=True)
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            ctx = await browser.new_context(service_workers="block")
            await bs._arm_egress_guard(ctx)
            page = await ctx.new_page()
            try:
                await page.goto(f"http://localhost:{port}/meta")
            except Exception:  # noqa: BLE001 -- the blank may interrupt it
                pass
            for _ in range(30):
                if page.url == "about:blank":
                    break
                await page.wait_for_timeout(100)
            url, content = page.url, await page.content()
            await browser.close()
            return url, content

    url, content = asyncio.run(go())
    srv.shutdown()
    assert hits, "precondition: the re-bound request did go out"
    assert url == "about:blank" and "instance-credentials" not in content
