"""A CLOSED pane stays drivable for the park window.

Neo must be able to keep working in a browser after the person leaves. Before this, the
pane socket dropping took the task's driver with it, and every pane_act /
pane_pilot after that answered 404 no_pane, while the parked page (server)
or the still-open tab (desktop bridge) sat there undrivable.

Now a step on a parked pane re-adopts it in a HEADLESS session and drives
it; with no human surface Neo needs no "Let Neo drive" tap; the human
reconnecting gets the wheel back on the very page Neo left; another user,
an explicit close and the 3h grace still end it.

Real Chromium throughout; the "desktop bridge" is a second real Chromium
with a DevTools port standing in for the Mac's Chrome behind the tunnel.
"""
import asyncio
import http.server
import json
import pathlib
import socket
import sys
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from fastapi import WebSocketDisconnect  # noqa: E402

from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

REQ = "owner@example.com"
OTHER = "intruder@example.com"
PAGES = {
    "/checkout": b'<html><head><title>Checkout</title></head><body>'
                 b'<input id="addr" name="addr"></body></html>',
    "/billing": b'<html><head><title>Billing</title></head><body>'
                b'<input id="card" name="card"></body></html>',
}


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES, bs._PANE_WHEEL):
        d.clear()
    monkeypatch.delenv("BROWSER_PANE_GRACE_SECS", raising=False)
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    yield
    for d in (bs._PARKED, bs._LIVE_PANES, bs._PANES, bs._PANE_DRIVERS,
              bs._PANE_SESSIONS, bs._PANE_NOTES, bs._PANE_WHEEL):
        d.clear()


@pytest.fixture
def site():
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = PAGES.get(self.path.split("?")[0], PAGES["/checkout"])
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
    """The human's pane socket, driven by the test through a queue."""

    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.app = None
        self.ready = asyncio.Event()

    async def send_text(self, text):
        m = json.loads(text)
        if m.get("t") != "frame":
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
    """What a turn's request looks like to the route (token -> session user)."""

    def __init__(self, who, body=None):
        self.session = {"user": {"email": who}}
        self._body = body or {}
        self.app = None

    async def json(self):
        return dict(self._body)


async def _act(task, who, body):
    r = await bs.browser_pane_act(_Req(who, body), task)
    return r.status_code, json.loads(r.body)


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
    for _ in range(200):  # the driver registers just after "ready"
        if (bs._PANE_SESSIONS.get((task, bs.WEB_PLATFORM)) or {}).get("ws") is ws:
            break
        await asyncio.sleep(0.05)
    return ws, run


async def _settle_headless():
    for t in list(bs._HEADLESS_TASKS):
        try:
            await asyncio.wait_for(t, 30)
        except Exception:  # noqa: BLE001
            pass


# --- server runtime ----------------------------------------------------------

