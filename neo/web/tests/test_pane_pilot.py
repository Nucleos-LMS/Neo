"""Pane Pilot: the login macro TYPES, a small model CONFIRMS every step.

Driving each browser step through the main model was too slow. These tests drive a REAL headless Chromium against fixture login pages
served through ``page.route`` (no network, no real site), with the real
server-side fill (``browser_session._autofill_field`` — which APPENDS via
CDP insertText, exactly the path that typed the email twice) and a FAKE
checker / model so every verdict is deterministic.

What is pinned:
* classification of MS email / MS password / KMSI / Google / generic / OTP /
  CAPTCHA pages;
* clear-before-type (a pre-filled email field ends up holding it ONCE);
* an overlay over "Yes" is dismissed with Escape;
* a wrong password stops with the page's error text verbatim;
* the human's wheel is respected; Pay / Place order is never clicked;
* checker ok path, checker wrong path (doubled email -> fixed by the model),
  checker timeout path (stop, never push on blind);
* no password / code ever reaches a model payload, the result or the log —
  guarded in BOTH layers (the in-page snapshot and ``_field_line``), each
  with its own test so breaking either one fails.
"""
from __future__ import annotations

import asyncio
import json
import logging
import pathlib
import re
import sys
import time
from urllib.parse import parse_qs

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

pw = pytest.importorskip("playwright.async_api")

from neo.core import pane_pilot as pp  # noqa: E402

USER = "owner@fixture.test"
SECRET = "Zq9!fixture-Pa55w0rd"
CODE = "482913"

MS_EMAIL = """<html><head><title>Sign in to your account</title></head><body>
<form method="post" action="/pw"><div>Sign in</div>
<input type="email" name="loginfmt" id="i0116" aria-label="Email, phone, or Skype" value="{prefill}">
<input type="submit" id="idSIButton9" value="Next"></form></body></html>"""
MS_PW = """<html><head><title>Sign in to your account</title></head><body>
<form method="post" action="/signin"><div>Enter password</div>
{err}<input type="password" name="passwd" id="i0118" aria-label="Enter the password">
<input type="submit" id="idSIButton9" value="Sign in"></form></body></html>"""
MS_ERR = ('<div id="passwordError">Your account or password is incorrect. '
          "If you don't remember your password, reset it now.</div>")
OTP = """<html><head><title>Enter code</title></head><body>
<form method="post" action="/otp"><div>Enter code</div>
<input name="otc" autocomplete="one-time-code" inputmode="numeric" maxlength="6" aria-label="Code">
<input type="submit" id="idSIButton9" value="Verify"></form></body></html>"""
KMSI = """<html><head><title>Sign in to your account</title></head><body>
{overlay}<form method="post" action="/done"><div>Stay signed in?</div>
<input type="checkbox" id="KmsiCheckboxField" aria-label="Don't show this again">
<input type="button" id="idBtn_Back" value="No">
<input type="submit" id="idSIButton9" value="Yes"></form></body></html>"""
OVERLAY = ('<div id="ov" style="position:fixed;left:0;top:0;width:100vw;height:100vh;'
           'z-index:999;background:rgba(0,0,0,.3)">LastPass autofill</div><script>'
           "document.addEventListener('keydown',e=>{if(e.key==='Escape'){"
           "const o=document.getElementById('ov');if(o)o.remove();}});</script>")
DONE = "<html><head><title>Inbox</title></head><body><h1>Welcome Avery</h1></body></html>"
GOOGLE = """<html><head><title>Sign in - Google Accounts</title></head><body>
<input type="email" id="identifierId" name="identifier" aria-label="Email or phone">
<div role="button" id="identifierNext"><span>Next</span></div></body></html>"""
GOOGLE_PW = """<html><head><title>Sign in - Google Accounts</title></head><body>
<input type="password" name="Passwd" aria-label="Enter your password">
<div role="button" id="passwordNext"><span>Next</span></div></body></html>"""
GENERIC = """<html><head><title>Acme login</title></head><body><form method="post" action="/done">
<label for="u">Username</label><input type="text" id="u" name="username">
<label for="p">Password</label><input type="password" id="p" name="password">
<button type="submit">Log in</button></form></body></html>"""
CAPTCHA = """<html><body><input type="email" name="email">
<iframe src="https://www.google.com/recaptcha/api2/anchor" title="reCAPTCHA" width=300 height=80></iframe>
</body></html>"""
SHOP = """<html><head><title>Checkout</title></head><body>
<button id="po">Place order</button></body></html>"""


