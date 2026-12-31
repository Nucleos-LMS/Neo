"""pane_status answers the browser the pane is STREAMING.

When a pane moves from one paired device to another, pane_status must not go
on naming the previous device or its parked tab, and pane_act must not drive
that stale tab. Two ways that can happen: the note a turn reads is only
rewritten at the new session's "ready" (after the carried page loaded), and
the previous device's parked pane and tabs stay the thread's default target.

Fixed contract, pinned here:
  * pane_status device/device_id/runtime = the streaming session's browser,
    from the moment that browser connects;
  * tabs on another browser are ``other_tabs``, never ``tabs``;
  * a default pane_act (no tab=) never lands on the device the pane left —
    and never displaces a pane that is mid-switch.
"""
import asyncio
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_park_drive import (  # noqa: E402,F401
    REQ, _Req, _WS, _free_port, _clean, site,
)
from neo.web.tests.test_browser_pane_device_pick_wins import (  # noqa: E402
    AIR_LABEL, MINI_LABEL, _browser, _pages, _wire,
)


@pytest.fixture(autouse=True)
def _tabs_clean():
    bs._tabs.clear()
    yield
    bs._tabs.clear()


async def _status(task):
    r = await bs.browser_pane_status(_Req(REQ), task)
    return json.loads(r.body)


async def _act(task, body):
    r = await bs.browser_pane_act(_Req(REQ, body), task)
    return r.status_code, json.loads(r.body)


async def _wait_session(task, ws):
    for _ in range(400):
        if (bs._PANE_SESSIONS.get((task, bs.WEB_PLATFORM)) or {}).get("ws") is ws:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("session never registered")


def test_switch_reports_the_new_device_before_its_page_loads(monkeypatch, site):
    """A -> B: while B's page is still loading, pane_status already says B,
    the mini's tab is not one of the pane's tabs, and a default step neither
    drives the mini nor kicks the connecting pane; once B streams, the
    default step lands on B's tab."""
    pa = pytest.importorskip("playwright.async_api")
    p1, p2 = _free_port(), _free_port()
    mini = {"cdp_url": f"http://127.0.0.1:{p1}", "device_id": "mini-1",
            "label": MINI_LABEL, "bridge_ready": True}
    air = {"cdp_url": f"http://127.0.0.1:{p2}", "device_id": "air-1",
           "label": AIR_LABEL, "bridge_ready": True}
    _wire(monkeypatch, mini, air)
    task = 4044

    gate = asyncio.Event()
    entered = asyncio.Event()
    real_new_tab = bs._new_task_tab

    async def slow_new_tab(context, browser, used_desktop):
        page = await real_new_tab(context, browser, used_desktop)
        if gate is not None and not gate.is_set() and entered.is_set() is False \
                and getattr(slow_new_tab, "armed", False):
            entered.set()
            await gate.wait()  # B's page "still loading" (Teams took ~1 min)
        return page

    monkeypatch.setattr(bs, "_new_task_tab", slow_new_tab)

    async def go():
        pwa, mini_b, mini_cdp = await _browser(pa, p1)
        pwb, air_b, air_cdp = await _browser(pa, p2)
        s2 = None
        try:
            ws1 = _WS()
            s1 = asyncio.create_task(bs._run_session(
                ws1, bs.WEB_PLATFORM, None, task, requester=REQ,
                start_url=site + "/checkout"))
            await asyncio.wait_for(ws1.ready.wait(), 60)
            await _wait_session(task, ws1)
            st = await _status(task)
            assert st["device_id"] == "mini-1"
            mini_tab_id = st["tab_id"]
            assert mini_tab_id

            # The human picks the Air: the mini socket is displaced + parks.
            slow_new_tab.armed = True
            ws2 = _WS()
            s2 = asyncio.create_task(bs._run_session(
                ws2, bs.WEB_PLATFORM, None, task, requester=REQ,
                start_url=site + "/checkout", runtime=AIR_LABEL))
            await asyncio.wait_for(entered.wait(), 60)
            await asyncio.wait_for(s1, 30)

            # MID-SWITCH: the Air is connected, its page not up yet.
            st = await _status(task)
            assert st["device_id"] == "air-1", st
            assert st["device"] == AIR_LABEL and st["runtime"] == "desktop"
            assert mini_tab_id not in [t["id"] for t in st["tabs"]], st["tabs"]
            assert mini_tab_id in [t["id"] for t in st["other_tabs"]]
            assert st["current_tab"] != mini_tab_id
            code, out = await _act(task, {"action": "read"})
            assert code == 503 and out["error"] == "pane_connecting", (code, out)
            assert not bs._HEADLESS_TASKS, "a headless session re-adopted the mini"

            gate.set()
            await asyncio.wait_for(ws2.ready.wait(), 60)
            await _wait_session(task, ws2)

            st = await _status(task)
            assert st["device_id"] == "air-1" and st["live"]
            air_tab_id = st["tab_id"]
            assert air_tab_id and air_tab_id != mini_tab_id
            assert [t["id"] for t in st["tabs"]] == [air_tab_id]
            assert [t["id"] for t in st["other_tabs"]] == [mini_tab_id]
            assert st["current_tab"] == air_tab_id
            # The live session itself carries its device: a stale note
            # (an old session's late write) cannot move the answer.
            note = bs._PANES[task]
            saved = dict(note)
            note.update(device_id="mini-1", device=MINI_LABEL)
            assert (await _status(task))["device_id"] == "air-1"
            note.update(saved)

            # The default step reads the Air's page, not the mini's.
            air_urls = {p.url for p in _pages(air_cdp)}
            ws2.q.put_nowait({"t": "control", "who": "neo"})  # "Let Neo drive"
            code, out = await _act(task, {"action": "read", "wait_for_control": 20})
            assert code == 200, out
            assert out.get("url") in air_urls, (out.get("url"), air_urls)

            # The mini tab is still reachable on purpose: tab=<id>.
            assert bs._tabs.get(task, REQ, mini_tab_id) is not None
        finally:
            gate.set()
            await bs.close_pane(task, REQ)
            if s2 is not None:
                try:
                    await asyncio.wait_for(s2, 30)
                except Exception:  # noqa: BLE001
                    pass
            for b, pw in ((mini_b, pwa), (air_b, pwb)):
                await b.close()
                await pw.stop()
    asyncio.run(go())


