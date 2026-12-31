"""One-tap vault sign-in for the streamed browser.

Signing in should be as easy as with a password manager: the username and
password are filled in, and the authenticator code follows once one is chosen.

``run_signin`` drives a whole login from ONE tap: username, Enter, wait for
the password page, password, Enter, then — when the site asks for an
authenticator code — ask the client for it (``otp_wanted``), type what comes
back, Enter. Microsoft's "Verify your identity" method chooser is answered
with its verification-code option on the way.

Trust path is unchanged from Fill: the plaintext arrives on the requester's
own pane socket, fetched by their browser from /api/vault over their own
session, and goes into the page through the same fill helpers (Input.
insertText / native setter) a typed password already rides. Nothing here
logs, stores or returns a credential, and no model ever sees one.

Every step is bounded; the coroutine runs as its own task so the pane's input
loop never blocks on a slow login page.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

log = logging.getLogger("neo.vault_signin")

# What the current page is asking for, across every frame. "user" is the
# STRICT username test (email type, or user/email/login words) so an OTP box
# is never mistaken for a username field.
_STATE_JS = """
() => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none' && Number(cs.opacity) !== 0;
  };
  const all = [];
  const walk = (root) => {
    root.querySelectorAll('input').forEach((el) => all.push(el));
    root.querySelectorAll('*').forEach((el) => { if (el.shadowRoot) walk(el.shadowRoot); });
  };
  walk(document);
  const inputs = all.filter((el) => !el.disabled && !el.readOnly && visible(el));
  const typ = (el) => (el.getAttribute('type') || 'text').toLowerCase();
  const hay = (el) => {
    let t = '';
    try { (el.labels ? Array.from(el.labels) : []).forEach((l) => { t += ' ' + l.textContent; }); } catch (e) {}
    return [el.getAttribute('name'), el.getAttribute('id'), el.getAttribute('autocomplete'),
            el.getAttribute('aria-label'), el.placeholder, t].join(' ').toLowerCase();
  };
  const isOtp = (el) => {
    const t = typ(el);
    if (!['text', 'tel', 'number', 'password'].includes(t)) return false;
    const h = hay(el);
    if ((el.getAttribute('autocomplete') || '').toLowerCase() === 'one-time-code') return true;
    const ml = Number(el.getAttribute('maxlength') || 0);
    const numeric = (el.getAttribute('inputmode') || '') === 'numeric' || t === 'tel' || t === 'number' ||
      /\\[0-9\\]|\\\\d/.test(el.getAttribute('pattern') || '');
    if (/\\b(otc|otp|totp|mfa|2fa)\\b|one.?time|verification|security code|passcode|auth.?code|\\bcode\\b/.test(h)) {
      return t !== 'password' || /otp|otc|code/.test(h);
    }
    return numeric && ml >= 6 && ml <= 8;
  };
  const isUser = (el) => {
    const t = typ(el);
    if (!['text', 'email', 'tel'].includes(t) || isOtp(el)) return false;
    if (t === 'email') return true;
    const h = hay(el);
    if (/search|query/.test(h)) return false;
    return ['user', 'email', 'e-mail', 'login', 'identifier', 'phone', 'account'].some((w) => h.includes(w));
  };
  const otp = inputs.some(isOtp);
  const pass = inputs.some((el) => typ(el) === 'password' && !isOtp(el));
  const user = inputs.some(isUser);
  // Microsoft's proof chooser: a list of methods, one of which is the code.
  const CODE_RE = /(use a verification code|enter a code|verification code from|authenticator app.{0,40}code|code from (my|your|the) (mobile )?(authenticator|app)|i can.?t use my microsoft authenticator|sign in another way|use a different verification option)/i;
  let chooser = false;
  if (!otp && !pass) {
    document.querySelectorAll('button, a, [role="button"], [data-value], div.table, div[role="listitem"]').forEach((el) => {
      if (!chooser && visible(el) && CODE_RE.test((el.innerText || el.textContent || '').trim().slice(0, 200))) chooser = true;
    });
  }
  return { user, pass, otp, chooser };
}
"""

# Click the best "verification code" option on a method chooser. Prefers
# the code option itself over the "another way" links that lead to it.
_CHOOSE_CODE_JS = """
() => {
  const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 1 && r.height > 1; };
  const PRIMARY = /(use a verification code|enter a code|verification code from|authenticator app.{0,40}code|code from (my|your|the) (mobile )?(authenticator|app))/i;
  const SECONDARY = /(i can.?t use my microsoft authenticator|sign in another way|use a different verification option)/i;
  const els = Array.from(document.querySelectorAll('[data-value="PhoneAppOTP"], button, a, [role="button"], [data-value], div.table, div[role="listitem"]')).filter(visible);
  const txt = (el) => (el.innerText || el.textContent || '').trim().slice(0, 200);
  let el = els.find((e) => e.getAttribute('data-value') === 'PhoneAppOTP')
        || els.find((e) => PRIMARY.test(txt(e)))
        || els.find((e) => SECONDARY.test(txt(e)));
  if (!el) return '';
  el.click();
  return txt(el).slice(0, 60);
}
"""

_OTP_FILL_JS = """
(code) => {
  const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 1 && r.height > 1; };
  const typ = (el) => (el.getAttribute('type') || 'text').toLowerCase();
  const all = [];
  const walk = (root) => {
    root.querySelectorAll('input').forEach((el) => all.push(el));
    root.querySelectorAll('*').forEach((el) => { if (el.shadowRoot) walk(el.shadowRoot); });
  };
  walk(document);
  const inputs = all.filter((el) => !el.disabled && !el.readOnly && visible(el) &&
    ['text', 'tel', 'number', 'password'].includes(typ(el)));
  const h = (el) => [el.getAttribute('name'), el.getAttribute('id'), el.getAttribute('autocomplete'),
    el.getAttribute('aria-label'), el.placeholder].join(' ').toLowerCase();
  const otpish = (el) => (el.getAttribute('autocomplete') || '').toLowerCase() === 'one-time-code' ||
    /\\b(otc|otp|totp|mfa|2fa)\\b|one.?time|verification|security code|passcode|auth.?code|code/.test(h(el)) ||
    ((el.getAttribute('inputmode') || '') === 'numeric' || ['tel', 'number'].includes(typ(el)));
  const set = (el, v) => {
    const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value').set;
    el.focus(); setter.call(el, v);
    el.dispatchEvent(new Event('input', { bubbles: true }));
    el.dispatchEvent(new Event('change', { bubbles: true }));
  };
  // Split boxes: one input per digit (maxlength 1).
  const boxes = inputs.filter((el) => Number(el.getAttribute('maxlength') || 0) === 1);
  if (boxes.length >= code.length && boxes.length <= 8) {
    boxes.slice(0, code.length).forEach((el, i) => set(el, code[i]));
    boxes[code.length - 1].setAttribute('data-neo-filled', 'otp');
    return true;
  }
  const el = inputs.find(otpish);
  if (!el) return false;
  set(el, code);
  el.setAttribute('data-neo-filled', 'otp');
  return el.value === code;
}
"""

_CLEAR_MARKS_JS = """
() => { document.querySelectorAll('[data-neo-filled]').forEach((e) => e.removeAttribute('data-neo-filled')); }
"""

Report = Callable[[str, bool, str], Awaitable[None]]


def _frames(page) -> list:
    try:
        main = page.main_frame
        return [main] + [f for f in page.frames if f is not main]
    except Exception:  # noqa: BLE001
        return []


async def page_state(page) -> dict[str, bool]:
    """OR of _STATE_JS over every frame (SSO forms live in iframes)."""
    out = {"user": False, "pass": False, "otp": False, "chooser": False}
    for fr in _frames(page):
        try:
            r = await fr.evaluate(_STATE_JS)
        except Exception:  # noqa: BLE001 — detached / navigating frame
            continue
        if isinstance(r, dict):
            for k in out:
                out[k] = out[k] or bool(r.get(k))
    return out


async def _clear_marks(page) -> None:
    for fr in _frames(page):
        try:
            await fr.evaluate(_CLEAR_MARKS_JS)
        except Exception:  # noqa: BLE001
            pass


async def _submit(page, kind: str) -> bool:
    """Press Enter in the field the fill just landed in (whichever frame)."""
    for fr in _frames(page):
        try:
            loc = fr.locator(f'[data-neo-filled="{kind}"]')
            if await loc.count() == 0:
                continue
            await loc.first.press("Enter", timeout=4000)
            return True
        except Exception:  # noqa: BLE001 — navigated away mid-press is success
            return True
    return False


async def _wait_for(page, pred: Callable[[dict], bool], timeout: float) -> dict:
    """Poll the page state until ``pred`` holds or ``timeout`` passes."""
    deadline = time.monotonic() + timeout
    st: dict = {}
    while True:
        st = await page_state(page)
        if pred(st) or time.monotonic() >= deadline:
            return st
        await asyncio.sleep(0.35)


async def run_signin(
    get_page: Callable[[], Any],
    get_cdp: Callable[[], Any],
    username: str,
    password: str,
    report: Report,
    want_otp: Callable[[], Awaitable[str | None]],
    *,
    step_timeout: float = 15.0,
) -> bool:
    """Sign in with one tap. ``get_page``/``get_cdp`` return the CURRENT
    page/session (a popup or navigation can swap them mid-login).
    ``want_otp`` asks the client for an authenticator code and returns it
    (or None when none came). ``report(stage, ok, msg)`` narrates."""
    from neo.web.routes.browser_session import _autofill_field

    page = get_page()
    if page is None:
        await report("error", False, "The browser isn't ready yet.")
        return False
    st = await page_state(page)
    if not (st["user"] or st["pass"] or st["otp"] or st["chooser"]):
        await report("no_field", False, "No sign-in field on this page. Tap the field, then try again.")
        return False

    # 1. Username (unless the page already moved past it).
    if st["user"] and username and not st["otp"]:
        await _clear_marks(page)
        if not await _autofill_field(page, get_cdp(), "username", username):
            await report("no_field", False, "Couldn't type the username here.")
            return False
        await report("username", True, "Username entered.")
        if not st["pass"]:
            await _submit(page, "username")
            st = await _wait_for(get_page(), lambda s: s["pass"] or s["otp"] or s["chooser"],
                                 step_timeout)
            if not (st["pass"] or st["otp"] or st["chooser"]):
                await report("timeout", False, "The password page didn't appear. Finish on the page.")
                return False

    # 2. Password (single-page forms fill both, then submit once).
    page = get_page()
    if st["pass"] and password:
        await _clear_marks(page)
        if not await _autofill_field(page, get_cdp(), "password", password):
            await report("no_field", False, "Couldn't type the password here.")
            return False
        await report("password", True, "Password entered. Signing in…")
        await _submit(page, "password")
        st = await _wait_for(
            get_page(), lambda s: s["otp"] or s["chooser"] or not (s["pass"] or s["user"]),
            step_timeout)
        if st["pass"] and not (st["otp"] or st["chooser"]):
            await report("password_rejected", False,
                         "Still on the password page. Check the page for an error.")
            return False

    # 3. Method chooser → the verification-code option (at most twice: the
    #    "can't use the app" link first, then the code option it reveals).
    for _ in range(2):
        if st["otp"] or not st["chooser"]:
            break
        picked = ""
        for fr in _frames(get_page()):
            try:
                picked = await fr.evaluate(_CHOOSE_CODE_JS)
            except Exception:  # noqa: BLE001
                continue
            if picked:
                break
        if not picked:
            break
        await report("chooser", True, "Choosing the authenticator code option…")
        st = await _wait_for(get_page(), lambda s: s["otp"], step_timeout / 2)

    if not st["otp"]:
        await report("done", True, "Signed in." if not st["chooser"]
                     else "Pick a sign-in method on the page.")
        return True

    # 4. Authenticator code from the client (same vault entry), then Enter.
    await report("otp_wanted", True, "Getting your authenticator code…")
    code = await want_otp()
    if not code:
        await report("otp_missing", False, "Type the authenticator code on the page.")
        return False
    code = "".join(ch for ch in str(code) if ch.isdigit())[:8]
    if not code:
        await report("otp_missing", False, "Type the authenticator code on the page.")
        return False
    page = get_page()
    await _clear_marks(page)
    typed = False
    for fr in _frames(page):
        try:
            if await fr.evaluate(_OTP_FILL_JS, code):
                typed = True
                break
        except Exception:  # noqa: BLE001
            continue
    if not typed:
        await report("otp_missing", False, "Couldn't find the code box. Type the code on the page.")
        return False
    await _submit(page, "otp")
    st = await _wait_for(get_page(), lambda s: not s["otp"], step_timeout)
    if st["otp"]:
        await report("otp_rejected", False, "The code didn't go through. Check the page.")
        return False
    await report("done", True, "Signed in.")
    return True