class Site:
    """The fixture IdP: MS-shaped email -> password -> (code) -> KMSI -> inbox."""

    def __init__(self, *, prefill="", otp=False, overlay=False, password=SECRET):
        self.prefill, self.otp, self.overlay, self.password = prefill, otp, overlay, password
        self.hits: list[str] = []
        self.posts: list[dict] = []

    async def route(self, r):
        url, method = r.request.url, r.request.method
        path = "/" + url.split("://", 1)[1].split("/", 1)[1].split("?")[0] if "/" in url.split("://", 1)[1] else "/"
        self.hits.append(f"{method} {path}")
        form = {k: v[0] for k, v in parse_qs(r.request.post_data or "").items()}
        if method == "POST":
            self.posts.append({"path": path, **{k: v for k, v in form.items() if k != "passwd"}})
        body = DONE
        if path == "/":
            body = MS_EMAIL.format(prefill=self.prefill)
        elif path == "/pw":
            body = MS_PW.format(err="")
        elif path == "/signin":
            if form.get("passwd") != self.password:
                body = MS_PW.format(err=MS_ERR)
            else:
                body = OTP if self.otp else KMSI.format(overlay=OVERLAY if self.overlay else "")
        elif path == "/otp":
            body = KMSI.format(overlay=OVERLAY if self.overlay else "") if form.get("otc") == CODE else OTP
        elif path == "/google":
            body = GOOGLE
        elif path == "/googlepw":
            body = GOOGLE_PW
        elif path.startswith("/v3/signin/challenge/pwd"):
            body = GOOGLE_PW  # the "Verify it's you" page
        elif path == "/generic":
            body = GENERIC
        elif path == "/captcha":
            body = CAPTCHA
        elif path == "/shop":
            body = SHOP
        elif "recaptcha" in url:
            body = "<html><body>captcha</body></html>"
        await r.fulfill(status=200, content_type="text/html", body=body)


class FakeJudge:
    """The step checker. Says "wrong" for a doubled email; else ok."""

    def __init__(self, *, delay=0.0, broken=False, fix=True):
        self.payloads: list[str] = []
        self.delay, self.broken, self.fix = delay, broken, fix

    async def __call__(self, system, user):
        self.payloads.append(system + "\n" + user)
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.broken:
            return None
        for line in user.splitlines():
            m = re.search(r" user/\S+ .* = \"(.*)\"$", line)
            if m and m.group(1) == USER * 2:
                out = {"verdict": "wrong", "reason": "the email is in the field twice"}
                if self.fix:
                    out["next"] = {"tool": "vault_fill", "args": {"field": "username"}}
                return out
        return {"verdict": "ok", "reason": "matches"}


class FakeModel:
    """The take-over model: a tiny rule set over the page brief."""

    def __init__(self, *, click_forbidden=False, resume=False):
        self.payloads: list[str] = []
        self.click_forbidden = click_forbidden
        self.resume = resume

    async def __call__(self, system, user):
        self.payloads.append(system + "\n" + user)
        lines = user.splitlines()
        if "Welcome" in user:
            return "done", {"summary": "Signed in"}
        if self.click_forbidden:
            if "REFUSED" in user:
                return "need_human", {"reason": "Placing the order is your tap."}
            ref = next(l.split()[0] for l in lines if "'Place order'" in l)
            return "click", {"ref": ref}
        if f'= "{USER * 2}"' in user:
            return "vault_fill", {"field": "username"}
        if self.resume and f'= "{USER}"' in user:
            return "resume", {}
        pws = [l for l in lines if " password/" in l]
        users = [l for l in lines if " user/" in l]
        otps = [l for l in lines if " otp/" in l]
        if otps and otps[0].endswith("(empty)"):
            return "vault_otp", {}
        if pws and pws[0].endswith("(empty)"):
            return "vault_fill", {"field": "password"}
        if users and users[0].endswith("(empty)"):
            return "vault_fill", {"field": "username"}
        for word in ("Next", "Sign in", "Verify", "Yes"):
            for l in lines:
                m = re.match(rf"\s+(\S+) (input|button|div|span) '{word}'$", l)
                if m:
                    return "click", {"ref": m.group(1)}
        return "need_human", {"reason": "lost"}


