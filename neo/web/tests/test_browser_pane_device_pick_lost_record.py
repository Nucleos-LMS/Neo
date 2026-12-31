"""The browser's history read can fail while a page is changing. The page the
human reached must still be recorded, or a later device pick opens the page
before it."""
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


@pytest.mark.parametrize("pane", ["open", "closed"])
def test_a_failed_history_read_still_records_the_page(monkeypatch, site, pane):
    pa = pytest.importorskip("playwright.async_api")
    p1, p2 = _free_port(), _free_port()
    mini = {"cdp_url": f"http://127.0.0.1:{p1}", "device_id": "mini-1",
            "label": MINI_LABEL, "bridge_ready": True}
    air = {"cdp_url": f"http://127.0.0.1:{p2}", "device_id": "air-1",
           "label": AIR_LABEL, "bridge_ready": True}
    _wire(monkeypatch, mini, air)
    task = 4048
    real_nav_state = bs._nav_state
    failing = {"on": False, "n": 0}

    async def nav_state(cdp, floor_id):
        if failing["on"]:
            failing["n"] += 1
            return None  # what a failed Page.getNavigationHistory gives
        return await real_nav_state(cdp, floor_id)
    monkeypatch.setattr(bs, "_nav_state", nav_state)

    async def go():
        pwa, mini_b, mini_cdp = await _browser(pa, p1)
        pwb, air_b, air_cdp = await _browser(pa, p2)
        try:
            ws1, s1 = await _open(task, site + "/checkout", runtime=MINI_LABEL)
            await asyncio.sleep(0.5)  # the opening page's own record is done
            mini_tab = next(p for p in _pages(mini_cdp) if "/checkout" in p.url)
            failing["on"] = True
            await mini_tab.goto(site + "/billing")
            for _ in range(100):
                if failing["n"]:
                    break
                await asyncio.sleep(0.05)
            assert failing["n"], "the navigation never reached the pane"
            await asyncio.sleep(0.2)
            failing["on"] = False
            if pane == "closed":  # the human closes the pane, then picks
                ws1.q.put_nowait(None)
                await asyncio.wait_for(s1, 30)
            ws2, s2 = await _open(task, site + "/checkout", runtime=AIR_LABEL)
            ready2 = next(m for m in ws2.sent if m.get("t") == "ready")
            assert ready2["url"] == site + "/billing", (
                f"the Air opened {ready2['url']!r}, not the page the human was "
                f"on ({site}/billing)")
            ws2.q.put_nowait(None)
            await asyncio.wait_for(s2, 30)
        finally:
            failing["on"] = False
            await bs.close_pane(task, REQ)
            for b, pw in ((mini_b, pwa), (air_b, pwb)):
                await b.close()
                await pw.stop()
    asyncio.run(go())
