"""A dropped pane socket PARKS the server browser; it does not destroy it.

Switching apps on a tablet to copy a number, then coming back, must not lose
a half-filled form. iOS
drops the websocket whenever Safari is backgrounded, and the session's
cleanup closed the server Chromium on ANY disconnect. Now a server pane
parks (context, page, cookies, typed form) for BROWSER_PANE_GRACE_SECS
(default 3 hours) and the same requester reconnecting to the same task
re-adopts the very same page. An explicit close still closes at once.
"""
import asyncio
import http.server
import json
import pathlib
import sys
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from fastapi import WebSocketDisconnect  # noqa: E402

from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

REQ = "owner@example.com"
FORM = (b'<html><body><h1>Checkout</h1><form><label for="addr">Address line 1</label>'
        b'<input id="addr" name="addr"></form></body></html>')


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    bs._PARKED.clear()
    bs._LIVE_PANES.clear()
    bs._PANES.clear()
    bs._PANE_DRIVERS.clear()
    monkeypatch.delenv("BROWSER_PANE_GRACE_SECS", raising=False)
    yield
    bs._PARKED.clear()
    bs._LIVE_PANES.clear()


# --- the grace window and the cap (fake browsers, patched clock) ------------

class _Closer:
    def __init__(self):
        self.closed = 0

    async def close(self):
        self.closed += 1

    async def stop(self):
        self.closed += 1


class _FakePage:
    url = "https://checkout.example/"

    def is_closed(self):
        return False


def _entry():
    return {"pw": _Closer(), "browser": _Closer(), "context": _Closer(),
            "page": _FakePage(), "url": "https://checkout.example/",
            "start_url": "https://checkout.example/"}


def test_default_grace_is_three_hours():
    # A parked tab is kept for three hours
    # (10800 s), and only three hours.
    assert bs.PANE_GRACE_DEFAULT_SECS == 10800
    assert bs._grace_secs() == 10800


def test_grace_env_overrides(monkeypatch):
    monkeypatch.setenv("BROWSER_PANE_GRACE_SECS", "120")
    assert bs._grace_secs() == 120
    monkeypatch.setenv("BROWSER_PANE_GRACE_SECS", "junk")
    assert bs._grace_secs() == 10800


def test_parked_pane_survives_the_window_then_is_reaped(monkeypatch):
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(bs, "_now", lambda: clock["t"])
    key = (11, REQ)
    e = _entry()

    async def go():
        await bs._park_pane(key, e)
        clock["t"] += 10800 - 5          # 2h59m55s later: still parked
        await bs._reap_expired()
        assert key in bs._PARKED and e["context"].closed == 0
        clock["t"] += 10                 # past 3 hours: reaped
        await bs._reap_expired()
    asyncio.run(go())
    assert key not in bs._PARKED
    assert e["context"].closed == 1 and e["browser"].closed == 1 and e["pw"].closed == 1


def test_status_reports_a_parked_pane_as_open(monkeypatch):
    clock = {"t": 5_000.0}
    monkeypatch.setattr(bs, "_now", lambda: clock["t"])
    bs._note_pane(12, REQ, live=True, url="https://checkout.example/")
    bs._note_pane(12, REQ, live=False, parked=True)
    asyncio.run(bs._park_pane((12, REQ), _entry()))

    class R:
        session = {"user": {"email": REQ}}
    body = json.loads(asyncio.run(bs.browser_pane_status(R(), 12)).body)
    assert body["open"] is True and body["parked"] is True
    clock["t"] += 10801
    body = json.loads(asyncio.run(bs.browser_pane_status(R(), 12)).body)
    assert body["open"] is False