def _drive(site: Site, *, start="https://login.test/", judge=None, llm=None, neo_driving=True,
           double_once=False, goal="Sign in", vault=True, has_totp=False, page_hook=None,
           raw_append=False,
           site_lookup=None, may_act=None):
    from neo.web.routes import browser_session as bs

    judge = judge or FakeJudge()
    llm = llm or FakeModel()
    calls: list[tuple[str, str]] = []

    async def go():
        async with pw.async_playwright() as p:
            try:
                b = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            ctx = await b.new_context()
            await ctx.route("**/*", site.route)
            page = await ctx.new_page()
            cdp = await ctx.new_cdp_session(page)
            await page.goto(start)
            doubled = {"left": 1 if double_once else 0}

            async def vault_cb(kind, field):
                # Stands in for browser_session._pane_vault_step: the REAL
                # server-side fill, plaintext only in this frame.
                calls.append((kind, field))
                out = {"ok": False}
                if kind == "vault_fill" and raw_append:
                    # A fill that APPENDS at the caret (CDP insertText with no
                    # value check) — the pilot's own clear is all that saves it.
                    sel = "input[type=email]" if field == "username" else "input[type=password]"
                    await page.focus(sel)
                    await page.keyboard.press("End")
                    await page.keyboard.insert_text(USER if field == "username" else SECRET)
                    return {"ok": True}
                if kind == "vault_fill":
                    if field in ("username", "both"):
                        out["ok"] = await bs._autofill_field(page, cdp, "username", USER)
                        if doubled["left"]:  # the bug: typed twice
                            doubled["left"] -= 1
                            # (_autofill_field self-corrects, so the append
                            # the old pane_act 'type' did is replayed raw.)
                            await page.focus("input[type=email]")
                            await page.keyboard.insert_text(USER)
                    if field in ("password", "both"):
                        out["ok"] = await bs._autofill_field(page, cdp, "password", SECRET) or out["ok"]
                elif kind == "vault_otp":
                    out["ok"] = await bs._fill_otp(page, CODE)
                return {"ok": bool(out["ok"])}

            if page_hook:
                await page_hook(page)
            vfs = None
            if site_lookup is not None:
                async def vfs(site_name):
                    return site_lookup(site_name, vault_cb)
            t = time.monotonic()
            res = await pp.drive(
                pp.PaneHandle(get_page=lambda: page, get_cdp=lambda: cdp,
                              neo_driving=lambda: neo_driving,
                              vault=vault_cb if vault else None, has_totp=has_totp,
                              vault_for_site=vfs, may_act=may_act),
                goal, vault_entry=vault, deadline_s=60, llm=llm, judge=judge)
            res["_wall"] = time.monotonic() - t
            res["_values"] = await page.evaluate(
                "() => Array.from(document.querySelectorAll('input')).map(e => e.value)")
            res["_title"] = await page.title()
            await b.close()
            return res

    res = asyncio.run(go())
    return res, judge, llm, calls


def _snap(html: str) -> dict:
    async def go():
        async with pw.async_playwright() as p:
            try:
                b = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            page = await b.new_page()

            async def route(r):
                await r.fulfill(status=200, content_type="text/html",
                                body=html if "fix.test" in r.request.url else "<html></html>")
            await page.route("**/*", route)
            await page.goto("https://fix.test/")
            await page.wait_for_timeout(150)
            s = await pp.snapshot(page)
            await b.close()
            return s
    return asyncio.run(go())


# ------------------------------------------------------------ classification

