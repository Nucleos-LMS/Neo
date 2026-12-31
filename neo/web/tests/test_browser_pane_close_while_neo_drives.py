"""Closing the pane while NEO drives detaches the viewer only.

If control is with Neo ("Let Neo drive" / a pilot running) and the user closes
the pane UI, the browser must STAY UP, still under Neo's control, so the
automation continues: closing the viewer is not stopping the
browser. Before this, the pane's X sent {t: "close"}, the session set
explicit_close and tore the tab down (server: closed the page and the
browser; bridge: closed Neo's tab and dropped the CDP link), killing a run
in the middle and wiping the pane's pending save prompt.

Now the X while Neo holds the wheel turns the SAME session headless: the
page, its CDP session and Neo's run carry on; it parks (never closes) once
Neo goes idle; a pending save prompt survives; the human reopening gets the
wheel back on that page. The X while the HUMAN drives still closes for real.

Real Chromium throughout (the bridge is a second Chromium with a DevTools
port standing in for the Mac's Chrome), as in test_browser_pane_park_drive.
"""
import asyncio
import pathlib
import sys
import time

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web import pane_credentials as pc  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_park_drive import (  # noqa: E402,F401
    REQ, _act, _clean, _Devices, _free_port, _open, _settle_headless, site)


def _plant_offer(key):
    """A save prompt pending on this pane (as on a hosting-panel sign-in)."""
    st = pc._state_for((REQ, key))
    st.offers["o-1"] = {"at": time.time(), "host": "panel.acme-hosting.example",
                         "reg": "acme-hosting.example", "action": "save", "username": "owner",
                         "password": "pw-1", "entry_id": None,
                         "wire": {"t": "cred_offer", "id": "o-1", "action": "save",
                                  "host": "panel.acme-hosting.example", "username": "owner",
                                  "label": "panel.acme-hosting.example"}}
    return st


