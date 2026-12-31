"""Back / forward / address bar / history on the remote browser card.

The address bar is free text that can drive THIS
server's Chromium, so it must refuse non-http(s) schemes and internal hosts,
and the history list must never reach behind the entry the session started
on (an adopted desktop tab carries the device owner's earlier browsing).
"""
import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from neo.web.routes import browser_session as bs  # noqa: E402


@pytest.mark.parametrize("raw,want", [
    ("example.com", "https://example.com"),
    ("example.com/a?b=1", "https://example.com/a?b=1"),
    ("http://example.com", "http://example.com"),
    ("HTTPS://Example.com/x", "HTTPS://Example.com/x"),
    ("apple developer login", bs._NAV_SEARCH + "apple+developer+login"),
    ("weather", bs._NAV_SEARCH + "weather"),
])
def test_normalize_accepts_web_and_search(raw, want):
    assert bs._normalize_nav_url(raw) == want


@pytest.mark.parametrize("raw", [
    "", "   ", "file:///etc/passwd", "FILE:///etc/passwd",
    "javascript:alert(1)", "data:text/html,<b>x</b>", "chrome://settings",
    "view-source:https://example.com", "about:blank", "ftp://example.com",
    "gopher://example.com", "blob:https://example.com/x",
    "example.com:notaport/x",
])
def test_normalize_refuses_other_schemes(raw):
    assert bs._normalize_nav_url(raw) is None


@pytest.mark.parametrize("host", [
    "localhost", "LOCALHOST.", "foo.localhost", "127.0.0.1", "127.1.2.3",
    "10.0.0.5", "192.168.1.1", "172.16.0.1", "169.254.169.254",
    "100.64.0.1", "0.0.0.0", "::1", "[::1]", "::ffff:127.0.0.1", "fd00::1",
    "metadata.google.internal",
])
def test_internal_hosts_blocked(host):
    assert bs._host_is_internal(host) is True


@pytest.mark.parametrize("host", ["8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"])
def test_public_ips_allowed(host):
    assert bs._host_is_internal(host) is False


def test_history_is_clipped_at_the_session_floor():
    pw = pytest.importorskip("playwright.async_api")

    async def go():
        async with pw.async_playwright() as p:
            try:
                b = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            ctx = await b.new_context()

            async def route(r):
                n = r.request.url.rstrip("/").rsplit("/", 1)[-1]
                await r.fulfill(status=200, content_type="text/html",
                                body=f"<title>Page {n}</title><p>{n}</p>")
            await ctx.route("**/*", route)
            page = await ctx.new_page()
            cdp = await ctx.new_cdp_session(page)
            # The device owner's own browsing, BEFORE the session adopted the tab.
            await page.goto("https://owner.test/private-1")
            await page.goto("https://owner.test/private-2")
            h = await cdp.send("Page.getNavigationHistory")
            floor = h["entries"][h["currentIndex"]]["id"]
            await page.goto("https://site.test/a")
            await page.goto("https://site.test/b")

            st = await bs._nav_state(cdp, floor)
            urls = [e["url"] for e in st["entries"]]
            assert urls == ["https://owner.test/private-2", "https://site.test/a",
                            "https://site.test/b"]
            assert not any("private-1" in u for u in urls)
            assert st["index"] == 2 and st["can_back"] and not st["can_fwd"]
            assert st["entries"][2]["title"] == "Page b"

            # Back twice lands ON the floor; Back is then disabled.
            for _ in range(2):
                async with page.expect_navigation():
                    await cdp.send("Page.navigateToHistoryEntry",
                                   {"entryId": st["entries"][st["index"] - 1]["id"]})
                st = await bs._nav_state(cdp, floor)
            assert st["url"] == "https://owner.test/private-2"
            assert st["index"] == 0 and not st["can_back"] and st["can_fwd"]
            await b.close()

    asyncio.run(go())