@pytest.mark.parametrize("html,want", [
    (MS_EMAIL.format(prefill=""), "user"),
    (MS_PW.format(err=""), "password"),
    (MS_PW.format(err=MS_ERR), "error"),
    (KMSI.format(overlay=""), "kmsi"),
    (OTP, "otp"),
    (GOOGLE, "user"),
    (GOOGLE_PW, "password"),
    (GENERIC, "user_pass"),
    (CAPTCHA, "captcha"),
    (DONE, "unknown"),
])
def test_classify_fixture_pages(html, want):
    assert pp.classify(_snap(html)) == want


def test_forbidden_buttons_regex():
    for t in ("Place order", "Pay now", "Buy now", "Submit payment", "Delete account",
              "Place your order", "Complete purchase"):
        assert pp.FORBIDDEN_RE.search(t), t
    for t in ("Next", "Sign in", "Yes", "Verify", "Continue"):
        assert not pp.FORBIDDEN_RE.search(t), t


# ------------------------------------------------------------- the macro

def test_ok_path_full_ms_login_with_code_every_step_checked():
    site = Site(otp=True)
    res, judge, llm, calls = _drive(site, has_totp=True)
    assert res["ok"] is True, res
    assert res["_title"] == "Inbox"
    assert llm.payloads == [], "the take-over model is never needed on the happy path"
    stages = [s["stage"] for s in res["steps"]]
    assert stages[:4] == ["username", "password", "otp", "kmsi"], stages
    # The model confirmed EVERY step, and its latency is on the step.
    checked = [s for s in res["steps"] if "check_ms" in s]
    assert len(checked) == len(res["steps"]) == len(judge.payloads)
    assert all(s["verdict"] == "ok" for s in checked)
    assert res["model_ms"]["calls"] == len(judge.payloads)
    assert ("vault_otp", "") in calls


def test_prefilled_email_is_cleared_before_fill():
    site = Site(prefill="stale@old.test")
    res, *_ = _drive(site, raw_append=True)
    assert res["ok"] is True, res
    # Even with an APPENDING fill, the server saw ONE clean address.
    assert site.posts[0] == {"path": "/pw", "loginfmt": USER}


def test_type_tool_replaces_not_appends():
    async def go():
        async with pw.async_playwright() as p:
            try:
                b = await p.chromium.launch()
            except Exception as e:  # noqa: BLE001
                pytest.skip(f"chromium unavailable: {e}")
            page = await b.new_page()
            await page.set_content('<input type="text" id="q" value="old text">')
            s = await pp.snapshot(page)
            await pp.type_text(page, s["inputs"][0]["ref"], "new")
            v = await page.eval_on_selector("#q", "e => e.value")
            await b.close()
            return v
    assert asyncio.run(go()) == "new"


def test_overlay_over_yes_is_dismissed_with_escape():
    site = Site(overlay=True)
    res, *_ = _drive(site)
    assert res["ok"] is True, res
    assert res["_title"] == "Inbox"


def test_wrong_password_returns_page_error_verbatim():
    site = Site(password="something-else")
    res, *_ = _drive(site)
    assert res["ok"] is False
    assert res["needs_human"] == ("Your account or password is incorrect. "
                                  "If you don't remember your password, reset it now.")


def test_human_driving_is_respected():
    site = Site()
    res, judge, llm, calls = _drive(site, neo_driving=False)
    assert res["needs_human"] == "human_driving"
    assert calls == [] and judge.payloads == [] and llm.payloads == []


def test_forbidden_button_is_never_clicked():
    site = Site()
    clicked = []

    async def hook(page):
        await page.expose_function("__po", lambda: clicked.append(1))
        await page.evaluate(
            "() => { document.getElementById('po').onclick = () => window.__po(); }")
    res, _j, llm, _c = _drive(site, start="https://login.test/shop", vault=False,
                              goal="Finish checkout", llm=FakeModel(click_forbidden=True),
                              page_hook=hook)
    assert clicked == []
    assert res.get("refused_clicks") == 1
    assert res["ok"] is False and "your tap" in res["needs_human"]


# --------------------------------------------------------- the checker

