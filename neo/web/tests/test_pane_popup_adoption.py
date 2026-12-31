"""The pane adopts only tabs its own thread opened, and says what they show.

A tab ANOTHER job opened within 15 s of a tap in this
thread's pane was taken for a popup, listed under this thread, and closed with
it, mid-run. And after a navigation the tab strip kept the previous page's
title, because the refreshed row was never sent to the pane.

Real Chromium throughout; the "Mac" is a second Chromium behind a DevTools
port, standing in for the person's own Chrome. Self-contained on purpose: an
installed Neo carries no other test file.
"""
import asyncio
import http.server
import json
import pathlib
import socket
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from fastapi import WebSocketDisconnect  # noqa: E402

from neo.web import pane_tabs as tabs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S, cancel_leftover_tasks

REQ = "owner@example.com"
FRAME = (b"<html><title>Frame</title><body><button onclick=\"window.open("
         b"'/login','_blank')\">Sign in</button></body></html>")
PAGES = {
    "/checkout": b"<html><title>Checkout</title><body>checkout</body></html>",
    "/billing": b"<html><title>Billing</title><body>billing</body></html>",
    "/login": b"<html><title>Sign in</title><body>login</body></html>",
    "/links": b"<html><title>Links</title><body><a id=a href=/login "
              b"target=_blank rel=noopener>go</a></body></html>",
    "/frame": FRAME,
}


def _clear():
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES, bs._LAST_FRAME):
        d.clear()
    tabs.clear()


