"""A click or a key lands on the page that was looked at (real Chromium).

A page can send itself to a mail site between the look and the press. The press
then acts there, signed in as the person, with no yes for that site.
"""
from __future__ import annotations

import asyncio
import contextlib
import http.server
import threading
import time

import pytest

pw_async = pytest.importorskip("playwright.async_api")

import neo.web.routes.browser_session as bs  # noqa: E402  (points Playwright at the browsers)
from neo.domain import browser_rule as B  # noqa: E402

BODY = b"""<body style="margin:0"><button style="width:400px;height:300px" id=b
 onclick="new Image().src='/pressed'">x</button><input id=i oninput="new Image().src='/typed'">
<script>document.onkeydown=()=>{new Image().src='/key'};%s</script>"""


@pytest.fixture()
def web():
    with _site() as it:
        yield it


@contextlib.contextmanager
def _site():
    seen: list = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            host = (self.headers.get("Host") or "").split(":")[0]
            seen.append((host, self.path))
            go = f"location='http://mail.test:{self.server.server_port}/".encode()
            js = b""
            if self.path == "/soon":
                js = b"setTimeout(()=>{" + go + b"in'},250)"
            elif self.path == "/slow":
                js = b"setTimeout(()=>{" + go + b"late'},50)"
            elif self.path == "/slowpush":
                js = b"setTimeout(()=>{" + go + b"late';history.pushState(1,'','/x')},50)"
            elif self.path == "/never":
                js = b"setTimeout(()=>{" + go + b"never'},50)"
            elif self.path == "/link":
                js = b"b.onclick=()=>{" + go + b"in'}"
            elif self.path == "/hop":
                js = b"setTimeout(()=>{location='/bounce'},50)"
            elif self.path == "/hoppush":
                js = b"setTimeout(()=>{location='/bounce3'},50);setTimeout(()=>history.pushState(1,'','/bounce3'),200)"
            elif self.path == "/hopframe":
                js = (b"setTimeout(()=>{let f=document.createElement('form');f.method='post';f.action='/bounce2';"
                      b"document.body.append(f);f.submit();setTimeout(()=>{let i=document.createElement('iframe');"
                      b"i.src='/bounce2';document.body.append(i)},100)},50)")
            elif self.path in ("/bounce", "/bounce3") or (self.path == "/bounce2" and self.command == "POST"):
                time.sleep(1.0)
                self.send_response(302)
                to = "late" if self.path == "/bounce" else "in"
                self.send_header("Location", f"http://mail.test:{self.server.server_port}/{to}")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            elif self.path == "/late":
                time.sleep(1.0)
            if (host, self.path) == ("mail.test", "/never"):
                time.sleep(4)
            body = BODY % js
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                pass

        do_POST = do_GET  # noqa: N815

        def log_message(self, *a):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield seen, srv.server_port
    srv.shutdown()


def drive(monkeypatch, port, step, most=40):
    monkeypatch.setenv("NEO_SEND_SITES", "mail.test")

    async def go():
        async with pw_async.async_playwright() as p:
            try:
                b = await p.chromium.launch(args=["--host-resolver-rules=MAP *.test 127.0.0.1"])
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"no Chromium here: {type(e).__name__}")
            page = await b.new_page()
            cdp = await page.context.new_cdp_session(page)
            try:
                return await asyncio.wait_for(step(page, cdp, f"http://plain.test:{port}"), most)
            finally:
                await b.close()
    return asyncio.run(go())


async def _press(cdp, how):
    if how == "click":
        for a in ("move", "down", "up"):
            await bs._dispatch_input(cdp, {"t": "m", "a": a, "nx": .5, "ny": .5}, 200, 200)
    else:
        await bs._dispatch_input(cdp, {"t": "key", "k": "Enter"}, 200, 200)


PAGES = [("/soon", 0), ("/slow", .4), ("/slowpush", .4), ("/hop", .4), ("/hoppush", .4), ("/hopframe", .4)]