def test_server_pane_closed_neo_drives_it_then_the_human_gets_the_wheel_back(
        monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    task, key = 3936, (3936, REQ)

    async def go():
        ws1, s1 = await _open(task, site + "/checkout")
        # The human is looking: the wheel is theirs, as today.
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 409 and out["error"] == "human_driving"
        ws1.q.put_nowait(None)                       # pane closed on the phone
        await asyncio.wait_for(s1, 30)
        page = bs._PARKED[key]["page"]
        parked_at = bs._PARKED[key]["parked_at"]
        assert (await _status(task, REQ))["drivable"] is True

        # Nobody is looking: Neo drives the PARKED page, no tap needed.
        code, out = await _act(task, REQ, {"action": "type", "selector": "#addr",
                                           "text": "123 Main St"})
        assert code == 200, out
        code, out = await _act(task, REQ, {"action": "goto", "url": site + "/billing"})
        assert code == 200 and out["title"] == "Billing", out
        assert bs._pane_driver(task, REQ, None)["ws"].headless is True

        # Another user never drives it.
        code, out = await _act(task, OTHER, {"action": "read"})
        assert code == 404 and out["error"] == "no_pane"

        # The human comes back: same page, as Neo left it. Reopening is not
        # a tap: Neo held the wheel last, so Neo still holds it
        # until the human taps "Take over".
        ws2, s2 = await _open(task, site + "/checkout")
        await _settle_headless()
        ready = next(m for m in ws2.sent if m.get("t") == "ready")
        assert ready["url"] == site + "/billing" and ready["control"] == "neo"
        assert bs._pane_driver(task, REQ, None)["ws"] is ws2
        assert bs._PARKED.get(key) is None
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 200, out
        ws2.q.put_nowait({"t": "control", "who": "you"})   # the tap
        for _ in range(100):
            if (bs._PANES.get(task) or {}).get("control") == "you":
                break
            await asyncio.sleep(0.05)
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 409 and out["error"] == "human_driving"
        assert not page.is_closed()

        # The human leaves again: a NEW grace window (theirs), not Neo's.
        ws2.q.put_nowait(None)
        await asyncio.wait_for(s2, 30)
        assert bs._PARKED[key]["page"] is page
        assert bs._PARKED[key]["parked_at"] >= parked_at

        # Explicit close kills it: no re-adoption afterwards.
        assert await bs.close_pane(task, REQ) is True
        assert page.is_closed()
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 404 and out["error"] == "no_pane"
        assert (await _status(task, REQ)).get("drivable") is not True
    asyncio.run(go())


def test_neo_steps_never_stretch_the_grace_and_expiry_kills_the_headless_session(
        monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "HEADLESS_TICK_SECS", 0.05)
    clock = {"t": 1_000_000.0}
    monkeypatch.setattr(bs, "_now", lambda: clock["t"])
    task, key = 3937, (3937, REQ)

    async def go():
        ws1, s1 = await _open(task, site + "/checkout")
        ws1.q.put_nowait(None)
        await asyncio.wait_for(s1, 30)
        entry = bs._PARKED[key]
        page, ctx = entry["page"], entry["context"]
        clock["t"] += 3600
        code, _ = await _act(task, REQ, {"action": "read"})
        assert code == 200
        # The headless session going idle re-parks with the HUMAN's time.
        monkeypatch.setattr(bs, "HEADLESS_IDLE_SECS", 0.0)
        await _settle_headless()
        assert bs._PARKED[key]["parked_at"] == 1_000_000.0
        monkeypatch.setattr(bs, "HEADLESS_IDLE_SECS", 300.0)

        # Re-adopted again, then the 3h grace runs out mid-session: closed
        # for good, not parked again.
        code, _ = await _act(task, REQ, {"action": "read"})
        assert code == 200
        clock["t"] = 1_000_000.0 + 10800 + 1
        await _settle_headless()
        assert key not in bs._PARKED
        assert page.is_closed()
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 404 and out["error"] == "no_pane"
        del ctx
    asyncio.run(go())


def test_a_parked_pane_past_its_grace_is_not_readopted(monkeypatch):
    clock = {"t": 0.0}
    monkeypatch.setattr(bs, "_now", lambda: clock["t"])
    spawned = []

    async def fake_run(*a, **k):
        spawned.append(a)
    monkeypatch.setattr(bs, "_run_session", fake_run)

    class C:
        closed = 0

        async def close(self):
            C.closed += 1

    class P:
        url = "https://x.example/"

        def is_closed(self):
            return False

    async def go():
        await bs._park_pane((40, REQ), {"pw": None, "browser": C(), "context": C(),
                                        "page": P(), "url": P.url, "start_url": P.url})
        bs._note_pane(40, REQ, live=False, parked=True, url=P.url)
        assert (await _status(40, REQ))["drivable"] is True
        clock["t"] += 10801
        assert (await _status(40, REQ))["drivable"] is False
        code, out = await _act(40, REQ, {"action": "read"})
        assert code == 404 and out["error"] == "no_pane"
    asyncio.run(go())
    assert spawned == [] and (40, REQ) not in bs._PARKED and C.closed == 2


def test_another_user_never_triggers_a_readopt(monkeypatch):
    spawned = []

    async def fake_run(*a, **k):
        spawned.append(a)
    monkeypatch.setattr(bs, "_run_session", fake_run)

    class P:
        def is_closed(self):
            return False

    async def go():
        await bs._park_pane((41, REQ), {"page": P(), "url": "", "start_url": "https://x/"})
        assert (await _status(41, OTHER)).get("drivable") is not True
        code, _ = await _act(41, OTHER, {"action": "read"})
        assert code == 404
        r = await bs.browser_pane_pilot(_Req(OTHER, {"goal": "Sign in"}), 41)
        assert r.status_code == 404
    asyncio.run(go())
    assert spawned == [] and (41, REQ) in bs._PARKED


# --- desktop runtime (a real Chrome behind a DevTools port = the bridge) -----

def _free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Devices:
    """Stand-in for neo.core.devices: find_device() answers with whatever
    presence dict (or None, i.e. offline/unreachable) the test hands in."""

    def __init__(self, device=None):
        self._device = device

    def cdp_headers(self, *a, **k):
        return {}

    def remember_pick(self, *a, **k):
        pass

    def find_device(self, requester, ref):
        if self._device and (not ref or ref == self._device.get("device_id")):
            return self._device
        return None


def test_desktop_pane_closed_neo_drives_the_same_bridge_tab(monkeypatch, site):
    pa = pytest.importorskip("playwright.async_api")
    port = _free_port()
    dev = {"cdp_url": f"http://127.0.0.1:{port}", "device_id": "mac-1",
           "label": "Mac", "bridge_ready": True}
    picks = []

    def fake_device_for(r, rt="auto", **_k):
        picks.append((r, rt))
        return dev if r == REQ and rt in ("auto", "mac-1") else None
    monkeypatch.setattr(bs, "_device_for", fake_device_for)
    monkeypatch.setattr(bs, "_devices", lambda: _Devices(dev))
    task, key = 3938, (3938, REQ)

    async def go():
        pw = await pa.async_playwright().start()
        try:
            mac = await pw.chromium.launch(args=[f"--remote-debugging-port={port}"])
        except Exception:  # noqa: BLE001
            await pw.stop()
            pytest.skip("chromium unavailable")
        try:
            mac_cdp = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")

            def mac_pages():
                return [p for c in mac_cdp.contexts for p in c.pages]

            ws1, s1 = await _open(task, site + "/checkout")
            assert next(m for m in ws1.sent if m.get("t") == "ready")["where"] == "device"
            ws1.q.put_nowait(None)                   # the phone's pane closes
            await asyncio.wait_for(s1, 30)
            entry = bs._PARKED[key]
            assert entry["desktop"] and entry["device_id"] == "mac-1" and entry["target_id"]
            n_tabs = len(mac_pages())
            assert (await _status(task, REQ))["drivable"] is True

            # Neo drives the tab still open in the human's Chrome.
            code, out = await _act(task, REQ, {"action": "goto", "url": site + "/billing"})
            assert code == 200 and out["title"] == "Billing", out
            assert picks[-1] == (REQ, "mac-1"), "re-adopted on the SAME device"
            assert len(mac_pages()) == n_tabs, "the same tab, not a new one"
            code, _ = await _act(task, OTHER, {"action": "read"})
            assert code == 404

            # The human reconnects: THAT tab (on /billing), not a stale one
            # still matching the start URL. Neo drove it last, so Neo still
            # holds the wheel (a reconnect is not a tap) until the
            # human taps "Take over".
            ws2, s2 = await _open(task, site + "/checkout")
            await _settle_headless()
            ready = next(m for m in ws2.sent if m.get("t") == "ready")
            assert ready["url"] == site + "/billing" and ready["control"] == "neo"
            assert len(mac_pages()) == n_tabs
            code, out = await _act(task, REQ, {"action": "read"})
            assert code == 200, out
            ws2.q.put_nowait({"t": "control", "who": "you"})
            for _ in range(100):
                if (bs._PANES.get(task) or {}).get("control") == "you":
                    break
                await asyncio.sleep(0.05)
            code, out = await _act(task, REQ, {"action": "read"})
            assert code == 409 and out["error"] == "human_driving"

            # Explicit close: no longer drivable (the tab is the human's).
            assert await bs.close_pane(task, REQ) is True
            await asyncio.wait_for(s2, 30)
            assert key not in bs._PARKED
            code, _ = await _act(task, REQ, {"action": "read"})
            assert code == 404
        finally:
            await mac.close()
            await pw.stop()
    asyncio.run(go())


def test_desktop_readopt_refuses_a_server_browser_when_the_mac_is_offline(monkeypatch):
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_devices", lambda: _Devices())
    launched = []

    class _PW:
        class chromium:  # noqa: N801
            @staticmethod
            async def launch(**k):
                launched.append(k)
                raise RuntimeError("must not launch")

        async def stop(self):
            pass

    class _Starter:
        async def start(self):
            return _PW()
    import playwright.async_api as pa
    monkeypatch.setattr(pa, "async_playwright", lambda: _Starter())

    async def go():
        await bs._park_pane((42, REQ), {"desktop": True, "device_id": "mac-1",
                                        "target_id": "T1", "url": "", "start_url": "https://x/"})
        before = bs._PARKED[(42, REQ)]["parked_at"]
        # The bridge is refusing connections, not gone: a failed re-adopt is
        # a 503 naming the real reason, never the flat 404 that reads as "the
        # pane is gone".
        code, out = await _act(42, REQ, {"action": "read"})
        assert code == 503 and out["error"] == "runtime_unreachable" and out["parked"] is True
        await _settle_headless()
        assert bs._PARKED[(42, REQ)]["parked_at"] == before, "re-parked, grace untouched"
        status = await _status(42, REQ)
        assert status["drivable"] is False and status["drivable_reason"] == "runtime_unreachable"
    asyncio.run(go())
    assert launched == []


def test_pane_status_drivable_tracks_the_bridge_not_just_the_grace_window(monkeypatch):
    """pane_status must not say ``drivable: True`` off elapsed time alone when
    the parked tab's own device is unreachable: with the
    pane closed and the Mac's bridge refusing connections, the status once
    still read drivable=True with nothing able to re-attach. No
    chromium needed: this is a pure status check against a stub device."""
    dev = {"cdp_url": "http://127.0.0.1:1", "device_id": "mac-1",
           "label": "Mac", "bridge_ready": True}
    devices = {"d": _Devices(dev)}
    monkeypatch.setattr(bs, "_devices", lambda: devices["d"])

    async def go():
        await bs._park_pane((43, REQ), {"desktop": True, "device_id": "mac-1",
                                        "target_id": "T1", "url": "",
                                        "start_url": "https://x/"})
        bs._note_pane(43, REQ, parked=True, url="")
        assert (await _status(43, REQ))["drivable"] is True

        # The bridge goes dark: still well inside the grace window, but no
        # longer reachable — drivable must flip to False, with a reason.
        dev["bridge_ready"] = False
        status = await _status(43, REQ)
        assert status["drivable"] is False
        assert status["drivable_reason"] == "runtime_unreachable"
        assert status["parked"] is True, "still parked — never read as closed"

        # The bridge comes back: Neo can reattach without Avery reopening
        # anything, so drivable flips back on its own.
        dev["bridge_ready"] = True
        status = await _status(43, REQ)
        assert status["drivable"] is True and "drivable_reason" not in status
    asyncio.run(go())
