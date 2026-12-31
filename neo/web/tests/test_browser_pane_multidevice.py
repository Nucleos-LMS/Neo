"""The pane is truly multi-device.

Picking a device changes the view at once. URL, history and tabs belong to
the device and are never shared between devices.

So: parked panes live in one slot PER DEVICE, every device has its own
current tab, the tab strip a surface gets lists only its own device's tabs,
and a turn can aim pane_act / pane_pilot / pane_status at a device.
"""
import asyncio
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web import pane_tabs  # noqa: E402
from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_park_drive import (  # noqa: E402,F401
    REQ, _Req, _free_port, _open, _clean, site,
)
from neo.web.tests.test_browser_pane_device_pick_wins import (  # noqa: E402
    AIR_LABEL, MINI_LABEL, _browser, _pages, _wire,
)

MINI, AIR = "desktop:mini-1", "desktop:air-1"


@pytest.fixture(autouse=True)
def _tabs_clean():
    pane_tabs.clear()
    yield
    pane_tabs.clear()


# --- the per-device tab registry ---------------------------------------------

def test_each_device_keeps_its_own_current_tab():
    t = 3695
    pane_tabs.register(t, REQ, "M1", runtime="desktop", device_id="mini-1",
                       url="https://a/1", origin="pane", current=True)
    pane_tabs.register(t, REQ, "M2", runtime="desktop", device_id="mini-1",
                       url="https://a/2", origin="pane", current=True)
    pane_tabs.register(t, REQ, "A1", runtime="desktop", device_id="air-1",
                       url="https://b/1", origin="pane", current=True)
    pane_tabs.register(t, REQ, "S1", runtime="server", url="https://c/1",
                       origin="pane", current=False)
    assert pane_tabs.current_on(t, REQ, MINI)["id"] == "M2"
    assert pane_tabs.current_on(t, REQ, AIR)["id"] == "A1"
    assert pane_tabs.current_on(t, REQ, "server")["id"] == "S1"
    # Switching tabs on the mini never moves the Air's.
    pane_tabs.switch(t, REQ, "M1")
    assert pane_tabs.current_on(t, REQ, MINI)["id"] == "M1"
    assert pane_tabs.current_on(t, REQ, AIR)["id"] == "A1"
    # The listing for one device is that device's tabs only.
    assert sorted(x["id"] for x in pane_tabs.listing(t, REQ, device=MINI)) == ["M1", "M2"]
    assert [x["id"] for x in pane_tabs.listing(t, REQ, device=AIR)] == ["A1"]
    assert {x["dev"] for x in pane_tabs.listing(t, REQ)} == {MINI, AIR, "server"}
    # Closing the mini's current falls back to ANOTHER MINI tab.
    pane_tabs.forget(t, "M1")
    assert pane_tabs.current_on(t, REQ, MINI)["id"] == "M2"
    assert pane_tabs.current_on(t, REQ, AIR)["id"] == "A1"


def test_tab_strip_line_is_per_device():
    t = 3696
    pane_tabs.register(t, REQ, "M1", runtime="desktop", device_id="mini-1",
                       url="https://a/1", origin="pane", current=True)
    pane_tabs.register(t, REQ, "A1", runtime="desktop", device_id="air-1",
                       url="https://b/1", origin="pane", current=True)
    line = bs._tab_payload(t, REQ, AIR)
    assert line["dev"] == AIR and line["current"] == "A1"
    assert [x["id"] for x in line["tabs"]] == ["A1"]
    assert [x["id"] for x in bs._tab_payload(t, REQ, MINI)["tabs"]] == ["M1"]


# --- parked slots -------------------------------------------------------------

