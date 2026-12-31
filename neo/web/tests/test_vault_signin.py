"""One-tap vault sign-in drives a whole multi-step login in real Chromium.

"I should put in the username and the
password, then the authenticator shall be automatic once you select one."
A virtual site (page.route, no network) serves user page -> password page ->
(method chooser) -> OTP page -> done, and every submitted value is recorded
from the form GETs so the test sees exactly what reached the "server".
"""
import asyncio
import pathlib
import sys
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

pw = pytest.importorskip("playwright.async_api")

USER = ('<html><body><form action="/pass"><label for="u">Email, phone, or Skype</label>'
        '<input type="email" name="loginfmt" id="u"><input type="password" name="passwd" '
        'style="display:none"><input type="submit" value="Next"></form></body></html>')
PASS = ('<html><body><form action="{next}"><input type="password" name="passwd">'
        '<input type="submit" value="Sign in"></form></body></html>')
CHOOSER = ('<html><body><h1>Verify your identity</h1>'
           '<div role="button" data-value="PhoneAppNotification">Approve a request on my '
           'Microsoft Authenticator app</div>'
           '<div role="button" data-value="PhoneAppOTP" onclick="location.href=\'/otp\'">'
           'Use a verification code</div></body></html>')
OTP = ('<html><body><form action="/done"><label>Enter code</label>'
       '<input type="tel" name="otc" maxlength="6" autocomplete="off">'
       '<input type="submit" value="Verify"></form></body></html>')
SINGLE = ('<html><body><form action="/done"><input type="text" name="username" '
          'placeholder="Username"><input type="password" name="password">'
          '<input type="submit"></form></body></html>')
DONE = '<html><body><h1>Welcome</h1></body></html>'
NOFORM = '<html><body><p>Just an article.</p><input type="search" name="q"></body></html>'


def _run(pages, start, *, code="123456"):
    from neo.web import vault_signin as vs

    async def go():
        async with pw.async_playwright() as p:
            try:
                b = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            ctx = await b.new_context()
            seen = []

            async def route(r):
                u = urlparse(r.request.url)
                if u.query:
                    seen.append((u.path, {k: v[0] for k, v in parse_qs(u.query).items()}))
                await r.fulfill(status=200, content_type="text/html",
                                body=pages.get(u.path, DONE))
            await ctx.route("**/*", route)
            page = await ctx.new_page()
            cdp = await ctx.new_cdp_session(page)
            await page.goto(f"https://login.test{start}")
            stages, asked = [], []

            async def report(stage, ok, msg):
                stages.append((stage, ok))

            async def want_otp():
                asked.append(True)
                return code

            ok = await vs.run_signin(lambda: page, lambda: cdp, "owner@example.com", "s3cret!",
                                     report, want_otp, step_timeout=8)
            final = urlparse(page.url).path
            await b.close()
            return ok, stages, asked, seen, final

    return asyncio.run(go())


def test_two_step_login_then_authenticator_code():
    ok, stages, asked, seen, final = _run(
        {"/": USER, "/pass": PASS.format(next="/otp"), "/otp": OTP}, "/")
    assert ok is True, stages
    assert asked == [True], "the OTP page must ask the client for the code"
    assert ("/pass", {"loginfmt": "owner@example.com"}) in seen
    assert ("/otp", {"passwd": "s3cret!"}) in seen
    assert ("/done", {"otc": "123456"}) in seen
    assert final == "/done"
    assert [s for s, _ in stages] == ["username", "password", "otp_wanted", "done"]


def test_microsoft_method_chooser_picks_the_verification_code():
    ok, stages, asked, seen, final = _run(
        {"/": USER, "/pass": PASS.format(next="/choose"), "/choose": CHOOSER, "/otp": OTP}, "/")
    assert ok is True, stages
    assert "chooser" in [s for s, _ in stages]
    assert ("/done", {"otc": "123456"}) in seen


def test_single_page_form_fills_both_and_submits_once():
    ok, stages, asked, seen, final = _run({"/": SINGLE}, "/")
    assert ok is True, stages
    assert seen == [("/done", {"username": "owner@example.com", "password": "s3cret!"})]
    assert asked == [], "no code page, no code asked for"


def test_no_login_field_types_nothing():
    ok, stages, asked, seen, final = _run({"/": NOFORM}, "/")
    assert ok is False and stages == [("no_field", False)]
    assert seen == []


def test_missing_code_stops_at_the_code_page():
    ok, stages, asked, seen, final = _run({"/": OTP}, "/", code=None)
    assert ok is False
    assert stages[-1] == ("otp_missing", False)
    assert seen == []