@pytest.fixture(autouse=True)
def _clean(monkeypatch, tmp_path):
    _clear()
    monkeypatch.setenv("NEO_BROWSER_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.setenv("BROWSER_BROKER_DIR", str(tmp_path / "broker"))
    monkeypatch.delenv("BROWSER_PANE_GRACE_SECS", raising=False)
    monkeypatch.delenv("BROWSER_PANE_DEAD_HAND_SECS", raising=False)
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    yield
    _clear()


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            path = self.path.split("?")[0]
            body = PAGES.get(path, PAGES["/checkout"])
            if path == "/host":  # the frame is another SITE (localhost)
                port = self.server.server_address[1]
                body = (f"<html><title>Host</title><body><iframe src='http://"
                        f"localhost:{port}/frame'></iframe></body></html>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


class _WS:
    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.app = None
        self.ready = asyncio.Event()
        self.t0 = time.monotonic()
        self.first_frame: float | None = None
        self.first_cached: float | None = None

    async def send_text(self, text):
        m = json.loads(text)
        if m.get("t") == "frame":
            now = time.monotonic() - self.t0
            if m.get("cached"):
                self.first_cached = self.first_cached or now
            else:
                self.first_frame = self.first_frame or now
            return
        self.sent.append(m)
        if m.get("t") == "ready":
            self.ready.set()

    async def receive_text(self):
        item = await self.q.get()
        if item is None:
            raise WebSocketDisconnect(code=1001)
        return json.dumps(item)

    async def close(self):
        self.q.put_nowait(None)

    def of(self, t):
        return [m for m in self.sent if m.get("t") == t]


class _Req:
    def __init__(self, who, body=None):
        self.session = {"user": {"email": who}}
        self._body = body or {}
        self.app = None

    async def json(self):
        return dict(self._body)



async def _status(task, who):
    r = await bs.browser_pane_status(_Req(who), task)
    return json.loads(r.body)


async def _open(task, url, **kw):
    ws = _WS()
    run = asyncio.create_task(bs._run_session(ws, bs.WEB_PLATFORM, None, task,
                                              requester=REQ, start_url=url, **kw))
    try:
        await asyncio.wait_for(ws.ready.wait(), READY_WAIT_S)
    except asyncio.TimeoutError:
        run.cancel()
        pytest.skip("chromium unavailable")
    for _ in range(200):
        if (bs._PANE_SESSIONS.get((task, bs.WEB_PLATFORM)) or {}).get("ws") is ws:
            break
        await asyncio.sleep(0.05)
    return ws, run



def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Devices:
    def cdp_headers(self, *a, **k):
        return {}

    def remember_pick(self, *a, **k):
        pass


class _Mac:
    """A real Chromium with a DevTools port: the human's Chrome."""

    def __init__(self, pw, port):
        self.pw, self.port = pw, port

    async def start(self):
        self.browser = await self.pw.chromium.launch(
            args=[f"--remote-debugging-port={self.port}", "--site-per-process"])
        self.cdp = await self.pw.chromium.connect_over_cdp(f"http://127.0.0.1:{self.port}")
        return self

    def pages(self):
        return [p for c in self.cdp.contexts for p in c.pages]

    async def human_tab(self, url):
        """A tab the HUMAN has open (their active tab, same site)."""
        ctx = self.cdp.contexts[0]
        p = await ctx.new_page()
        await p.goto(url)
        await p.bring_to_front()
        return p, await bs._target_id_of(ctx, p)

    async def page_for(self, tid):
        for c in self.cdp.contexts:
            p = await bs._page_by_target(c, tid)
            if p is not None:
                return p
        return None


def _desktop(monkeypatch):
    pa = pytest.importorskip("playwright.async_api")
    port = _free_port()
    dev = {"cdp_url": f"http://127.0.0.1:{port}", "device_id": "mac-1",
           "label": "Mac", "bridge_ready": True}
    monkeypatch.setattr(bs, "_device_for",
                        lambda r, rt="auto", **_k: dev if r == REQ and rt in ("auto", "mac-1") else None)
    monkeypatch.setattr(bs, "_devices", lambda: _Devices())
    return pa, port


def _run_desktop(monkeypatch, body):
    pa, port = _desktop(monkeypatch)

    async def go():
        pw = await pa.async_playwright().start()
        try:
            mac = await _Mac(pw, port).start()
        except Exception:  # noqa: BLE001
            await pw.stop()
            pytest.skip("chromium unavailable")
        try:
            await body(mac)
        finally:
            await _settle()
            for closing in (mac.browser.close, pw.stop):
                try:
                    await asyncio.wait_for(closing(), 10)
                except Exception:  # noqa: BLE001
                    pass
    asyncio.run(go())


async def _settle():
    """A failed assert leaves pane sessions running; closing a browser (or
    the loop) under them waits forever. Cancel them, bounded: a broken guard
    FAILS the test, it never hangs it."""
    await cancel_leftover_tasks(5)


async def _tap(ws):
    """Fresh remote input, which is what used to make any new tab ours."""
    ws.q.put_nowait({"t": "input", "kind": "noop"})
    await asyncio.sleep(0.3)


async def _finish(task, run):
    await bs.close_pane(task, REQ)
    await asyncio.wait_for(run, 30)


async def _until(pred, secs=15.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        got = await pred()
        if got:
            return got
        await asyncio.sleep(0.1)
    return None


async def _only_ours(task, own):
    """After a grace period, the thread still lists and shows just ``own``."""
    await asyncio.sleep(3)
    st = await _status(task, REQ)
    assert [t["id"] for t in st["tabs"]] == [own], st["tabs"]
    assert st["tab_id"] == own, "the pane switched to a tab it does not own"


def _adopted(task, own):
    async def look():
        st = await _status(task, REQ)
        return next((t for t in st["tabs"] if t["id"] != own
                     and t["url"].endswith("/login")), None)
    return look


def test_a_tab_another_job_opens_right_after_a_tap_is_left_alone(monkeypatch, site):
    async def body(mac):
        task = 4303
        ws, run = await _open(task, site + "/checkout")
        own = (await _status(task, REQ))["tab_id"]
        await _tap(ws)
        cdp = await mac.browser.new_browser_cdp_session()
        fid = (await cdp.send("Target.createTarget",
                              {"url": site + "/billing"}))["targetId"]
        await _only_ours(task, own)
        assert not tabs.registered(fid)
        await _finish(task, run)
        assert await mac.page_for(fid) is not None, "closing the thread closed another job's tab"
    _run_desktop(monkeypatch, body)


@pytest.mark.parametrize("how", ["window.open('/login', '_blank')",
                                 "window.open('/login', '_blank', 'noopener')"])
def test_a_popup_of_the_persons_own_page_is_left_alone(monkeypatch, site, how):
    async def body(mac):
        task = 4304
        ws, run = await _open(task, site + "/checkout")
        own = (await _status(task, REQ))["tab_id"]
        theirs, _ = await mac.human_tab(site + "/billing")
        await _tap(ws)
        await theirs.evaluate(how)
        await _only_ours(task, own)
        await _finish(task, run)
        assert any(p.url.endswith("/login") for p in mac.pages()), "their popup was closed"
    _run_desktop(monkeypatch, body)


def test_a_noopener_link_in_the_threads_tab_is_still_followed(monkeypatch, site):
    async def body(mac):
        task = 4305
        ws, run = await _open(task, site + "/links")
        own = (await _status(task, REQ))["tab_id"]
        await _tap(ws)
        await (await mac.page_for(own)).click("#a")
        assert await _until(_adopted(task, own)), await _status(task, REQ)
        await _finish(task, run)
    _run_desktop(monkeypatch, body)


def test_a_sign_in_button_inside_another_sites_frame_is_still_followed(monkeypatch, site):
    async def body(mac):
        task = 4306
        ws, run = await _open(task, site + "/host")
        own = (await _status(task, REQ))["tab_id"]
        pg = await mac.page_for(own)
        await pg.frame_locator("iframe").locator("button").wait_for(timeout=15000)
        await _tap(ws)
        await pg.frame_locator("iframe").locator("button").click()
        assert await _until(_adopted(task, own)), await _status(task, REQ)
        await _finish(task, run)
    _run_desktop(monkeypatch, body)


def test_the_strip_hears_the_new_title_after_a_navigation(monkeypatch, site):
    async def body(mac):
        task = 4307
        ws, run = await _open(task, site + "/checkout")
        own = (await _status(task, REQ))["tab_id"]
        await asyncio.sleep(2.5)  # the opening page's own title passes are done
        n = len(ws.of("tabs"))
        await (await mac.page_for(own)).goto(site + "/billing")

        async def heard():
            # What the PANE was sent. No status read here: that refreshes too.
            return any(t.get("id") == own and t.get("title") == "Billing"
                       for m in ws.of("tabs")[n:] for t in m.get("tabs") or [])
        assert await _until(heard), ws.of("tabs")[n:]
        await _finish(task, run)
    _run_desktop(monkeypatch, body)


def test_update_says_whether_the_label_changed():
    tabs.register(1, REQ, "T1", url="https://a.example/", title="A")
    assert tabs.update(1, "T1", url="https://a.example/", title="A") is False
    assert tabs.update(1, "T1", title=None) is False
    assert tabs.update(1, "T1", title="B") is True
    assert tabs.update(1, "nope", title="B") is False


def test_registered_sees_every_requesters_tabs():
    tabs.register(1, REQ, "T1")
    tabs.register(2, "other@example.com", "T2")
    assert tabs.registered("T1") and tabs.registered("T2")
    assert not tabs.registered("T3") and not tabs.registered(None)