async def _one(b, path, first_wait, known, how):
    with _site() as (seen, port):
        page = await b.new_page()
        cdp = await page.context.new_cdp_session(page)
        if known:
            B.watch(page)
        await page.goto(f"http://plain.test:{port}{path}", wait_until="domcontentloaded")
        await asyncio.sleep(first_wait)
        async with B.held_still(page, cdp):
            asked = B.sites(await B.page_urls(page, cdp))
            await asyncio.sleep(1.2)                # looking for the yes
            if not asked:                           # none needed here
                await _press(cdp, how)
                await asyncio.sleep(.2)
        for _ in range(50 if known and path == "/soon" else 10):
            if "mail.test" in page.url:
                break
            await asyncio.sleep(.1)
        url = page.url
        await page.close()
    pressed = [h for h, p in seen if p in ("/pressed", "/key")]
    ok = "mail.test" not in pressed and (asked == ["mail.test"] or pressed == ["plain.test"])
    # That page goes on afterwards. On a tab not followed so far its load may have
    # begun before the hold, which stops it: then it stays, and nothing went wrong.
    return ok and (path != "/soon" or not known or "mail.test" in url) or (asked, pressed, url)


def test_the_press_lands_where_the_yes_was_asked_for(monkeypatch):
    """Each page, with its loads known from the start or not, by click and by key;
    four at a time in one browser."""
    room = asyncio.Semaphore(4)
    cases = [(*p, known, how) for p in PAGES for known in (True, False) for how in ("click", "key")]

    async def step(page, _cdp, _base):
        async def one(case):
            async with room:
                return await _one(page.context.browser, *case)
        return await asyncio.gather(*(one(c) for c in cases), return_exceptions=True)
    got = drive(monkeypatch, 0, step, 90)
    assert [(c, g) for c, g in zip(cases, got) if g is not True] == []


def test_what_a_click_opens_still_opens(web, monkeypatch):
    seen, port = web

    async def step(page, cdp, base):
        await page.goto(base + "/link")
        async with B.held_still(page, cdp):
            await _press(cdp, "click")
        await page.wait_for_url("**/in", timeout=5000)
    drive(monkeypatch, port, step)


def test_a_page_that_never_arrives_gets_no_press(web, monkeypatch):
    seen, port = web
    monkeypatch.setattr(B, "_LAND_S", 1.0)

    async def step(page, cdp, base):
        B.watch(page)
        await page.goto(base + "/never", wait_until="domcontentloaded")
        await asyncio.sleep(.4)
        with pytest.raises(B.PageMoving):
            async with B.held_still(page, cdp):
                await _press(cdp, "click")
    drive(monkeypatch, port, step)
    assert "/pressed" not in [p for _, p in seen]


def test_without_the_hold_the_press_lands_on_the_mail_site(web, monkeypatch):
    """So the tests above can fail."""
    seen, port = web

    async def step(page, cdp, base):
        await page.goto(base + "/soon")
        asked = B.sites(await B.page_urls(page, cdp))
        await asyncio.sleep(1.5)
        await _press(cdp, "click")
        await asyncio.sleep(.5)
        return asked
    assert drive(monkeypatch, port, step) == []
    assert ("mail.test", "/pressed") in seen


def test_a_step_cut_off_at_its_start_lets_the_page_go():
    said = []

    class Cdp:
        async def send(self, what, *_a):
            said.append(what)
            if what == "Fetch.enable":
                await asyncio.sleep(30)

    class Page:
        def on(self, *_a):
            pass

    async def go():
        async with B.held_still(Page(), Cdp()):
            pass
    with pytest.raises(asyncio.TimeoutError):
        asyncio.run(asyncio.wait_for(go(), .2))
    assert said[-1] == "Fetch.disable"


@pytest.mark.parametrize("times,error,goes", [(3, "Not attached to an active page", True),
                                              (99, "Not attached to an active page", False),
                                              (1, "Something else", False)])
def test_no_page_for_a_moment_is_asked_again(monkeypatch, times, error, goes):
    """Between two pages the browser has none to hold."""
    monkeypatch.setattr(B, "_LAND_S", .4)
    said, left = [], [times]

    class Cdp:
        async def send(self, what, *_a):
            said.append(what)
            if what == "Page.stopLoading" and left[0]:
                left[0] -= 1
                raise RuntimeError(f"Protocol error (Page.stopLoading): {error}")

    class Page:
        def on(self, *_a):
            pass

    async def go():
        async with B.held_still(Page(), Cdp()):
            said.append("press")
    if goes:
        asyncio.run(go())
        assert said.count("Page.stopLoading") == times + 1 and "press" in said
    else:
        with pytest.raises(B.PageMoving if times == 99 else RuntimeError):
            asyncio.run(go())
        assert "press" not in said
    assert said[-1] == "Fetch.disable"