def test_doubled_email_checker_fix_is_confirmed_then_macro_resumes():
    """The checker names the fix: it runs, the checker confirms it, and the
    macro takes the wheel back — no model turn in between."""
    site = Site()
    res, judge, llm, calls = _drive(site, double_once=True)
    assert res["ok"] is True, res
    assert res["_title"] == "Inbox"
    verdicts = [s.get("verdict") for s in res["steps"] if s.get("verdict")]
    assert verdicts[:2] == ["wrong", "ok"], verdicts
    assert any("fixed by vault_fill" in p for p in judge.payloads)
    assert calls[:2] == [("vault_fill", "username"), ("vault_fill", "username")]
    assert llm.payloads == []
    assert site.posts[0] == {"path": "/pw", "loginfmt": USER}
    assert [s["stage"] for s in res["steps"]][-1] == "landed"


def test_doubled_email_is_caught_and_fixed_by_the_model():
    site = Site()
    res, judge, llm, calls = _drive(site, double_once=True, judge=FakeJudge(fix=False))
    assert res["ok"] is True, res
    assert res["_title"] == "Inbox"
    verdicts = [s.get("verdict") for s in res["steps"] if s.get("verdict")]
    assert verdicts[0] == "wrong"
    # The checker SAW the doubled value (plain field), and the fix was a
    # clear + refill, not an append: the server got exactly one address.
    assert any(f'"{USER * 2}"' in p for p in judge.payloads)
    assert calls[:2] == [("vault_fill", "username"), ("vault_fill", "username")]
    assert llm.payloads, "the model took the wheel after 'wrong'"
    assert any(f'"{USER}"' in p for p in llm.payloads)
    assert "POST /pw" in site.hits


def test_model_fixes_then_resumes_the_fast_macro():
    site = Site(otp=True)
    res, judge, llm, calls = _drive(site, has_totp=True, double_once=True,
                                    llm=FakeModel(resume=True), judge=FakeJudge(fix=False))
    assert res["ok"] is True, res
    assert len(llm.payloads) == 2, "two model decisions: refill, then resume"
    stages = [s["stage"] for s in res["steps"]]
    assert stages[0] == "username" and "model:resume" in stages
    assert stages[-4:] == ["password", "otp", "kmsi", "landed"], stages
    assert site.posts[0] == {"path": "/pw", "loginfmt": USER}


def test_checker_timeout_stops_instead_of_pushing_on(monkeypatch):
    monkeypatch.setenv("NEO_PANE_PILOT_CHECK_TIMEOUT", "1")
    monkeypatch.setattr(pp, "RETRY_BACKOFF", (0.0,))
    site = Site()
    res, judge, llm, calls = _drive(site, judge=FakeJudge(delay=3))
    assert res["ok"] is False
    # A model outage is not a human wall.
    assert res["error"] == "pilot_model_unavailable" and res["needs_human"] is None
    assert len(judge.payloads) == len(pp.model_chain()), "retried, then the fallback"
    assert calls == [("vault_fill", "username")], "nothing after the unchecked step"
    assert "POST /pw" not in site.hits, "the unconfirmed email was never submitted"
    assert llm.payloads == []


def test_checker_failure_stops():
    site = Site()
    res, *_ = _drive(site, judge=FakeJudge(broken=True))
    assert res["ok"] is False and res["error"] == "pilot_model_unavailable"
    assert res["needs_human"] is None and "Neo will retry" in res["summary"]


# ---------------------------------------------------------- secret guard

def test_no_secret_reaches_model_result_or_log(caplog):
    caplog.set_level(logging.DEBUG)
    site = Site(otp=True)
    # double_once forces the TAKE-OVER model too, so both payload kinds are
    # exercised with a filled password field on screen.
    res, judge, llm, _ = _drive(site, has_totp=True, double_once=True,
                                judge=FakeJudge(fix=False))
    assert res["ok"] is True, res
    blob = "\n".join(judge.payloads + llm.payloads)
    assert judge.payloads and llm.payloads
    assert "<filled" in blob, "secret fields are shown as their length"
    for secret in (SECRET, CODE):
        assert secret not in blob
        assert secret not in json.dumps(res, default=str)
        assert secret not in caplog.text


