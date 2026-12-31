"""POST /api/browser-pane/{task}/pilot — scoped like /act, behind the wheel.

The real browser_session router behind the real
TurnTokenAuthMiddleware, a real Chromium pane (`_run_session`) on a local
page; only the model is faked (``pane_pilot._anthropic_llm`` /
``_anthropic_judge``). Proves: no token 401; another requester 404; a TURN's
pilot never takes the wheel from the human (409 + needs_human
"human_driving"); after "Let Neo drive" the run goes and its steps stream to
the pane as ``signin_result``; /act's new ``clear`` replaces instead of
appending (the doubled email).
"""
import asyncio
import http.server
import pathlib
import sys
import threading

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.core import pane_pilot as pp  # noqa: E402
from neo.core import turn_principal as tp  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_turn_drive import REQ, _app, _PaneWS  # noqa: E402
from neo.web.tests.chromium_wait import READY_WAIT_S

TASK = 3895
PAGE = (b'<html><head><title>Portal</title></head><body><h1>Portal home</h1>'
        b'<form><label for="q">Email</label><input id="q" name="q" value="owner@x.test">'
        b'</form></body></html>')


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


def test_pilot_route_scoped_and_behind_the_wheel(monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    httpx = pytest.importorskip("httpx")
    monkeypatch.delenv("VULCAN_SESSION_SECRET", raising=False)
    monkeypatch.setenv("NEO_TURN_API_AUTH", "1")
    monkeypatch.setattr(bs, "_host_is_internal", lambda h: False)
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "_PROBE_INTERVAL_S", 30)
    seen: list[str] = []

    async def fake_llm(system, user):
        seen.append(user)
        return "done", {"summary": "On the portal home."}

    async def fake_judge(system, user):
        return {"verdict": "ok", "reason": "fine"}
    monkeypatch.setattr(pp, "_anthropic_llm", fake_llm)
    monkeypatch.setattr(pp, "_anthropic_judge", fake_judge)
    bs._PANE_DRIVERS.clear()
    bs._PARKED.clear()
    bs._LIVE_PANES.clear()
    tok = tp.mint(TASK, REQ)
    other = tp.mint(TASK, "intruder@example.com")

    async def go():
        pane = _PaneWS()
        sess = asyncio.create_task(bs._run_session(
            pane, bs.WEB_PLATFORM, None, TASK, requester=REQ, start_url=site + "/"))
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
        transport = httpx.ASGITransport(app=_app(), client=("127.0.0.1", 50124))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as c:
            url = f"/api/browser-pane/{TASK}/pilot"
            H = {"X-Neo-Turn-Token": tok}
            body = {"goal": "Read the portal heading"}
            r = await c.post(url, json=body)
            assert r.status_code == 401
            for _ in range(100):
                st = await c.get(f"/api/browser-pane/{TASK}", headers=H)
                if st.json().get("drivable"):
                    break
                await asyncio.sleep(0.1)
            r = await c.post(url, json=body, headers={"X-Neo-Turn-Token": other})
            assert r.status_code == 404 and r.json()["error"] == "no_pane"

            # The human holds the wheel: a turn's pilot is refused, never steals it.
            r = await c.post(url, json=body, headers=H)
            assert r.status_code == 409, r.text
            assert r.json()["needs_human"] == "human_driving"
            assert seen == []

            pane.asked.clear()

            async def tap():
                await pane.asked.wait()
                pane.q.put_nowait({"t": "control", "who": "neo"})
            tapper = asyncio.create_task(tap())
            r = await c.post(url, json={**body, "wait_for_control": 20}, headers=H)
            await tapper
            assert r.status_code == 200, r.text
            out = r.json()
            assert out["ok"] is True and out["summary"] == "On the portal home."
            assert "Portal home" in seen[0]
            assert any(m.get("t") == "signin_result" and m.get("stage") == "done"
                       for m in pane.sent)

            # /act type with clear=True REPLACES the prefilled value.
            r = await c.post(f"/api/browser-pane/{TASK}/act", headers=H, json={
                "action": "type", "selector": "#q", "text": "owner@x.test", "clear": True})
            assert r.status_code == 200, r.text
            r = await c.post(f"/api/browser-pane/{TASK}/act", headers=H,
                             json={"action": "key", "key": "Enter"})
            for _ in range(50):
                r = await c.post(f"/api/browser-pane/{TASK}/act", headers=H, json={"action": "read"})
                if "q=" in r.json().get("url", ""):
                    break
                await asyncio.sleep(0.1)
            assert r.json()["url"].endswith("q=owner%40x.test"), r.json().get("url")

    asyncio.run(go())
