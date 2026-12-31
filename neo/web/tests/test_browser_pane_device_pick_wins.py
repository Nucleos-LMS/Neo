"""An explicit "Runs on" pick beats the parked tab's device.

Picking another device in the pane's picker could leave the pane streaming the
first device's tab. The reconnect parked
the first device's bridge tab, unparked it as ``desk_resume``, and its device_id
overrode the pick in ``_device_for`` — then that wrong device was recorded as
the remembered pick.

Real Chromium throughout: two DevTools-port browsers stand in for the mini's
and the Air's Chrome behind the bridge tunnel.
"""
import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_park_drive import (  # noqa: E402,F401
    REQ, _Devices, _free_port, _open, _clean, site,
)

MINI_LABEL = "Owners-Mac-mini.local · owneruser"
AIR_LABEL = "Owners-MacBook-Air.local · owneruser"


class _TwoDevices(_Devices):
    def __init__(self, devs):
        super().__init__(None)
        self.devs = devs
        self.picks: list = []

    def visible_devices(self, requester):
        return list(self.devs) if requester == REQ else []

    def remember_pick(self, requester, ref, task_number=None, default=True):
        self.picks.append(ref)

    def find_device(self, requester, ref):
        return next((d for d in self.devs if ref in (d["device_id"], d["label"])), None)


def _wire(monkeypatch, mini, air, air_online=True):
    online = [mini] + ([air] if air_online else [])
    dv = _TwoDevices([mini, air])
    asked = []

    def fake_device_for(r, rt="auto", **_k):
        asked.append(rt)
        if r != REQ or rt in ("vps", "cloud", "server"):
            return None
        if rt in (None, "", "auto"):
            return mini
        return next((d for d in online if rt in (d["device_id"], d["label"])), None)
    monkeypatch.setattr(bs, "_device_for", fake_device_for)
    monkeypatch.setattr(bs, "_devices", lambda: dv)
    return dv, asked


async def _browser(pa, port):
    pw = await pa.async_playwright().start()
    try:
        b = await pw.chromium.launch(args=[f"--remote-debugging-port={port}"])
    except Exception:  # noqa: BLE001
        await pw.stop()
        pytest.skip("chromium unavailable")
    cdp = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
    return pw, b, cdp


def _pages(cdp):
    return [p for c in cdp.contexts for p in c.pages]


def test_picking_another_device_moves_the_pane_there(monkeypatch, site):
    pa = pytest.importorskip("playwright.async_api")
    p1, p2 = _free_port(), _free_port()
    mini = {"cdp_url": f"http://127.0.0.1:{p1}", "device_id": "mini-1",
            "label": MINI_LABEL, "bridge_ready": True}
    air = {"cdp_url": f"http://127.0.0.1:{p2}", "device_id": "air-1",
           "label": AIR_LABEL, "bridge_ready": True}
    dv, asked = _wire(monkeypatch, mini, air)
    task, key = 4044, (4044, REQ)

    async def go():
        pwa, mini_b, mini_cdp = await _browser(pa, p1)
        pwb, air_b, air_cdp = await _browser(pa, p2)
        try:
            # On the mini, the human browses on from /checkout to /billing.
            ws1, s1 = await _open(task, site + "/checkout")
            ready1 = next(m for m in ws1.sent if m.get("t") == "ready")
            assert ready1["where"] == "device"
            mini_tab = next(p for p in _pages(mini_cdp) if "/checkout" in p.url)
            await mini_tab.goto(site + "/billing")
            # The human picks AFTER the pane has seen them reach /billing.
            for _ in range(100):
                if ((bs._tabs.current(task, REQ, bs.WEB_PLATFORM) or {}).get("url") or "").endswith("/billing"):
                    break
                await asyncio.sleep(0.05)
            else:
                # Do not fall through: a timeout here is the pane's tab store
                # never recording the navigation, and the later "page carried
                # over" assertion would blame the device switch instead.
                seen = (bs._tabs.current(task, REQ, bs.WEB_PLATFORM) or {}).get("url")
                raise AssertionError(
                    f"the pane never recorded /billing within 5 s of the human "
                    f"navigating there (store has {seen!r}); the device switch "
                    f"was not reached")
            air_before = len(_pages(air_cdp))
            dv.picks.clear()  # session 1 noted the mini as this task's device

            # They pick the Air BY LABEL: the old socket parks the mini tab,
            # the new one must open on the Air anyway.
            ws2, s2 = await _open(task, site + "/checkout", runtime=AIR_LABEL)
            ready2 = next(m for m in ws2.sent if m.get("t") == "ready")
            assert asked[-1] == AIR_LABEL, f"the pick was overridden: {asked}"
            assert len(_pages(air_cdp)) == air_before + 1, "a tab on the Air"
            assert ready2["url"] == site + "/billing", "the page carried over"
            assert dv.picks and set(dv.picks) == {"air-1"}, \
                f"the PICKED device is remembered: {dv.picks}"
            cur = bs._tabs.current(task, REQ, bs.WEB_PLATFORM)
            assert cur["device_id"] == "air-1" and cur["runtime"] == "desktop"
            note = bs._PANES.get(task) or {}
            assert note.get("live") and note.get("device_id", "air-1") == "air-1"
            # The mini's tab was not stolen into this session, nor closed.
            assert any("/billing" in p.url for p in _pages(mini_cdp))

            ws2.q.put_nowait(None)
            await asyncio.wait_for(s2, 30)
            assert bs._PARKED[key]["device_id"] == "air-1"
        finally:
            await bs.close_pane(task, REQ)
            for b, pw in ((mini_b, pwa), (air_b, pwb)):
                await b.close()
                await pw.stop()
    asyncio.run(go())