def test_parking_one_device_never_evicts_another():
    async def go():
        await bs._park_pane((7, REQ), {"desktop": True, "device_id": "mini-1",
                                       "target_id": "M1", "url": "https://a/billing",
                                       "start_url": "https://a/"})
        await asyncio.sleep(0.01)
        await bs._park_pane((7, REQ), {"desktop": True, "device_id": "air-1",
                                       "target_id": "A1", "url": "https://b/",
                                       "start_url": "https://b/"})
        slots = sorted(k for k in dict.keys(bs._PARKED) if k[0] == 7)
        assert slots == [(7, REQ, "web", AIR), (7, REQ, "web", MINI)]
        # A short pane key reads the newest slot (the Air).
        assert bs._PARKED[(7, REQ)]["device_id"] == "air-1"
        # Picking the mini resumes the MINI's own page; the Air stays parked.
        got = await bs._unpark((7, REQ), dev=MINI)
        assert got["device_id"] == "mini-1" and got["url"] == "https://a/billing"
        assert bs._PARKED[(7, REQ, "web", AIR)]["target_id"] == "A1"
        # Nothing parked on the server: that pick resumes nothing.
        assert await bs._unpark((7, REQ), dev="server") is None
        summary = bs._device_summary(7, REQ)
        assert summary[AIR]["parked"] is True
        assert summary.get(MINI, {}).get("parked", False) is False
    asyncio.run(go())


def test_target_dev_maps_runtime_picks(monkeypatch):
    dv, _asked = _wire(monkeypatch,
                       {"device_id": "mini-1", "label": MINI_LABEL, "cdp_url": "x"},
                       {"device_id": "air-1", "label": AIR_LABEL, "cdp_url": "x"})
    monkeypatch.setattr(bs, "_find_device", lambda want, devs: next(
        (d for d in devs if want in (d["device_id"], d["label"])), None))
    assert bs._target_dev(REQ, "auto") is None
    assert bs._target_dev(REQ, "vps") == "server"
    assert bs._target_dev(REQ, AIR_LABEL) == AIR
    assert bs._target_dev(REQ, "x", pin_dev=MINI) == MINI
    assert bs._device_arg(REQ, "") == (None, None)
    assert bs._device_arg(REQ, "server") == ("server", None)
    assert bs._device_arg(REQ, MINI_LABEL) == (MINI, None)
    dev, bad = bs._device_arg(REQ, "Someone-Elses-Mac")
    assert dev is None and bad.status_code == 404
    assert json.loads(bad.body)["error"] == "device_unknown"


def test_a_step_for_another_device_never_steals_the_human_view():
    """The human is looking at the Air; a turn asking for the mini gets a 409
    that says so, instead of the Air's tab or a hijacked view."""
    async def go():
        bs._register_pane_session(3697, bs.WEB_PLATFORM, {
            "requester": REQ, "ws": object(), "act": None, "tab": lambda: "A1",
            "runtime": "desktop", "device_id": "air-1", "device": AIR_LABEL})
        drv, why = await bs._ensure_driver(None, 3697, REQ, None, timeout=1, device=MINI)
        assert drv is None and why == "other_device_shown"
        r = bs._no_driver_response(why)
        assert r.status_code == 409
        drv, why = await bs._ensure_driver(None, 3697, REQ, None, timeout=1, device=AIR)
        assert drv is not None and drv["device_id"] == "air-1"
    asyncio.run(go())


def test_ready_frame_names_the_device_key():
    assert bs._where(False, None)["dev"] == "server"
    w = bs._where(True, {"label": AIR_LABEL, "device_id": "air-1"})
    assert w["dev"] == AIR and w["device"] == AIR_LABEL and w["device_id"] == "air-1"


# --- end to end: two real Chromes behind the "bridge" ---------------------------

