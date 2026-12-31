"""Pane tab tracking: popups are thread tabs, and url/title stay on their id.

Observed live (desktop runtime, 3 pane tabs): a site's sign-in
opened its account page in a NEW window that neither pane_status tabs[] nor
the broker listed, so the agent could not see or read it; and status paired
one tab's id with another page's URL/title (the followed popup's info was
written under its opener's id, and the broker's lagging URL was copied back
over the pane's fresh one).

Fixed: every popup a pane tab opens is registered under its OWN target id
(origin "popup") in the thread's list and in the broker for that task, and
ends with the run; url and title are read together off each target.
Real Chromium for the popup flow; the sync rule is pure.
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

from neo.domain import browser_broker as bb  # noqa: E402
from neo.web import browser_broker_glue as glue  # noqa: E402
from neo.web import pane_tabs as tabs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S, cancel_leftover_tasks

REQ = "owner@example.com"

PAGES = {
    "/start": b'<html><head><title>Start</title></head><body>'
              b'<a id="pop" href="/account" target="_blank">open</a>'
              b'<button id="win" onclick="window.open(\'/second\', \'w2\', '
              b'\'width=400,height=400\')">win</button></body></html>',
    "/account": b'<html><head><title>Account</title></head><body>acct</body></html>',
    "/second": b'<html><head><title>Second</title></head><body>two</body></html>',
    "/other": b'<html><head><title>Other</title></head><body>other</body></html>',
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
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    yield
    _clear()


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = PAGES.get(self.path.split("?")[0], PAGES["/other"])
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


async def _status(task):
    r = await bs.browser_pane_status(_Req(REQ), task)
    return json.loads(r.body)


async def _open(task, url):
    ws = _WS()
    run = asyncio.create_task(bs._run_session(ws, bs.WEB_PLATFORM, None, task,
                                              requester=REQ, start_url=url))
    try:
        await asyncio.wait_for(ws.ready.wait(), READY_WAIT_S)
    except asyncio.TimeoutError:
        run.cancel()
        pytest.skip("chromium unavailable")
    for _ in range(200):
        if (bs._PANE_SESSIONS.get((task, bs.WEB_PLATFORM)) or {}).get("ws") is ws:
            break
        await asyncio.sleep(0.05)
    ws.q.put_nowait({"t": "control", "who": "neo"})
    await asyncio.sleep(0.2)
    return ws, run


async def _until(pred, secs=15.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        got = await pred()
        if got:
            return got
        await asyncio.sleep(0.1)
    return await pred()


def _run(go):
    pytest.importorskip("playwright.async_api")

    async def wrapped():
        try:
            await go()
        finally:
            await cancel_leftover_tasks(5)
    asyncio.run(wrapped())


def _by_id(st):
    return {t["id"]: t for t in st.get("tabs") or []}


def test_popup_from_a_pane_tab_is_listed_in_status_and_broker(site):
    async def go():
        task = 7101
        ws, s = await _open(task, site + "/start")
        opener = (await _status(task))["tab_id"]
        code, out = await _act(task, {"action": "click", "selector": "#pop"})
        assert code == 200, out

        async def popup_listed():
            st = await _status(task)
            pops = [t for t in st["tabs"] if t["origin"] == "popup"]
            ok = pops and pops[0]["title"] == "Account" and st["tab_id"] == pops[0]["id"]
            return (st, pops[0]) if ok else None
        got = await popup_listed() or await _until(popup_listed)
        assert got, (await _status(task))
        st, pop = got
        assert pop["id"] != opener
        assert pop["url"].endswith("/account") and pop["title"] == "Account"
        # The opener keeps ITS OWN url/title — never the popup's.
        assert _by_id(st)[opener]["url"].endswith("/start")
        assert _by_id(st)[opener]["title"] == "Start"
        # The stream followed the popup: the BOUND tab is the popup's own id.
        assert st["tab_id"] == pop["id"]
        # The broker holds it for this task, as a popup of the opener.
        held = {t["id"]: t for t in bb.list_for_thread(task, REQ)}
        assert pop["id"] in held and held[pop["id"]]["popup"] is True
        assert held[pop["id"]]["opener"] == opener
        r = await bs.browser_broker_tabs(_Req(REQ), task)
        assert pop["id"] in {t["id"] for t in json.loads(r.body)["tabs"]}
        # ...and the requester's index lists it too.
        r = bs.browser_tabs_index(_Req(REQ))
        assert pop["id"] in {t["id"] for t in json.loads(r.body)["tabs"]}
        # A step on the popup reads the popup.
        code, out = await _act(task, {"action": "read", "tab": pop["id"]})
        assert code == 200 and out["tab"] == pop["id"] and out["title"] == "Account", out
        # The popup closes with the run, like every other pane tab.
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s, 30)
        st = await _status(task)
        assert pop["id"] not in _by_id(st)
        assert pop["id"] not in {t["id"] for t in bb.list_for_thread(task, REQ)}
    _run(go)


def test_url_and_title_stay_matched_to_id_after_reorder_and_navigation(site):
    async def go():
        task = 7102
        ws, s = await _open(task, site + "/start")
        a = (await _status(task))["tab_id"]
        code, out = await _act(task, {"action": "new_tab", "url": site + "/other"})
        assert code == 200, out
        b = out["tab"]
        # A window.open popup from the shown tab.
        code, out = await _act(task, {"action": "click", "selector": "#win"})
        assert code == 200, out

        async def three():
            st = await _status(task)
            # listed AND followed (the stream binds the popup's own id)
            return st if len(st["tabs"]) == 3 and st["tab_id"] not in (a, b) else None
        st = await _until(three)
        assert st, await _status(task)
        pop = [t["id"] for t in st["tabs"] if t["id"] not in (a, b)][0]
        # Reorder: switch the shown tab to B, then navigate A in the
        # background and the popup too; every id keeps ITS page's url+title.
        code, out = await _act(task, {"action": "switch", "tab": b})
        assert code == 200, out
        code, out = await _act(task, {"action": "goto", "url": site + "/account",
                                      "tab": a})
        assert code == 200 and out["tab"] == a, out
        code, out = await _act(task, {"action": "goto", "url": site + "/start",
                                      "tab": pop})
        assert code == 200 and out["tab"] == pop, out
        # The broker's (stale) copy of a pane tab never wins over the pane.
        bb.adopt_tab(task=task, requester=REQ, target_id=b, surface="server",
                     url=site + "/stale", title="Stale")
        await glue.sync_tick(tabs, bs.close_tab, bs._broker_close_unlisted,
                             bs._broadcast_tabs)
        st = await _status(task)
        got = {i: (t["url"].rsplit("/", 1)[-1], t["title"]) for i, t in _by_id(st).items()}
        assert got == {a: ("account", "Account"), b: ("other", "Other"),
                       pop: ("start", "Start")}, got
        assert st["tab_id"] == b
        await bs.close_pane(task, REQ)
        await asyncio.wait_for(s, 30)
    _run(go)


def test_sync_never_pairs_a_pane_tab_with_the_brokers_stale_url(monkeypatch, tmp_path):
    """Pure: the broker only describes app-run tabs; pane-origin tabs keep the
    url/title the pane read off the target, and an app tab takes url AND
    title together."""
    tabs.register(7103, REQ, "PANE1", runtime="server", url="https://b.example/acct",
                  title="Acct", origin="pane")
    tabs.register(7103, REQ, "APP1", runtime="server", url="https://a.example/x",
                  title="X", origin="app_run", current=False)
    bb.adopt_tab(task=7103, requester=REQ, target_id="PANE1", surface="server",
                 url="https://a.example/sign-in", title="")
    bb.adopt_tab(task=7103, requester=REQ, target_id="APP1", surface="server",
                 url="https://a.example/y", title="")

    async def nop(*_a, **_k):
        return False
    asyncio.run(glue.sync_tick(tabs, nop, nop, nop))
    p = tabs.get(7103, REQ, "PANE1")
    assert (p["url"], p["title"]) == ("https://b.example/acct", "Acct")
    a = tabs.get(7103, REQ, "APP1")
    assert (a["url"], a["title"]) == ("https://a.example/y", ""), \
        "an app tab's title moves with its url, never left from the old page"


def test_status_refreshes_each_tab_from_its_own_target():
    """pane_status re-reads url/title per target id from the live session —
    never zipped by position."""
    tabs.register(7104, REQ, "T1", runtime="server", url="https://one.example/",
                  title="One", origin="pane")
    tabs.register(7104, REQ, "T2", runtime="server", url="https://two.example/",
                  title="Two", origin="pane", current=False)

    async def info():
        # dict order deliberately reversed from the list order
        return {"T2": {"url": "https://one.example/now", "title": "One now"},
                "T1": {"url": "https://two.example/now", "title": "Two now"}}

    class _Sock:
        async def send_text(self, _t):
            pass
    bs._PANE_SESSIONS[(7104, bs.WEB_PLATFORM)] = {
        "requester": REQ, "ws": _Sock(), "tab_info": info, "tab": lambda: "T1"}
    asyncio.run(bs._refresh_tab_info(7104, REQ))
    assert (tabs.get(7104, REQ, "T1")["url"], tabs.get(7104, REQ, "T1")["title"]) == \
        ("https://two.example/now", "Two now")
    assert (tabs.get(7104, REQ, "T2")["url"], tabs.get(7104, REQ, "T2")["title"]) == \
        ("https://one.example/now", "One now")
