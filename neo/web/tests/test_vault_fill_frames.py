"""Vault Fill must reach a login form inside a cross-origin iframe.

Apple's sign-in lives in an idmsa.apple.com iframe,
and the first Fill evaluated in the main frame only, so it found nothing.
Two virtual origins are served via page.route, so no network is needed.
"""
import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

pw = pytest.importorskip("playwright.async_api")

PARENT = ('<html><body><input type="text" id="search" placeholder="Search">'
          '<iframe src="https://idp.test/login" width=500 height=300></iframe></body></html>')
STEP1 = ('<html><body><label for="acct">Email or Phone Number</label>'
         '<input type="text" id="acct"></body></html>')
STEP2 = '<html><body><input type="email" id="u"><input type="password" id="p"></body></html>'


def _run(child_html):
    from neo.web.routes import browser_session as bs

    async def go():
        async with pw.async_playwright() as p:
            try:
                b = await p.chromium.launch(args=["--site-per-process"])
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            ctx = await b.new_context()

            async def route(r):
                html = PARENT if "site.test" in r.request.url else child_html
                await r.fulfill(status=200, content_type="text/html", body=html)
            await ctx.route("**/*", route)
            page = await ctx.new_page()
            cdp = await ctx.new_cdp_session(page)
            await page.goto("https://site.test/")
            await page.wait_for_timeout(500)
            await page.click("#search")
            u = await bs._autofill_field(page, cdp, "username", "a@b.test")
            pw_ok = await bs._autofill_field(page, cdp, "password", "s3cret")
            child = [f for f in page.frames if f is not page.main_frame][0]
            vals = await child.evaluate(
                "() => Array.from(document.querySelectorAll('input')).map(e => e.value)")
            parent = await page.eval_on_selector("#search", "e => e.value")
            await b.close()
            return u, pw_ok, vals, parent

    return asyncio.run(go())


def test_username_only_step_in_cross_origin_iframe():
    u, p, vals, parent = _run(STEP1)
    assert u is True and p is False
    assert vals == ["a@b.test"]
    assert parent == "", "the parent page's search box must never get the credential"


def test_username_and_password_in_cross_origin_iframe():
    u, p, vals, parent = _run(STEP2)
    assert (u, p) == (True, True)
    assert vals == ["a@b.test", "s3cret"]
    assert parent == ""
