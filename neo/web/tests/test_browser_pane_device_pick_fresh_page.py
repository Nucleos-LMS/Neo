"""A device pick right after a page change opens the page the human is ON.

The pane records the streamed tab's URL asynchronously (framenavigated ->
_push_nav -> _note_page_info). That record used to be dropped whenever the
2 s title read failed or ran slow, and the device pick carries the page over
from that record, so a pick made just after a navigation could reopen the
PREVIOUS page on the other device (final-join flake answer).

Real Chromium throughout, as in test_browser_pane_device_pick_wins.
"""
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


@pytest.mark.parametrize("title_read", ["fails", "slow"])
def test_pick_right_after_navigation_carries_the_live_page(
        monkeypatch, site, title_read):
    pa = pytest.importorskip("playwright.async_api")
    p1, p2 = _free_port(), _free_port()
    mini = {"cdp_url": f"http://127.0.0.1:{p1}", "device_id": "mini-1",
            "label": MINI_LABEL, "bridge_ready": True}
    air = {"cdp_url": f"http://127.0.0.1:{p2}", "device_id": "air-1",
           "label": AIR_LABEL, "bridge_ready": True}
    _wire(monkeypatch, mini, air)
    task = 4046
    broken = {"on": False}
    real_title = pa.Page.title

    async def bad_title(self):
        if broken["on"]:
            if title_read == "fails":
                raise RuntimeError("title read failed (page busy)")
            await asyncio.sleep(30)  # outlasts the pane's 2 s read
        return await real_title(self)
    monkeypatch.setattr(pa.Page, "title", bad_title)

    async def go():
        pwa, mini_b, mini_cdp = await _browser(pa, p1)
        pwb, air_b, air_cdp = await _browser(pa, p2)
        try:
            ws1, s1 = await _open(task, site + "/checkout", runtime=MINI_LABEL)
            mini_tab = next(p for p in _pages(mini_cdp) if "/checkout" in p.url)
            broken["on"] = True
            await mini_tab.goto(site + "/billing")
            # Pick at once: no waiting for the pane to record the page.
            ws2, s2 = await _open(task, site + "/checkout", runtime=AIR_LABEL)
            ready2 = next(m for m in ws2.sent if m.get("t") == "ready")
            assert ready2["url"] == site + "/billing", (
                f"the Air opened {ready2['url']!r}, not the page the human was "
                f"on when they picked ({site}/billing)")
            ws2.q.put_nowait(None)
            await asyncio.wait_for(s2, 30)
        finally:
            broken["on"] = False
            await bs.close_pane(task, REQ)
            for b, pw in ((mini_b, pwa), (air_b, pwb)):
                await b.close()
                await pw.stop()
    asyncio.run(go())