def test_cap_keeps_the_newest_three_parked_panes_per_requester(monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(bs, "_now", lambda: clock["t"])
    entries = [_entry() for _ in range(4)]
    other = _entry()

    async def go():
        for i, e in enumerate(entries):
            clock["t"] += 1
            await bs._park_pane((100 + i, REQ), e)
        await bs._park_pane((200, "someone@example.com"), other)
    asyncio.run(go())
    assert entries[0]["context"].closed == 1, "the oldest parked pane is reaped"
    assert all(e["context"].closed == 0 for e in entries[1:])
    assert sorted(k[0] for k in bs._PARKED if k[1] == REQ) == [101, 102, 103]
    assert other["context"].closed == 0, "another requester's panes don't count"


def test_explicit_close_closes_a_parked_pane_now(monkeypatch):
    e = _entry()

    async def go():
        await bs._park_pane((13, REQ), e)
        assert await bs.close_pane(13, "intruder@example.com") is False
        assert e["context"].closed == 0, "only the pane's own requester closes it"
        assert await bs.close_pane(13, REQ) is True
    asyncio.run(go())
    assert e["context"].closed == 1 and (13, REQ) not in bs._PARKED


# --- the real thing: disconnect, reconnect, same page (real Chromium) --------

class _WS:
    """The server half sees a socket; the test drives it through a queue."""

    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.app = None
        self.ready = asyncio.Event()

    async def send_text(self, text):
        m = json.loads(text)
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


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(FORM)

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/checkout"
    srv.shutdown()


def test_disconnect_then_reconnect_readopts_the_same_page(monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    key = (3894, REQ)

    async def go():
        ws1 = _WS()
        s1 = asyncio.create_task(bs._run_session(ws1, bs.WEB_PLATFORM, None, 3894,
                                                 requester=REQ, start_url=site))
        try:
            await asyncio.wait_for(ws1.ready.wait(), READY_WAIT_S)
        except asyncio.TimeoutError:
            s1.cancel()
            pytest.skip("chromium unavailable")
        # Avery types half the checkout form.
        ws1.q.put_nowait({"t": "control", "who": "neo"})
        await asyncio.sleep(0.2)
        code, out = await bs._PANE_DRIVERS[3894]["act"](
            {"action": "type", "selector": "#addr", "text": "123 Main St"})
        assert code == 200, out
        # iOS backgrounds Safari: the socket just drops.
        ws1.q.put_nowait(None)
        await asyncio.wait_for(s1, 30)
        entry = bs._PARKED[key]
        page, ctx = entry["page"], entry["context"]
        calls = []
        orig_close = ctx.close

        async def spy_close(*a, **k):
            calls.append(1)
            return await orig_close(*a, **k)
        ctx.close = spy_close
        assert not page.is_closed() and calls == []
        assert await page.input_value("#addr") == "123 Main St"

        # He comes back: same requester, same task -> the SAME page.
        adopted = []
        real_unpark = bs._unpark

        async def spy_unpark(k, **kw):
            got = await real_unpark(k, **kw)
            adopted.append(got)
            return got
        monkeypatch.setattr(bs, "_unpark", spy_unpark)
        ws2 = _WS()
        s2 = asyncio.create_task(bs._run_session(ws2, bs.WEB_PLATFORM, None, 3894,
                                                 requester=REQ, start_url=site))
        await asyncio.wait_for(ws2.ready.wait(), 60)
        assert adopted and adopted[0]["page"] is page
        assert calls == [], "context.close must NOT run on a disconnect"
        ready = next(m for m in ws2.sent if m.get("t") == "ready")
        assert ready["url"] == site
        # Neo held the wheel when the socket dropped: it still does (
        # a reopen never says "You're driving" without a tap).
        assert ready["control"] == "neo", ready
        assert await page.input_value("#addr") == "123 Main St"
        assert key not in bs._PARKED

        # He takes the wheel (a tap), then the pane's X: torn down at once,
        # not parked. (X while NEO drives detaches the viewer instead, 4045.)
        ws2.q.put_nowait({"t": "control", "who": "you"})
        for _ in range(100):
            if (bs._PANES.get(3894) or {}).get("control") == "you":
                break
            await asyncio.sleep(0.05)
        ws2.q.put_nowait({"t": "close"})
        await asyncio.wait_for(s2, 30)
        assert key not in bs._PARKED
        assert calls == [1]
    asyncio.run(go())


def test_another_requester_never_adopts_a_parked_pane(monkeypatch):
    e = _entry()

    async def go():
        await bs._park_pane((14, REQ), e)
        assert await bs._unpark((14, "other@example.com")) is None
        assert (14, REQ) in bs._PARKED
    asyncio.run(go())


# --- P0b: the card and the pane are ONE session -----------------------------

def test_pane_key_web_vs_signin_platform():
    assert bs._pane_key(7, REQ, bs.WEB_PLATFORM) == (7, REQ)
    assert bs._pane_key("7", REQ, "bill") == (7, REQ, "bill")
    assert bs._pane_key(None, REQ, "bill") is None
    assert bs._pane_key(7, None, bs.WEB_PLATFORM) is None


def test_close_pane_closes_every_platform_for_that_task():
    web, signin, other_task = _entry(), _entry(), _entry()

    async def go():
        await bs._park_pane((21, REQ), web)
        await bs._park_pane((21, REQ, "bill"), signin)
        await bs._park_pane((22, REQ, "bill"), other_task)
        assert await bs.close_pane(21, REQ) is True
    asyncio.run(go())
    assert web["context"].closed == 1 and signin["context"].closed == 1
    assert other_task["context"].closed == 0
    assert (22, REQ, "bill") in bs._PARKED


def test_a_displaced_surface_is_told_elsewhere_before_the_close():
    ws = _WS()
    asyncio.run(bs._tell_elsewhere(ws))
    assert ws.sent and ws.sent[0]["t"] == "elsewhere" and ws.sent[0]["retry"] is False
    assert ws.q.qsize() == 1, "and the socket is closed after the message"


def test_signin_session_from_the_card_parks_and_the_pane_readopts_it(monkeypatch, site):
    """The CONNECT_CARD popup (platform 'bill', task 31) drops; the side pane
    for the same task + platform re-adopts the very same page."""
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    sb = bs._social_browser()
    monkeypatch.setitem(sb._STATIC_PLATFORMS, "testsite",
                        {"label": "Test site", "start_url": site, "login_url": site})
    key = (31, REQ, "testsite")

    async def go():
        ws1 = _WS()
        s1 = asyncio.create_task(bs._run_session(ws1, "testsite", sb, 31, requester=REQ))
        try:
            await asyncio.wait_for(ws1.ready.wait(), READY_WAIT_S)
        except asyncio.TimeoutError:
            s1.cancel()
            pytest.skip("chromium unavailable")
        ws1.q.put_nowait(None)              # the popup closes / drops
        await asyncio.wait_for(s1, 30)
        assert key in bs._PARKED, "an unsaved sign-in parks under the platform key"
        page = bs._PARKED[key]["page"]
        assert (31, REQ) not in bs._PARKED, "never under the web pane's key"
        adopted = []
        real_unpark = bs._unpark

        async def spy_unpark(k, **kw):
            got = await real_unpark(k, **kw)
            adopted.append(got)
            return got
        monkeypatch.setattr(bs, "_unpark", spy_unpark)
        ws2 = _WS()
        s2 = asyncio.create_task(bs._run_session(ws2, "testsite", sb, 31, requester=REQ))
        await asyncio.wait_for(ws2.ready.wait(), 60)
        assert adopted and adopted[0] is not None and adopted[0]["page"] is page
        assert key not in bs._PARKED and not page.is_closed()
        ws2.q.put_nowait({"t": "close"})
        await asyncio.wait_for(s2, 30)
        assert key not in bs._PARKED
    asyncio.run(go())
