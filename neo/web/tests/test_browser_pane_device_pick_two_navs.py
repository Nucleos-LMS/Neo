"""Two quick page changes, then a device pick: the late recorder of the FIRST
page must not overwrite the page the human is on."""
import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web.routes import browser_session as bs  # noqa: E402
from neo.web.tests.test_browser_pane_device_pick_wins import (  # noqa: E402
    AIR_LABEL, MINI_LABEL, _browser, _pages, _wire,
)
from neo.web.tests.test_browser_pane_park_drive import (  # noqa: E402,F401
    REQ, _free_port, _open, site,
)


@pytest.mark.parametrize("late_read", ["answers", "fails"])
def test_a_late_title_read_does_not_bring_back_the_page_before(
        monkeypatch, site, late_read):
    pa = pytest.importorskip("playwright.async_api")
    p1, p2 = _free_port(), _free_port()
    mini = {"cdp_url": f"http://127.0.0.1:{p1}", "device_id": "mini-1",
            "label": MINI_LABEL, "bridge_ready": True}
    air = {"cdp_url": f"http://127.0.0.1:{p2}", "device_id": "air-1",
           "label": AIR_LABEL, "bridge_ready": True}
    _wire(monkeypatch, mini, air)
    task = 4047
    armed = {"on": False}
    real_title = pa.Page.title
    real_displace = bs._displace_live_pane

    async def go():
        started, release = asyncio.Event(), asyncio.Event()

        async def title(self):
            if not armed["on"]:
                return await real_title(self)
            if not self.url.endswith("/billing"):
                await asyncio.sleep(30)  # the newest page is still busy
            started.set()
            await release.wait()
            if late_read == "fails":
                raise RuntimeError("title read failed (page navigated)")
            return "Billing"

        async def displace(key, ws):
            # The pick has recorded the live page; the read begun on the page
            # before it finishes only now, while the old session is parking.
            release.set()
            await asyncio.sleep(0.3)
            await real_displace(key, ws)
        monkeypatch.setattr(pa.Page, "title", title)

        pwa, mini_b, mini_cdp = await _browser(pa, p1)
        pwb, air_b, air_cdp = await _browser(pa, p2)
        try:
            await _open(task, site + "/checkout", runtime=MINI_LABEL)
            mini_tab = next(p for p in _pages(mini_cdp) if "/checkout" in p.url)
            armed["on"] = True
            await mini_tab.goto(site + "/billing")
            await asyncio.wait_for(started.wait(), 10)
            await mini_tab.goto(site + "/third")
            monkeypatch.setattr(bs, "_displace_live_pane", displace)
            ws2, s2 = await _open(task, site + "/checkout", runtime=AIR_LABEL)
            ready2 = next(m for m in ws2.sent if m.get("t") == "ready")
            assert ready2["url"] == site + "/third", (
                f"the Air opened {ready2['url']!r}, not the page the human was "
                f"on when they picked ({site}/third)")
            ws2.q.put_nowait(None)
            await asyncio.wait_for(s2, 30)
        finally:
            armed["on"] = False
            release.set()
            await bs.close_pane(task, REQ)
            for b, pw in ((mini_b, pwa), (air_b, pwb)):
                await b.close()
                await pw.stop()
    asyncio.run(go())