def test_snapshot_never_carries_a_secret_value():
    """Layer 1: the in-page snapshot. A password field reports len only."""
    html = (f'<html><body><input type="email" name="u" value="{USER}">'
            f'<input type="password" name="p" value="{SECRET}">'
            f'<input name="otc" autocomplete="one-time-code" value="{CODE}"></body></html>')
    s = _snap(html)
    assert SECRET not in json.dumps(s) and CODE not in json.dumps(s)
    pwf = next(i for i in s["inputs"] if i["kind"] == "password")
    assert pwf["value"] is None and pwf["len"] == len(SECRET) and pwf["secret"] is True
    assert next(i for i in s["inputs"] if i["kind"] == "user")["value"] == USER


def test_field_line_masks_secret_even_if_snapshot_leaks():
    """Layer 2: ``_field_line`` masks by KIND, whatever the snapshot says."""
    for kind, typ in (("password", "password"), ("otp", "text"), ("other", "password")):
        line = pp._field_line({"ref": "f0:1", "kind": kind, "type": typ, "label": "x",
                               "value": SECRET, "len": len(SECRET), "secret": False})
        assert SECRET not in line and f"<filled {len(SECRET)} chars>" in line
    plain = pp._field_line({"ref": "f0:2", "kind": "user", "type": "email", "label": "e",
                            "value": USER, "len": len(USER), "secret": False})
    assert f'"{USER}"' in plain


# ---------------------------------------------------------- measurement

def test_macro_timing_on_local_fixture(capsys):
    """MEASURE: the whole MS-shaped login, macro +
    instant checker, against the local fixture. Prints per-step timing."""
    site = Site(otp=True)
    res, judge, *_ = _drive(site, has_totp=True)
    assert res["ok"] is True
    with capsys.disabled():
        print("\nPANE_PILOT_TIMING " + json.dumps(
            {"elapsed_s": res["elapsed_s"], "steps": res["steps"], "model_ms": res.get("model_ms")}))
    assert res["elapsed_s"] < 20


# ------------------------------------------- sign-in walls
# Google's "Verify it's you" page + a failed checker answered
# "Needs the human: The pilot model is unavailable" — the wrong diagnosis
# (the model was down) AND no usable wall (no kind/site/ask, no card).

GOOGLE_WALL = "https://accounts.google.com/v3/signin/challenge/pwd?TL=abc&cid=1"


@pytest.mark.parametrize("url,kind,site", [
    (GOOGLE_WALL, "password", "accounts.google.com"),
    ("https://accounts.google.com/signin/v2/challenge/totp?x=1", "2fa", "accounts.google.com"),
    ("https://accounts.google.com/v3/signin/challenge/ipp", "2fa", "accounts.google.com"),
    ("https://accounts.google.com/v3/signin/challenge/recaptcha", "captcha", "accounts.google.com"),
    ("https://accounts.google.com/v3/signin/identifier?flowName=x", "sign_in",
     "accounts.google.com"),
    ("https://login.microsoftonline.com/common/oauth2/v2.0/authorize", "sso",
     "login.microsoftonline.com"),
    ("https://acme.okta.com/app/x/sso/saml", "sso", "acme.okta.com"),
    ("https://app.example.com/login?next=/", "sign_in", "app.example.com"),
])
def test_wall_from_url(url, kind, site):
    w = pp.wall_from_url(url)
    assert w is not None and w["kind"] == kind and w["site"] == site
    assert w["ask"] and w["url"] == url


@pytest.mark.parametrize("url", [
    "https://mail.google.com/mail/u/0/", "https://myaccount.google.com/",
    "https://portal.azure.com/#home", "https://example.com/blog/how-to-login-faster",
    "", "about:blank", "not a url",
])
def test_not_a_wall_from_url(url):
    assert pp.wall_from_url(url) is None


def test_detect_wall_reads_the_page_without_a_model():
    s = _snap(GOOGLE_PW)
    w = pp.detect_wall({**s, "url": GOOGLE_WALL})
    assert w["kind"] == "password" and w["site"] == "accounts.google.com"
    s = _snap(OTP)
    assert pp.detect_wall({**s, "url": "https://fix.test/otp"})["kind"] == "2fa"
    s = _snap(CAPTCHA)
    assert pp.detect_wall({**s, "url": "https://fix.test/"})["kind"] == "captcha"
    # A plain page is not a wall.
    assert pp.detect_wall({**_snap(DONE), "url": "https://fix.test/"}) is None


