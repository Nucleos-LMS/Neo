"""A Neo TURN drives the requester's right-pane browser, end to end.

Neo must be able to control the pane itself, not only show it. Nothing here is faked except the human's half of the
pane socket: the real browser_session router sits behind the real
TurnTokenAuthMiddleware + SessionMiddleware, the request arrives over a
loopback ASGI client carrying a real minted X-Neo-Turn-Token, and the pane
is a real Chromium session (`_run_session`) on a local form page.

The run proves, in order:
  1. no token -> 401; another requester's token -> 404 (the pane is scoped).
  2. the human is driving -> 409 human_driving, and the pane is ASKED.
  3. the human taps "Let Neo drive" -> the waiting act goes through, and the
     pane is told "driver: neo" (what renders "Neo is driving").
  4. goto + type + read + screenshot all land on the pane's own tab.

Set PANE_PROOF_DIR to keep the screenshot (avdjob/pane/ for the result).
"""
import asyncio
import base64
import http.server
import json
import os
import pathlib
import sys
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from fastapi import FastAPI, WebSocketDisconnect  # noqa: E402
from starlette.middleware.sessions import SessionMiddleware  # noqa: E402

from neo.core import turn_principal as tp  # noqa: E402
from neo.web import turn_auth  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

REQ = "owner@example.com"
TASK = 3894
PAGES = {
    "/checkout": b'<html><head><title>Checkout</title></head><body><h1>Checkout</h1>'
                 b'<form><label for="addr">Address line 1</label><input id="addr" name="addr">'
                 b'</form></body></html>',
    "/billing": b'<html><head><title>Billing</title></head><body><h1>Billing details</h1>'
                b'<form><label for="card">Name on card</label><input id="card" name="card">'
                b'</form></body></html>',
}


class _Store:
    def get_user(self, email):
        if email in (REQ, "intruder@example.com"):
            return {"id": 1, "name": "Test", "role": "super_admin"}
        return None

    def log_turn_audit(self, *a, **k):
        pass


class _PaneWS:
    """The human's pane: records what the server tells it, taps on request."""

    def __init__(self):
        self.q: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.ready = asyncio.Event()
        self.asked = asyncio.Event()

    async def send_text(self, text):
        m = json.loads(text)
        if m.get("t") != "frame":
            self.sent.append(m)
        if m.get("t") == "ready":
            self.ready.set()
        if m.get("t") == "control_request":
            self.asked.set()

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


def _app():
    app = FastAPI()
    app.include_router(bs.router)
    app.add_middleware(turn_auth.TurnTokenAuthMiddleware)   # inner
    app.add_middleware(SessionMiddleware, secret_key="test-only")  # outer
    app.state.store = _Store()
    return app


def test_a_turn_drives_the_pane_end_to_end(monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    httpx = pytest.importorskip("httpx")
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    monkeypatch.setenv("NEO_TURN_API_AUTH", "1")
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)   # the local test site
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    bs._PANE_DRIVERS.clear()
    bs._PARKED.clear()
    bs._LIVE_PANES.clear()
    tok = tp.mint(TASK, REQ)
    other = tp.mint(TASK, "intruder@example.com")
    proof = os.environ.get("PANE_PROOF_DIR")

    async def go():
        pane = _PaneWS()
        sess = asyncio.create_task(bs._run_session(
            pane, bs.WEB_PLATFORM, None, TASK, requester=REQ, start_url=site + "/checkout"))
        try:
            await asyncio.wait_for(pane.ready.wait(), READY_WAIT_S)
        except asyncio.TimeoutError:
            sess.cancel()
            pytest.skip("chromium unavailable")
        try:
            await _drive(pane)
        finally:
            pane.q.put_nowait({"t": "close"})
            done, _ = await asyncio.wait({sess}, timeout=3)
            if not done:
                # The X while Neo holds the wheel only detaches the viewer;
                # ending the session is the explicit stop.
                await bs.close_pane(TASK, REQ)
            try:
                await asyncio.wait_for(sess, 30)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001
                sess.cancel()

    async def _drive(pane):
        transport = httpx.ASGITransport(app=_app(), client=("127.0.0.1", 50123))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            url = f"/api/browser-pane/{TASK}/act"
            H = {"X-Neo-Turn-Token": tok}

            # 1. scoped
            r = await c.post(url, json={"action": "read"})
            assert r.status_code == 401
            r = await c.post(url, json={"action": "read"}, headers={"X-Neo-Turn-Token": other})
            assert r.status_code == 404 and r.json()["error"] == "no_pane"
            for _ in range(100):   # the driver registers just after "ready"
                st = await c.get(f"/api/browser-pane/{TASK}", headers=H)
                if st.json().get("drivable"):
                    break
                await asyncio.sleep(0.1)
            assert st.status_code == 200 and st.json()["open"] is True
            assert st.json()["drivable"] is True
            r = await c.post(url, json={"action": "read"}, headers={"X-Neo-Turn-Token": other})
            assert r.status_code == 404 and r.json()["error"] == "no_pane"

            # 2. the human holds the wheel: refused, and the pane is asked
            r = await c.post(url, json={"action": "read", "why": "fill the billing page"}, headers=H)
            assert r.status_code == 409 and r.json()["error"] == "human_driving", (r.status_code, r.text)
            ask = next(m for m in pane.sent if m["t"] == "control_request")
            assert ask["why"] == "fill the billing page"

            # 3. the human taps "Let Neo drive" while the turn waits
            pane.asked.clear()

            async def tap():
                await pane.asked.wait()
                pane.q.put_nowait({"t": "control", "who": "neo"})
            tapper = asyncio.create_task(tap())
            r = await c.post(url, headers=H, json={
                "action": "goto", "url": site + "/billing",
                "wait_for_control": 20, "why": "open billing"})
            await tapper
            assert r.status_code == 200, r.text
            assert r.json()["title"] == "Billing" and r.json()["url"].endswith("/billing")
            assert {"t": "driver", "who": "neo", "what": "goto"} in pane.sent

            # 4. type, read back, screenshot
            r = await c.post(url, headers=H, json={
                "action": "type", "selector": "#card", "text": "Avery Blake"})
            assert r.status_code == 200, r.text
            r = await c.post(url, headers=H, json={"action": "read"})
            assert r.status_code == 200 and "Billing details" in r.json()["text"]
            r = await c.post(url, headers=H, json={"action": "screenshot"})
            assert r.status_code == 200
            jpeg = base64.b64decode(r.json()["jpeg_b64"])
            assert jpeg[:3] == b"\xff\xd8\xff"
            # the typed text really is in the field: Enter submits the GET form
            r = await c.post(url, headers=H, json={"action": "key", "key": "Enter"})
            assert r.status_code == 200, r.text
            for _ in range(50):
                r = await c.post(url, headers=H, json={"action": "read"})
                if "card=" in r.json().get("url", ""):
                    break
                await asyncio.sleep(0.1)
            assert "card=Avery+Blake" in r.json()["url"], r.json().get("url")
            if proof:
                pathlib.Path(proof).mkdir(parents=True, exist_ok=True)
                (pathlib.Path(proof) / "turn-drove-pane.jpg").write_bytes(jpeg)
                (pathlib.Path(proof) / "turn-drove-pane.log.json").write_text(json.dumps(
                    [m for m in pane.sent if m["t"] in ("control_request", "driver", "control")],
                    indent=1))

    asyncio.run(go())
