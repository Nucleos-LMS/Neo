"""A stalled pane step never outlives the CLI that asked for it.

Measured in a burst: ``POST /api/browser-pane/<n>/act`` took 36.5s. A
``screenshot`` on a tab Chrome would not paint (backgrounded on Avery's
MacBook Air) had no timeout, so it ran Playwright's default 30s while
``tools/neo_pane.py`` gave up at 30s; the step kept ``act_lock`` and the
turn's retry queued behind an orphan whose picture went to nobody.

Now a screenshot gets a short server timeout, one bring-to-front retry, then
422 screenshot_stalled; and every act is capped below the CLI's max. Real
Chromium (``_run_session``) on a local page; only the page's screenshot /
reload are made to hang, like the Air's Chrome did.
"""
import asyncio
import http.server
import json
import pathlib
import sys
import threading
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from fastapi import WebSocketDisconnect  # noqa: E402

from neo.web import pane_tabs as tabs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

REQ = "owner@example.org"
PAGE = b"<html><head><title>Stalls</title></head><body><p>hello</p></body></html>"


def _clear():
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES, bs._LAST_FRAME):
        d.clear()
    tabs.clear()


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    pytest.importorskip("playwright.async_api")
    _clear()
    monkeypatch.delenv("BROWSER_PANE_GRACE_SECS", raising=False)
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    yield
    _clear()


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(PAGE)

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

    async def send_text(self, text):
        m = json.loads(text)
        if m.get("t") == "frame":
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


class _Req:
    def __init__(self, who, body=None):
        self.session = {"user": {"email": who}}
        self._body = body or {}
        self.app = None

    async def json(self):
        return dict(self._body)


async def _act(task, body):
    r = await bs.browser_pane_act(_Req(REQ, body), task)
    return r.status_code, json.loads(r.body)


def _hang_like_playwright(calls):
    """A frame Chrome never produces: honour ``timeout`` (Playwright's
    default 30s when none is passed) and then raise its TimeoutError."""
    from playwright.async_api import TimeoutError as PWTimeout

    async def hang(*_a, timeout=None, **_k):
        calls.append(timeout)
        await asyncio.sleep((30000 if timeout is None else timeout) / 1000)
        raise PWTimeout(f"Timeout {timeout}ms exceeded.")
    return hang


def _run(task, site, body):
    async def go():
        ws = _WS()
        run = asyncio.create_task(bs._run_session(ws, bs.WEB_PLATFORM, None, task,
                                                  requester=REQ, start_url=site + "/"))
        try:
            try:
                await asyncio.wait_for(ws.ready.wait(), READY_WAIT_S)
            except asyncio.TimeoutError:
                pytest.skip("chromium unavailable")
            for _ in range(200):
                if (bs._PANE_SESSIONS.get((task, bs.WEB_PLATFORM)) or {}).get("ws") is ws:
                    break
                await asyncio.sleep(0.05)
            ws.q.put_nowait({"t": "control", "who": "neo"})
            await asyncio.sleep(0.3)
            await body()
        finally:
            # The X while Neo holds the wheel only detaches the viewer.
            await bs.close_pane(task, REQ)
            try:
                await asyncio.wait_for(run, 30)
            except Exception:  # noqa: BLE001
                run.cancel()
    asyncio.run(go())


def _page_class():
    from playwright.async_api import Page
    return Page


def test_stalled_screenshot_answers_422_and_frees_the_lock(monkeypatch, site):
    monkeypatch.setattr(bs, "_PANE_SHOT_TIMEOUT_MS", 600, raising=False)
    monkeypatch.setattr(bs, "_PANE_SHOT_RETRY_MS", 300, raising=False)
    calls: list = []
    monkeypatch.setattr(_page_class(), "screenshot", _hang_like_playwright(calls))
    task = 4262

    async def body():
        t0 = time.monotonic()
        code, out = await asyncio.wait_for(_act(task, {"action": "screenshot"}), 10)
        took = time.monotonic() - t0
        assert code == 422, out
        assert out["error"] == "screenshot_stalled" and out["hint"] == "use read", out
        assert "jpeg_b64" not in out
        assert took < 8, took
        # One try, one retry after bring-to-front, both with a server timeout.
        assert calls == [600, 300], calls
        assert not any(lk.locked() for lk in bs._ACT_LOCKS.values()), "act_lock held"
        # The very next step runs at once: nothing queued behind an orphan.
        code, out = await asyncio.wait_for(_act(task, {"action": "read"}), 5)
        assert code == 200 and "hello" in out["text"], out
    _run(task, site, body)


def test_screenshot_recovers_after_bring_to_front(monkeypatch, site):
    monkeypatch.setattr(bs, "_PANE_SHOT_TIMEOUT_MS", 600, raising=False)
    real = _page_class().screenshot
    calls: list = []
    hang = _hang_like_playwright(calls)

    async def first_hangs(self, *a, **k):
        if not calls:
            return await hang(self, *a, **k)
        calls.append(k.get("timeout"))
        return await real(self, *a, **k)
    monkeypatch.setattr(_page_class(), "screenshot", first_hangs)
    task = 4263

    async def body():
        code, out = await asyncio.wait_for(_act(task, {"action": "screenshot"}), 15)
        assert code == 200 and out.get("jpeg_b64"), out
        assert len(calls) == 2 and calls[0] == 600, calls
    _run(task, site, body)


def test_no_act_outlives_the_cap_and_the_lock_is_freed(monkeypatch, site):
    monkeypatch.setattr(bs, "_PANE_ACT_CAP_S", 1.0, raising=False)
    calls: list = []
    monkeypatch.setattr(_page_class(), "reload", _hang_like_playwright(calls))
    task = 4264

    async def body():
        t0 = time.monotonic()
        code, out = await asyncio.wait_for(_act(task, {"action": "reload"}), 15)
        took = time.monotonic() - t0
        assert code == 504, out
        assert out["ok"] is False and out["error"] == "step_timeout", out
        assert out["action"] == "reload"
        assert took < 10, took
        assert not any(lk.locked() for lk in bs._ACT_LOCKS.values()), "act_lock held"
        code, out = await asyncio.wait_for(_act(task, {"action": "read"}), 5)
        assert code == 200 and "hello" in out["text"], out
    _run(task, site, body)


def test_the_cap_sits_under_the_cli_budget():
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "tools"))
    import neo_pane
    assert bs._PANE_ACT_CAP_S <= neo_pane.STEP_MAX_S - 2
    # Try + retry (+ the 3s bring-to-front) fit inside the CLI's default step.
    assert (bs._PANE_SHOT_TIMEOUT_MS + bs._PANE_SHOT_RETRY_MS) / 1000 + 3 < neo_pane.STEP_DEFAULT_S