def test_auto_still_resumes_the_parked_device(monkeypatch, site):
    pa = pytest.importorskip("playwright.async_api")
    p1, p2 = _free_port(), _free_port()
    mini = {"cdp_url": f"http://127.0.0.1:{p1}", "device_id": "mini-1",
            "label": MINI_LABEL, "bridge_ready": True}
    air = {"cdp_url": f"http://127.0.0.1:{p2}", "device_id": "air-1",
           "label": AIR_LABEL, "bridge_ready": True}
    dv, asked = _wire(monkeypatch, mini, air)
    # Auto here would land on the Air: only the parked tab says "mini".
    monkeypatch.setattr(bs, "_device_for", lambda r, rt="auto", **_k: (
        asked.append(rt) or (mini if rt == "mini-1" else air)))
    task = 4045

    async def go():
        pwa, mini_b, mini_cdp = await _browser(pa, p1)
        try:
            ws1, s1 = await _open(task, site + "/checkout", runtime="mini-1")
            n = len(_pages(mini_cdp))
            ws1.q.put_nowait(None)
            await asyncio.wait_for(s1, 30)
            ws2, s2 = await _open(task, site + "/checkout")
            assert asked[-1] == "mini-1", "auto re-adopts the parked tab's device"
            assert len(_pages(mini_cdp)) == n, "the SAME tab"
        finally:
            await bs.close_pane(task, REQ)
            await mini_b.close()
            await pwa.stop()
    asyncio.run(go())


def test_picking_an_offline_device_says_so_and_keeps_the_parked_tab(monkeypatch):
    mini = {"cdp_url": "http://127.0.0.1:9", "device_id": "mini-1",
            "label": MINI_LABEL, "bridge_ready": True}
    air = {"cdp_url": "http://127.0.0.1:9", "device_id": "air-1",
           "label": AIR_LABEL, "bridge_ready": False}
    dv, asked = _wire(monkeypatch, mini, air, air_online=False)

    class _PW:
        class chromium:  # noqa: N801
            @staticmethod
            async def connect_over_cdp(*a, **k):
                raise RuntimeError("must not connect anywhere")

            @staticmethod
            async def launch(**k):
                raise RuntimeError("must not launch")

        async def stop(self):
            pass

    class _Starter:
        async def start(self):
            return _PW()
    import playwright.async_api as pa
    monkeypatch.setattr(pa, "async_playwright", lambda: _Starter())

    async def go():
        await bs._park_pane((7, REQ), {"desktop": True, "device_id": "mini-1",
                                       "target_id": "T1", "url": "https://x/b",
                                       "start_url": "https://x/"})
        before = bs._PARKED[(7, REQ)]["parked_at"]
        from neo.web.tests.test_browser_pane_park_drive import _WS
        ws = _WS()
        await bs._run_session(ws, bs.WEB_PLATFORM, None, 7, requester=REQ,
                              start_url="https://x/", runtime=AIR_LABEL)
        err = next(m for m in ws.sent if m.get("t") == "error")
        assert "isn't reachable right now" in err["msg"] and AIR_LABEL in err["msg"]
        assert asked[-1] == AIR_LABEL
        assert dv.picks == []
        ent = bs._PARKED[(7, REQ)]
        assert ent["device_id"] == "mini-1" and ent["parked_at"] == before
    asyncio.run(go())


def test_pick_elsewhere_resolves_labels(monkeypatch):
    mini = {"device_id": "mini-1", "label": MINI_LABEL}
    air = {"device_id": "air-1", "label": AIR_LABEL}
    monkeypatch.setattr(bs, "_devices", lambda: _TwoDevices([mini, air]))
    parked = {"desktop": True, "device_id": "mini-1"}
    f = bs._pick_elsewhere
    assert not f(REQ, "auto", parked) and not f(REQ, None, parked)
    assert not f(REQ, MINI_LABEL, parked) and not f(REQ, "mini-1", parked)
    assert f(REQ, AIR_LABEL, parked) and f(REQ, "air-1", parked)
    assert f(REQ, "vps", parked)
    assert not f(REQ, "vps", {"tab_id": "s"})          # server pane, server pick
    assert f(REQ, AIR_LABEL, {"tab_id": "s"})          # server pane, device pick
    assert f(REQ, "Someone-Elses-Mac", parked)         # unresolvable: report it