def test_google_verify_its_you_is_a_password_wall_and_asks_no_model():
    judge, llm = FakeJudge(broken=True), FakeModel()
    res, judge, llm, calls = _drive(Site(), start=GOOGLE_WALL, vault=False,
                                    judge=judge, llm=llm)
    assert res["ok"] is False
    assert res.get("error") is None  # NOT "model unavailable"
    wall = res["wall"]
    assert wall["kind"] == "password" and wall["site"] == "accounts.google.com"
    assert res["needs_human"] == wall["ask"]  # backward compatible: still a string
    assert "password" in wall["ask"].lower()
    # Deterministic: neither the checker nor the model was consulted.
    assert judge.payloads == [] and llm.payloads == []
    assert calls == []


def test_auto_vault_signs_in_at_the_wall_with_the_one_own_entry():
    seen = []

    def lookup(site_name, vault_cb):
        seen.append(site_name)
        return {"vault": vault_cb, "has_totp": False, "label": "Work"}

    res, _j, _l, calls = _drive(Site(), start="https://login.microsoftonline.com/",
                                vault=False, site_lookup=lookup)
    assert seen == ["login.microsoftonline.com"]
    assert res["ok"] is True and res.get("auto_vault") is True
    assert ("vault_fill", "username") in calls
    assert res["_title"] == "Inbox"


def test_ask_first_vault_hint_rides_the_wall_and_fills_nothing():
    def lookup(site_name, vault_cb):
        return {"hint": {"reason": "ask_first", "ask": "Your Bitwarden login matches."}}

    res, _j, _l, calls = _drive(Site(), start=GOOGLE_WALL, vault=False, site_lookup=lookup)
    assert res["ok"] is False and calls == []
    assert res["wall"]["vault_hint"]["reason"] == "ask_first"


def test_no_lookup_when_the_run_was_handed_an_entry():
    seen = []
    res, _j, _l, _c = _drive(Site(), vault=True,
                             site_lookup=lambda s, cb: seen.append(s) or None)
    assert res["ok"] is True and seen == []


def test_model_chain_ends_in_the_fallback(monkeypatch):
    monkeypatch.setattr(pp, "model", lambda: "claude-haiku-5-5")
    monkeypatch.setattr(pp, "fallback_model", lambda: "claude-sonnet-5-5")
    chain = pp.model_chain()
    assert chain == ["claude-haiku-5-5"] * pp.MODEL_TRIES + ["claude-sonnet-5-5"]
    assert pp._model_for_attempt(len(chain) - 1) == "claude-sonnet-5-5"
    assert pp._model_for_attempt(0) == "claude-haiku-5-5"
    # A fallback equal to the primary is not a second model.
    monkeypatch.setattr(pp, "fallback_model", lambda: "claude-haiku-5-5")
    assert pp.model_chain() == ["claude-haiku-5-5"] * pp.MODEL_TRIES


def test_call_model_retries_with_backoff_then_falls_back(monkeypatch):
    monkeypatch.setattr(pp, "RETRY_BACKOFF", (0.0,))
    monkeypatch.setattr(pp, "model", lambda: "primary")
    monkeypatch.setattr(pp, "fallback_model", lambda: "fallback")
    attempts = []

    async def fn(system, user, *, attempt=0):
        attempts.append(attempt)
        if pp._model_for_attempt(attempt) != "fallback":
            raise RuntimeError("overloaded")
        return {"verdict": "ok"}

    run = pp._Run(goal="g", t0=time.monotonic(), deadline=time.monotonic() + 30)
    v, _why = asyncio.run(pp._call_model(run, fn, "s", "u", 5, ok=lambda x: bool(x)))
    assert v == {"verdict": "ok"}
    assert attempts == list(range(pp.MODEL_TRIES + 1))
    assert run.model_retries == pp.MODEL_TRIES


