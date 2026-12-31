"""Save-to-vault prompt on every tab shape.

The save-password prompt must fire on a sign-in in any tab of a
thread, not just the first. These run the REAL CAPTURE_JS in real Chromium against
fixtures shaped like that login (email step, then password step; SPA buttons
that are not <button type=submit>; a late iframe), on the page shapes a thread
tab can be (first page, a popup, a page adopted after a switch / reconnect).
No real site, no real password.
"""
from __future__ import annotations

import asyncio
import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from neo.web import pane_credentials as pc  # noqa: E402
from neo.web.tests.test_pane_credentials import FakeVault, run  # noqa: E402

HOST = "https://login.tv-fixture.test"

PAGES = {
    # One document, two SPA steps; buttons are plain <button type=button>, no <form>.
    "/spa": """<div id=app><input id=email type=email autocomplete=username placeholder="Email">
      <button type=button id=next onclick="step2()">Continue</button></div>
      <script>function step2(){document.getElementById('app').innerHTML=
      '<input id=pw type=password placeholder=Password><button type=button id=go>Log in</button>'}</script>""",
    # Two page loads: email page navigates to the password page.
    "/email": """<input id=email type=email autocomplete=username>
      <button type=button id=next onclick="location.href='/pw'">Next</button>""",
    "/pw": """<input id=pw type=password><button type=button id=go>Log in</button>""",
    # A styled div, no role, text in another language: nothing the old regex matches.
    "/div": """<input id=email type=email><input id=pw type=password>
      <div class="btn" id=go style="cursor:pointer;padding:8px" onclick="void 0">Anmelden</div>""",
    # The password step arrives in a LATE iframe (same-origin srcdoc-like route).
    "/late": """<div id=host></div><script>setTimeout(()=>{const f=document.createElement('iframe');
      f.src='/frame';document.getElementById('host').appendChild(f)},300)</script>""",
    "/frame": """<input id=email type=email><input id=pw type=password>
      <button type=button id=go>Sign in</button>""",
    "/blank": "<h1>blank</h1>",
    # An eye toggle must not offer a save by itself.
    "/eye": """<input id=email type=email><input id=pw type=password>
      <span id=eye aria-label="Show password" style="cursor:pointer" onclick="void 0">eye</span>""",
}


async def _ctx(pw_mod, p):
    try:
        b = await p.chromium.launch()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"no chromium: {e}")
    ctx = await b.new_context()

    async def route(r):
        path = "/" + r.request.url.split("/", 3)[3].split("?")[0]
        await r.fulfill(status=200, content_type="text/html",
                        body="<html><body>" + PAGES.get(path, "") + "</body></html>")
    await ctx.route(HOST + "/**", route)
    return b, ctx


async def _wait(sent, n, secs=3.0):
    for _ in range(int(secs / 0.05)):
        if len(sent) > n:
            return True
        await asyncio.sleep(0.05)
    return False


def _watcher(v=None, **kw):
    sent: list[dict] = []

    async def send(m):
        sent.append(m)
    return pc.CredentialWatcher("owner@example.com", send, vault_mod=v or FakeVault(), **kw), sent


def _chromium(coro_fn):
    pw_mod = pytest.importorskip("playwright.async_api")

    async def go():
        async with pw_mod.async_playwright() as p:
            await coro_fn(pw_mod, p)
    run(go())


def test_spa_two_step_with_plain_buttons_offers_save():
    async def body(pw_mod, p):
        w, sent = _watcher()
        b, ctx = await _ctx(pw_mod, p)
        page = await ctx.new_page()
        await w.attach(page)
        await page.goto(HOST + "/spa")
        await page.fill("#email", "member@tv.test")
        await page.click("#next")
        await page.fill("#pw", "S3cret-spa")
        await page.click("#go")
        assert await _wait(sent, 0), "no cred_offer for an SPA two-step login"
        assert sent[-1]["action"] == "save" and sent[-1]["username"] == "member@tv.test"
        await b.close()
    _chromium(body)


def test_two_page_loads_pair_the_email_with_the_password():
    async def body(pw_mod, p):
        w, sent = _watcher()
        b, ctx = await _ctx(pw_mod, p)
        page = await ctx.new_page()
        await w.attach(page)
        await page.goto(HOST + "/email")
        await page.fill("#email", "member@tv.test")
        await page.click("#next")
        await page.wait_for_url("**/pw")
        await page.fill("#pw", "S3cret-nav")
        await page.click("#go")
        assert await _wait(sent, 0), "no cred_offer after a two-page login"
        assert sent[-1]["username"] == "member@tv.test"
        await b.close()
    _chromium(body)


