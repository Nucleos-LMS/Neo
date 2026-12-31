"""A link clicked in a thread opens a NEW pane tab, never the agent's.

Regression: a user clicked a Drive link in a Neo thread while Neo was working
in a signed-in vendor site in the pane. The pane socket re-adopted the thread's
current tab -- the agent's signed-in vendor tab -- and then
``page.goto(<the Drive link>)`` on it, destroying the session.

Now the SPA's link click sends ``?newtab=1`` (one shot) and ``_run_session``
opens the link in a NEW task tab of the same browser; the existing tab is
neither adopted nor navigated.
"""
import asyncio
import http.server
import pathlib
import sys
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web import pane_tabs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_parking import _WS  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

REQ = "avery@example.com"
TASK = 4341


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS):
        d.clear()
    pane_tabs.clear()
    monkeypatch.delenv("BROWSER_PANE_GRACE_SECS", raising=False)
    yield
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS):
        d.clear()
    pane_tabs.clear()


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(f"<html><body><h1>{self.path}</h1></body></html>".encode())

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def test_clicked_link_opens_a_new_tab_and_never_navigates_the_agents_tab(monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    vendor, drive = f"{site}/vendor/accounts", f"{site}/drive/file"

    async def go():
        # The agent's tab: signed in to the vendor, then the socket drops
        # (parked, as a worker's pane is between steps).
        ws1 = _WS()
        s1 = asyncio.create_task(bs._run_session(ws1, bs.WEB_PLATFORM, None, TASK,
                                                 requester=REQ, start_url=vendor))
        try:
            await asyncio.wait_for(ws1.ready.wait(), READY_WAIT_S)
        except asyncio.TimeoutError:
            s1.cancel()
            pytest.skip("chromium unavailable")
        await asyncio.sleep(0.5)  # "ready" goes out just before the tab binds
        ws1.q.put_nowait(None)
        await asyncio.wait_for(s1, 30)
        entry = bs._PARKED[(TASK, REQ)]
        agent_page, ctx, agent_tab = entry["page"], entry["context"], entry["tab_id"]
        assert agent_tab
        assert agent_page.url == vendor

        # The user clicks a Drive link in the thread: ?newtab=1.
        ws2 = _WS()
        s2 = asyncio.create_task(bs._run_session(ws2, bs.WEB_PLATFORM, None, TASK,
                                                 requester=REQ, start_url=drive,
                                                 new_tab=True))
        try:
            await asyncio.wait_for(ws2.ready.wait(), 60)
            await asyncio.sleep(0.5)
            ready = next(m for m in ws2.sent if m.get("t") == "ready")
            assert ready["url"] == drive
            # The agent's tab is untouched: open, still on the vendor.
            assert not agent_page.is_closed()
            assert agent_page.url == vendor, "the clicked link navigated the agent's tab"
            # The link has its own tab, in the SAME browser (cookies kept),
            # and the view switched to it.
            assert len([p for p in ctx.pages if not p.is_closed()]) == 2
            cur = bs._tabs.current(TASK, REQ, bs.WEB_PLATFORM)
            assert cur["id"] != agent_tab
            assert bs._tabs.get(TASK, REQ, agent_tab) is not None
        finally:
            ws2.q.put_nowait({"t": "close"})
            try:
                await asyncio.wait_for(s2, 30)
            except BaseException:  # noqa: BLE001 — never hang the suite
                s2.cancel()
            try:
                await ctx.close()
            except Exception:  # noqa: BLE001
                pass
            for e in list(bs._PARKED.values()):
                for k in ("context", "browser", "pw"):
                    try:
                        o = e.get(k)
                        await (o.stop() if k == "pw" else o.close())
                    except Exception:  # noqa: BLE001
                        pass
            bs._PARKED.clear()
    asyncio.run(go())


class _FakeSocket:
    def __init__(self, qs):
        self.query_params = qs
        self.session = {"user": {"email": REQ}}
        self.headers = {}
        self.sent = []

    async def accept(self):
        pass

    async def send_text(self, t):
        self.sent.append(t)

    async def close(self, code=1000):
        pass


@pytest.mark.parametrize("qs,want", [
    ({"url": "https://drive.google.com/x", "task": "4341", "newtab": "1"}, True),
    ({"url": "https://drive.google.com/x", "task": "4341"}, False),
])
def test_ws_passes_newtab_through_to_the_session(monkeypatch, qs, want):
    seen = {}

    async def fake_run(ws, platform, sb, task, **kw):
        seen.update(kw, task=task)
    monkeypatch.setattr(bs, "_run_session", fake_run)
    monkeypatch.setattr(bs, "_social_browser", lambda: None)
    monkeypatch.setattr(bs, "_needs_server_browser", lambda *a, **k: False)
    asyncio.run(bs.browser_session_ws(_FakeSocket(qs), bs.WEB_PLATFORM))
    assert seen.get("task") == 4341
    assert seen.get("new_tab") is want