async def _until(pred, secs=20.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if pred():
            return True
        await asyncio.sleep(0.05)
    return False


async def _hand_to_neo(ws, task):
    """'Let Neo drive': after this a turn's step runs without a tap."""
    ws.q.put_nowait({"t": "control", "who": "neo"})
    assert await _until(lambda: (bs._PANES.get(task) or {}).get("control") == "neo")


def test_server_pane_x_while_neo_drives_keeps_the_session_and_the_run(monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "HEADLESS_TICK_SECS", 0.05)
    task, key = 4045, (4045, REQ)

    async def go():
        ws1, s1 = await _open(task, site + "/checkout")
        await _hand_to_neo(ws1, task)
        st = _plant_offer(key)
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 200, out                      # Neo holds the wheel

        lock = bs._act_lock(key)
        await lock.acquire()                         # a Neo run is mid-flight
        monkeypatch.setattr(bs, "HEADLESS_IDLE_SECS", 0.0)
        ws1.q.put_nowait({"t": "close"})             # Avery taps the pane's X
        await asyncio.sleep(1.0)
        assert not s1.done(), "the viewer's close ended Neo's session"
        drv = bs._pane_driver(task, REQ, None)
        assert drv is not None and getattr(drv["ws"], "headless", False) is True
        assert key not in bs._PARKED                 # the SAME session, live
        lock.release()

        # Neo's next step lands on the same page (no re-adopt in between is
        # required, but either way the page is the one it was driving).
        monkeypatch.setattr(bs, "HEADLESS_IDLE_SECS", 300.0)
        code, out = await _act(task, REQ, {"action": "goto", "url": site + "/billing"})
        assert code == 200 and out["title"] == "Billing", out
        assert not s1.done()

        # Neo goes idle: it PARKS (never closes), the save prompt intact.
        monkeypatch.setattr(bs, "HEADLESS_IDLE_SECS", 0.0)
        await asyncio.wait_for(s1, 30)
        assert key in bs._PARKED and not bs._PARKED[key]["page"].is_closed()
        assert "o-1" in st.offers and (REQ, key) in pc._STATES
        page = bs._PARKED[key]["page"]
        monkeypatch.setattr(bs, "HEADLESS_IDLE_SECS", 300.0)

        # Avery reopens the pane: same page, the prompt re-shown. A reopen is
        # not a tap: Neo held the wheel, Neo still holds it.
        ws2, s2 = await _open(task, site + "/checkout")
        await _settle_headless()
        ready = next(m for m in ws2.sent if m.get("t") == "ready")
        assert ready["url"] == site + "/billing" and ready["control"] == "neo"
        assert await _until(lambda: any(m.get("t") == "cred_offer" and m.get("id") == "o-1"
                                        for m in ws2.sent))
        ws2.q.put_nowait({"t": "control", "who": "you"})   # "Take over"
        assert await _until(lambda: (bs._PANES.get(task) or {}).get("control") == "you")

        # The X while the HUMAN drives is still a real close.
        ws2.q.put_nowait({"t": "close"})
        await asyncio.wait_for(s2, 30)
        assert key not in bs._PARKED and page.is_closed()
        assert (REQ, key) not in pc._STATES
    asyncio.run(go())


def test_server_pane_x_while_the_human_drives_still_closes(monkeypatch, site):
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    task, key = 4046, (4046, REQ)

    async def go():
        ws1, s1 = await _open(task, site + "/checkout")
        ws1.q.put_nowait({"t": "close"})
        await asyncio.wait_for(s1, 30)
        assert key not in bs._PARKED
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 404 and out["error"] == "no_pane"
    asyncio.run(go())


def test_desktop_pane_x_while_neo_drives_keeps_the_bridge_tab_driven(monkeypatch, site):
    pa = pytest.importorskip("playwright.async_api")
    port = _free_port()
    dev = {"cdp_url": f"http://127.0.0.1:{port}", "device_id": "mac-1",
           "label": "Mac", "bridge_ready": True}
    monkeypatch.setattr(bs, "_device_for",
                        lambda r, rt="auto", **_k: dev if r == REQ and rt in ("auto", "mac-1") else None)
    monkeypatch.setattr(bs, "_devices", lambda: _Devices(dev))
    monkeypatch.setattr(bs, "HEADLESS_TICK_SECS", 0.05)
    task, key = 4047, (4047, REQ)

    async def go():
        pw = await pa.async_playwright().start()
        try:
            mac = await pw.chromium.launch(args=[f"--remote-debugging-port={port}"])
        except Exception:  # noqa: BLE001
            await pw.stop()
            pytest.skip("chromium unavailable")
        try:
            mac_cdp = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")

            def mac_urls():
                return [p.url for c in mac_cdp.contexts for p in c.pages]

            ws1, s1 = await _open(task, site + "/checkout")
            assert next(m for m in ws1.sent if m.get("t") == "ready")["where"] == "device"
            await _hand_to_neo(ws1, task)
            st = _plant_offer(key)
            n_tabs = len(mac_urls())

            ws1.q.put_nowait({"t": "close"})         # the X on the iPad
            await asyncio.sleep(1.0)
            assert not s1.done(), "the viewer's close dropped Neo's bridge session"
            code, out = await _act(task, REQ, {"action": "goto", "url": site + "/billing"})
            assert code == 200 and out["title"] == "Billing", out
            assert len(mac_urls()) == n_tabs and site + "/billing" in mac_urls()

            monkeypatch.setattr(bs, "HEADLESS_IDLE_SECS", 0.0)
            await asyncio.wait_for(s1, 30)
            entry = bs._PARKED[key]
            assert entry["desktop"] and entry["target_id"]
            assert site + "/billing" in mac_urls(), "Neo's tab stays open in Chrome"
            assert "o-1" in st.offers
            monkeypatch.setattr(bs, "HEADLESS_IDLE_SECS", 300.0)
            assert await bs.close_pane(task, REQ) is True
        finally:
            await mac.close()
            await pw.stop()
    asyncio.run(go())


def test_explicit_stop_still_ends_a_detached_session(monkeypatch, site):
    """After the X detached the viewer, the explicit stop (close_pane, i.e.
    DELETE /api/browser-pane/N) still tears it down: page closed, nothing
    parked, the save prompt's plaintext forgotten, no re-adopt."""
    pytest.importorskip("playwright.async_api")
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: None)
    monkeypatch.setattr(bs, "HEADLESS_TICK_SECS", 0.05)
    task, key = 4048, (4048, REQ)

    async def go():
        ws1, s1 = await _open(task, site + "/checkout")
        await _hand_to_neo(ws1, task)
        _plant_offer(key)
        ws1.q.put_nowait({"t": "close"})
        await asyncio.sleep(0.8)
        assert not s1.done()
        assert await bs.close_pane(task, REQ) is True
        await asyncio.wait_for(s1, 30)
        assert key not in bs._PARKED
        assert (REQ, key) not in pc._STATES
        code, out = await _act(task, REQ, {"action": "read"})
        assert code == 404 and out["error"] == "no_pane"
    asyncio.run(go())