def test_a_styled_div_button_that_matches_no_word_still_submits():
    async def body(pw_mod, p):
        w, sent = _watcher()
        b, ctx = await _ctx(pw_mod, p)
        page = await ctx.new_page()
        await w.attach(page)
        await page.goto(HOST + "/div")
        await page.fill("#email", "member@tv.test")
        await page.fill("#pw", "S3cret-div")
        await page.click("#go")
        assert await _wait(sent, 0), "a non-<button> submit control was never seen"
        await b.close()
    _chromium(body)


def test_late_iframe_login_is_captured():
    async def body(pw_mod, p):
        w, sent = _watcher()
        b, ctx = await _ctx(pw_mod, p)
        page = await ctx.new_page()
        await w.attach(page)
        await page.goto(HOST + "/late")
        fr = None
        for _ in range(60):
            fr = next((f for f in page.frames if f.url.endswith("/frame")), None)
            if fr:
                break
            await asyncio.sleep(0.05)
        assert fr is not None
        await fr.fill("#email", "member@tv.test")
        await fr.fill("#pw", "S3cret-frame")
        await fr.click("#go")
        assert await _wait(sent, 0), "a late iframe was never watched"
        await b.close()
    _chromium(body)


def test_a_page_attached_after_it_loaded_is_watched_in_every_frame():
    """A tab adopted after a switch / reconnect: attach() runs on an already
    loaded page whose iframe has not been seen before."""
    async def body(pw_mod, p):
        w, sent = _watcher()
        b, ctx = await _ctx(pw_mod, p)
        page = await ctx.new_page()
        await page.goto(HOST + "/late")
        for _ in range(60):
            if any(f.url.endswith("/frame") for f in page.frames):
                break
            await asyncio.sleep(0.05)
        await w.attach(page)  # AFTER load, iframe already there
        fr = next(f for f in page.frames if f.url.endswith("/frame"))
        await fr.fill("#email", "member@tv.test")
        await fr.fill("#pw", "S3cret-adopt")
        await fr.click("#go")
        assert await _wait(sent, 0), "an adopted page's iframe was not watched"
        await b.close()
    _chromium(body)


def test_a_popup_window_is_watched_once_attached():
    async def body(pw_mod, p):
        w, sent = _watcher()
        b, ctx = await _ctx(pw_mod, p)
        page = await ctx.new_page()
        await page.goto(HOST + "/blank")
        async with ctx.expect_page() as info:
            await page.evaluate("window.open('/spa', '_blank')")
        pop = await info.value
        await w.attach(pop)
        await pop.wait_for_load_state()
        await pop.fill("#email", "member@tv.test")
        await pop.click("#next")
        await pop.fill("#pw", "S3cret-pop")
        await pop.click("#go")
        assert await _wait(sent, 0), "a popup login was not captured"
        await b.close()
    _chromium(body)


def test_eye_toggle_alone_does_not_offer():
    async def body(pw_mod, p):
        w, sent = _watcher()
        b, ctx = await _ctx(pw_mod, p)
        page = await ctx.new_page()
        await w.attach(page)
        await page.goto(HOST + "/eye")
        await page.fill("#email", "member@tv.test")
        await page.fill("#pw", "S3cret-eye")
        await page.click("#eye")
        assert not await _wait(sent, 0, 1.0), "the show-password eye triggered a save offer"
        await b.close()
    _chromium(body)


def test_already_saved_says_so_instead_of_silence():
    v = FakeVault()
    v.add_entry("tv", "login", url="https://login.tv-fixture.test", username="member@tv.test",
                password="S3cret-same", owner="owner@example.com")
    w, sent = _watcher(v)

    async def go():
        o = await w.handle(HOST + "/pw", {"kind": "login", "username": "member@tv.test",
                                          "password": "S3cret-same"})
        assert o is not None and o["action"] == "saved"
    run(go())
    assert sent and sent[-1]["t"] == "cred_offer" and sent[-1]["action"] == "saved"
    assert "S3cret-same" not in str(sent)