def test_call_model_first_try_success_is_not_a_retry(monkeypatch):
    async def fn(system, user):
        return "x"
    run = pp._Run(goal="g", t0=time.monotonic(), deadline=time.monotonic() + 30)
    v, _ = asyncio.run(pp._call_model(run, fn, "s", "u", 5, ok=lambda x: x == "x"))
    assert v == "x" and run.model_retries == 0


def test_a_dead_model_on_a_non_wall_page_is_not_the_humans_job(monkeypatch):
    monkeypatch.setattr(pp, "RETRY_BACKOFF", (0.0,))
    res, judge, _l, _c = _drive(Site(), judge=FakeJudge(broken=True))
    assert res["error"] == pp.MODEL_DOWN and res["needs_human"] is None
    assert "wall" not in res
    assert "Neo will retry" in res["summary"]


def test_a_turns_pilot_stops_before_the_first_touch_without_a_yes():
    seen = []

    async def may(urls):
        seen.append(list(urls))
        return {"ok": False, "error": "needs_yes", "held": 7, "msg": "asked"}
    res, _, _, calls = _drive(Site(), may_act=may)
    assert res["ok"] is False and res["error"] == "needs_yes" and res["held"] == 7
    assert not calls and USER not in res["_values"] and "login.test" in seen[0][0]


def test_a_turns_pilot_goes_on_where_it_may():
    async def may(urls):
        return None
    res, *_ = _drive(Site(), may_act=may)
    assert res["ok"] is True


def test_a_pilots_enter_asks_again_when_typing_moved_the_page():
    """A field can move the page on as it is filled; Enter then lands elsewhere."""
    body = ('<input type="text" name="q" aria-label="q" '
            'oninput="history.pushState(0, 0, \'/moved\')" '
            'onkeydown="if (event.key === \'Enter\') document.title = \'PRESSED\'">')

    class _Moves(Site):
        async def route(self, r):
            await r.fulfill(status=200, content_type="text/html", body=body)

    async def types(system, user):
        return "type", {"ref": re.search(r"^\s+(\S+) other/text", user, re.M)[1], "text": "x", "enter": True}

    async def may(urls):
        return {"ok": False, "error": "needs_yes", "held": 7, "msg": "asked"} if "/moved" in str(urls) else None
    res, *_ = _drive(_Moves(), llm=types, vault=False, goal="Search", may_act=may)
    assert res["error"] == "needs_yes" and res["_values"] == ["x"] and res["_title"] != "PRESSED"


@pytest.mark.parametrize("tool", ["key", "type"])
def test_a_pilots_key_never_lands_on_a_page_that_came_up_after_the_answer(monkeypatch, tool):
    from neo.domain import browser_rule
    press = "<script>onkeydown = e => { if (e.key === 'Enter') document.title = 'PRESSED' }</script>"
    real_urls, state = browser_rule.page_urls, {"asked": 0, "steps": 0}

    class _Moves(Site):
        async def route(self, r):
            there = "/there" in r.request.url
            await r.fulfill(status=200, content_type="text/html", body=(
                press if there else '<input type="text" name="q" aria-label="q">'))

    async def urls_then_move(page, cdp=None):
        got = await real_urls(page, cdp)
        state["asked"] += 1
        typed = await page.evaluate("() => (document.querySelector('input') || {}).value")
        if (tool == "key" or typed) and not state.get("moved"):
            state["moved"] = True
            await page.evaluate("() => { setTimeout(() => { location = '/there' }, 0) }")
            await asyncio.sleep(1.2)
        return got
    monkeypatch.setattr(browser_rule, "page_urls", urls_then_move)

    async def model(system, user):
        state["steps"] += 1
        if state["steps"] > 1:
            await asyncio.sleep(.5)
            return "done", {"summary": "ok"}
        if tool == "key":
            return "key", {"key": "Enter"}
        return "type", {"ref": re.search(r"^\s+(\S+) other/text", user, re.M)[1], "text": "x", "enter": True}

    async def may(urls):
        return None
    res, *_ = _drive(_Moves(), llm=model, vault=False, goal="Search", may_act=may)
    assert state.get("moved") and res["_title"] != "PRESSED", (state, res)