def test_default_target_skips_a_pane_parked_on_the_old_device(monkeypatch):
    """No live session: the pane's note says the Air, the mini's pane is
    still parked. A default step re-adopts the Air's tab, never the mini's."""
    task = 4046
    bs._tabs.register(task, REQ, "MINI0046F2F2", runtime="desktop", device_id="mini-1",
                      url="https://login.microsoft.com/fido", origin="pane", current=True)
    bs._tabs.register(task, REQ, "AIRTEAMS0001", runtime="desktop", device_id="air-1",
                      url="https://teams.microsoft.com/", origin="pane", current=False)
    started = []

    async def fake_run(ws, plat, sb, t, *, requester, runtime, start_url, want_tab, **_kw):
        started.append({"runtime": runtime, "want_tab": want_tab})
        bs._register_pane_session(t, plat, {
            "requester": requester, "ws": ws, "act": None,
            "tab": lambda: want_tab, "runtime": "desktop", "device_id": "air-1",
            "device": AIR_LABEL})
        await ws._closed.wait()
    monkeypatch.setattr(bs, "_run_session", fake_run)

    async def go():
        await bs._park_pane((task, REQ), {
            "desktop": True, "device_id": "mini-1", "target_id": "MINI0046F2F2",
            "url": "https://login.microsoft.com/fido", "start_url": "https://x/",
            "tab_id": "MINI0046F2F2"})
        bs._note_pane(task, REQ, bs.WEB_PLATFORM, runtime="desktop",
                      device="Owners-MacBook-Air.local", device_id="air-1")
        st = await _status(task)
        assert st["device_id"] == "air-1"
        assert [t["id"] for t in st["tabs"]] == ["AIRTEAMS0001"]
        assert [t["id"] for t in st["other_tabs"]] == ["MINI0046F2F2"]
        assert st["current_tab"] == "AIRTEAMS0001" and st["tab_id"] == "AIRTEAMS0001"
        assert st["parked"] is False, "the mini's park is not THIS pane's"
        drv, why = await bs._ensure_driver(None, task, REQ, None, timeout=5)
        assert drv is not None, why
        assert started == [{"runtime": "air-1", "want_tab": "AIRTEAMS0001"}], started
        assert drv["device_id"] == "air-1"
        # An explicit tab= still reaches the old device's tab.
        bs._PANE_SESSIONS.clear()
        bs._PANE_DRIVERS.clear()
        drv, why = await bs._ensure_driver(None, task, REQ, None, timeout=5,
                                           want_tab="MINI0046F2F2")
        assert started[-1]["want_tab"] == "MINI0046F2F2"
        for t in list(bs._HEADLESS_TASKS):
            t.cancel()
    asyncio.run(go())


def test_on_pane_browser_matrix():
    air = {"runtime": "desktop", "device_id": "air-1"}
    srv = {"runtime": "server", "device_id": None}
    f = bs._on_pane_browser
    assert f({"runtime": "desktop", "device_id": "air-1"}, air)
    assert not f({"runtime": "desktop", "device_id": "mini-1"}, air)
    assert not f({"desktop": True, "device_id": "mini-1"}, air)      # parked entry
    assert not f({"runtime": "server"}, air)
    assert f({"runtime": "server"}, srv) and f({"tab_id": "x"}, srv)  # server park
    assert not f({"runtime": "desktop", "device_id": "air-1"}, srv)
    assert f({"runtime": "desktop", "device_id": "mini-1"}, None)    # unknown: as before
    assert not f(None, air)



def test_the_streaming_session_beats_a_stale_note():
    """Whatever the note says (an old session's late cleanup, a lagging
    write), the device pane_status reports is the live session's — the
    same connection the pane's "Running on" line was read off."""
    task = 4048
    bs._tabs.register(task, REQ, "AIRTEAMS0002", runtime="desktop", device_id="air-1",
                      url="https://teams.microsoft.com/", origin="pane", current=True)
    bs._note_pane(task, REQ, bs.WEB_PLATFORM, live=True, live_at=1.0,
                  runtime="desktop", device="Owners-Mac-mini.local", device_id="mini-1",
                  url="https://login.microsoft.com/fido")
    bs._register_pane_session(task, bs.WEB_PLATFORM, {
        "requester": REQ, "ws": object(), "act": None,
        "tab": lambda: "AIRTEAMS0002", "runtime": "desktop", "device_id": "air-1",
        "device": AIR_LABEL})
    st = asyncio.run(_status(task))
    assert st["device_id"] == "air-1" and st["device"] == AIR_LABEL, st
    assert st["tab_id"] == "AIRTEAMS0002"
    assert [t["id"] for t in st["tabs"]] == ["AIRTEAMS0002"]