def test_switching_devices_and_back_keeps_each_devices_page_and_history(monkeypatch, site):
    pa = pytest.importorskip("playwright.async_api")
    p1, p2 = _free_port(), _free_port()
    mini = {"cdp_url": f"http://127.0.0.1:{p1}", "device_id": "mini-1",
            "label": MINI_LABEL, "bridge_ready": True}
    air = {"cdp_url": f"http://127.0.0.1:{p2}", "device_id": "air-1",
           "label": AIR_LABEL, "bridge_ready": True}
    _wire(monkeypatch, mini, air)
    task = 3698

    async def go():
        pwa, mini_b, mini_cdp = await _browser(pa, p1)
        pwb, air_b, air_cdp = await _browser(pa, p2)
        try:
            # Mini: /checkout -> /billing, so it has a back history.
            ws1, s1 = await _open(task, site + "/checkout", runtime=MINI_LABEL)
            mini_tab = next(p for p in _pages(mini_cdp) if "/checkout" in p.url)
            await mini_tab.goto(site + "/billing")
            mini_n = len(_pages(mini_cdp))

            # Pick the Air: a FRESH session there; the mini's tab is parked,
            # neither closed nor stolen.
            ws2, s2 = await _open(task, site + "/checkout", runtime=AIR_LABEL)
            r2 = next(m for m in ws2.sent if m.get("t") == "ready")
            assert r2["dev"] == AIR and r2["device"] == AIR_LABEL
            assert any("/billing" in p.url for p in _pages(mini_cdp))
            assert (task, REQ, "web", MINI) in dict.keys(bs._PARKED)
            # The Air's strip lists only the Air's tabs.
            tabs_line = [m for m in ws2.sent if m.get("t") == "tabs"][-1]
            assert tabs_line.get("dev") == AIR
            assert all(t["dev"] == AIR for t in tabs_line["tabs"]), tabs_line
            air_tab = next(p for p in _pages(air_cdp) if p.url.startswith(site))
            await air_tab.goto(site + "/checkout?air=2")

            # Back to the mini: the SAME mini tab (/billing, history intact);
            # the Air's page waits in the Air's own slot.
            ws3, s3 = await _open(task, site + "/checkout", runtime=MINI_LABEL)
            r3 = next(m for m in ws3.sent if m.get("t") == "ready")
            assert r3["dev"] == MINI and r3["url"] == site + "/billing", r3
            assert len(_pages(mini_cdp)) == mini_n, "no new tab on the mini"
            assert (task, REQ, "web", AIR) in dict.keys(bs._PARKED)
            assert "air=2" in bs._PARKED[(task, REQ, "web", AIR)]["url"]
            back = await mini_tab.evaluate("history.length")
            assert back >= 2, "the mini's back history survived the round trip"
            nav = [m for m in ws3.sent if m.get("t") == "nav"]
            assert nav and nav[-1]["can_back"] is True, "Back works on the resumed tab"

            # pane_status agrees with what is streaming, and lists both devices.
            st = json.loads((await bs.browser_pane_status(_Req(REQ), task)).body)
            assert st["device_id"] == "mini-1" and st["dev"] == MINI
            assert st["devices"][AIR]["parked"] is True
            for ws, s in ((ws1, s1), (ws2, s2), (ws3, s3)):
                ws.q.put_nowait(None)
            await asyncio.wait_for(asyncio.gather(s1, s2, s3, return_exceptions=True), 30)
        finally:
            await bs.close_pane(task, REQ)
            for b, pw in ((mini_b, pwa), (air_b, pwb)):
                await b.close()
                await pw.stop()
    asyncio.run(go())


def test_a_tabs_back_floor_survives_by_target_id():
    """A tab shown again later (device switch and back, or after a turn's
    new_tab took the view) keeps the floor it was first given."""
    bs._NAV_FLOORS.clear()
    bs._remember_floor("T-mini", 11)
    assert bs._NAV_FLOORS["T-mini"] == 11
    for i in range(bs._NAV_FLOORS_CAP + 5):
        bs._remember_floor(f"x{i}", i)
    assert len(bs._NAV_FLOORS) == bs._NAV_FLOORS_CAP
    assert "T-mini" not in bs._NAV_FLOORS  # oldest evicted first
    bs._NAV_FLOORS.clear()
