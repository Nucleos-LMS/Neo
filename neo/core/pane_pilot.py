"""Pane Pilot: a small, fast brain that drives the right-pane browser.

WHY: browser navigation needs its own brain, one that can also fill vault
logins when the user selects one. When the main turn (a deep model with a huge
context) drives the pane one ``pane_act`` per tool round-trip, a single
Microsoft login (email -> Next -> password -> Sign in -> code -> Stay signed
in) costs six full big-context model steps and takes minutes. Two gotchas
are designed out here: ``type`` used to APPEND (the email went in
twice), and a password-manager popup sat over ``#idSIButton9`` so the click
timed out until someone pressed Escape.

HOW
---
1. A DETERMINISTIC LOGIN MACRO runs first, with no model at all. One
   snapshot of the page (every frame) is classified — username page,
   password page, single-page form, authenticator code, method chooser,
   "Stay signed in?", device-code entry, CAPTCHA, a visible error — and the
   matching step is taken directly on the pane's own Playwright page.
   Credentials go in through the SAME server-side vault fill the pane
   already uses (``PaneHandle.vault``), so the plaintext never enters this
   module: it sees booleans only. Every field is cleared before it is
   filled; every click first checks that nothing is lying over its target
   and presses Escape when something is.
2. THE MODEL CONFIRMS EVERY STEP ("macro types, model confirms" — Avery).
   After each macro action a small fast model
   (``claude-haiku-5-5`` by default, re-routable as purpose ``pane_pilot``
   in Settings > Models, every call in the spend ledger) gets the macro's
   stated expectation plus a compact post-action page summary — plain
   field values shown (so an email typed twice is visible), password /
   code / card fields ONLY as "<filled n chars>" — and answers
   ok | wrong | unknown. ok: the macro continues. wrong / unknown: the model
   takes over the loop with the tool set below (starting with the fix the
   checker named) until the goal is met or it hands back with need_human.
   A model call that fails or times out is RETRIED (MODEL_TRIES with
   backoff, then the fallback model); if every try fails the run STOPS —
   the pilot never pushes on blind — with ``error="pilot_model_unavailable"``
   and ``needs_human=None``: a model outage is not the human's job. Pages the macro can't classify go straight to the model. Every
   call is ONE stateless request.
3. SIGN-IN WALLS ARE NAMED WITHOUT THE MODEL. A
   Google "Verify it's you" challenge, an identity provider, a CAPTCHA, a
   code box or a password form the run has no credential for is classified
   from the URL / page alone (``detect_wall``). Before asking the human the
   caller's ``vault_for_site`` may supply the requester's own vault login
   for that site (never an ask-first Bitwarden import). Otherwise the result
   is ``needs_human="<the ONE step>"`` (a string, as always) plus
   ``wall={"kind": password|2fa|captcha|sso|sign_in, "site", "ask", "url"}``;
   the background runner posts a one-tap card to that live pane, notifies the
   requester, watches the URL and resumes the goal by itself once the human
   is past the wall.

HARD RULES (enforced here, not prompted):
* the human's wheel is respected: if the requester holds control the run
  stops with ``needs_human="human_driving"`` — it never takes control;
* Pay / Buy / Place order / Submit payment / Delete account are never
  clicked, whatever the model asks;
* no secret is ever an input, so none can be typed; the model may not type
  into a password field; nothing here reveals, logs or returns a secret,
  and the page summary NEVER includes an input's value;
* a CAPTCHA, an MFA prompt it can't answer, or a visible sign-in error
  stops the run with ``needs_human`` set to the page's own words.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger("neo.pane_pilot")

PURPOSE = "pane_pilot"

# Never pressed by the pilot — the human's tap, always.
FORBIDDEN_RE = re.compile(
    r"\b(pay( now)?|buy( now)?|place (your |my )?order|submit (your )?payment|"
    r"complete (your )?(purchase|order|payment)|confirm (purchase|payment|order)|"
    r"purchase|delete (my |your |this )?account|close (my |your )?account)\b",
    re.I)

# One snapshot per frame. Assigns ``data-neo-ref`` so a ref stays stable
# for the life of the element. NEVER reads an input's value — only whether
# it is empty (the secret-safety guard the tests mutation-check).
_SNAPSHOT_JS = r"""
(fi) => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none' && Number(cs.opacity) !== 0;
  };
  const all = (sel) => {
    const out = [];
    const walk = (root) => {
      root.querySelectorAll(sel).forEach((el) => out.push(el));
      root.querySelectorAll('*').forEach((el) => { if (el.shadowRoot) walk(el.shadowRoot); });
    };
    walk(document);
    return out;
  };
  let n = Number(window.__neoRefN || 0);
  const ref = (el) => {
    let r = el.getAttribute('data-neo-ref');
    if (!r) { n += 1; r = 'f' + fi + ':' + n; el.setAttribute('data-neo-ref', r); }
    return r;
  };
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
    const numeric = (el.getAttribute('inputmode') || '') === 'numeric' || t === 'tel' || t === 'number';
    if (/\b(otc|otp|totp|mfa|2fa)\b|one.?time|verification|security code|passcode|auth.?code|\bcode\b/.test(h)) {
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
  const text = ((document.body && document.body.innerText) || '').replace(/\s+/g, ' ').trim();
  const low = text.toLowerCase();
  const inputs = [];
  all('input, textarea, select').forEach((el) => {
    if (inputs.length >= 40 || el.disabled || !visible(el)) return;
    const t = typ(el);
    if (['hidden', 'submit', 'button', 'image', 'reset'].includes(t)) return;
    let kind = 'other';
    if (el.tagName === 'INPUT') {
      if (isOtp(el)) kind = 'otp';
      else if (t === 'password') kind = 'password';
      else if (isUser(el)) kind = 'user';
      else if (t === 'checkbox' || t === 'radio') kind = t;
    }
    // SECRET GUARD: a password / code / card field reports its LENGTH only;
    // its value never leaves the page. Plain fields report a short value so
    // the checking model can see e.g. an email typed twice.
    const len = String(el.value || '').length;
    const secret = kind === 'password' || kind === 'otp' || t === 'password' ||
      /^cc-|card|cvc|cvv|ssn|pin\b/.test(hay(el) + ' ' + (el.getAttribute('autocomplete') || ''));
    inputs.push({
      ref: ref(el), kind, type: el.tagName === 'INPUT' ? t : el.tagName.toLowerCase(),
      name: (el.getAttribute('name') || el.id || '').slice(0, 40),
      label: hay(el).replace(/\s+/g, ' ').trim().slice(0, 80),
      empty: len === 0,
      len, secret,
      value: secret || t === 'checkbox' || t === 'radio' ? null : String(el.value || '').slice(0, 120),
      checked: (t === 'checkbox' || t === 'radio') ? !!el.checked : null,
      readonly: !!el.readOnly,
    });
  });
  const buttons = [];
  all('button, a, [role="button"], input[type="submit"], input[type="button"], [data-value], div[role="listitem"]').forEach((el) => {
    if (buttons.length >= 60 || !visible(el)) return;
    const tx = ((el.tagName === 'INPUT' ? el.value : (el.innerText || el.textContent)) ||
                el.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim().slice(0, 80);
    if (!tx && el.tagName === 'A') return;
    buttons.push({ ref: ref(el), text: tx, tag: el.tagName.toLowerCase(),
                   id: (el.id || '').slice(0, 40),
                   submit: el.tagName === 'INPUT' ? typ(el) === 'submit'
                     : (el.tagName === 'BUTTON' && (el.getAttribute('type') || 'submit') === 'submit') });
  });
  window.__neoRefN = n;
  const errors = [];
  all('#usernameError, #passwordError, #idTD_Error, #error, [id$="Error"], [id$="error"], [role="alert"], [aria-live="assertive"], .alert-error, .error-text, .error, .form-error, .o6cuMc, .Ekjuhf').forEach((el) => {
    if (!visible(el)) return;
    const t = (el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
    if (t && t.length <= 300 && !errors.includes(t)) errors.push(t);
  });
  let captcha = /verify you are (a )?human|i'?m not a robot|complete the security check|press and hold/.test(low);
  document.querySelectorAll('iframe').forEach((f) => {
    const s = (f.getAttribute('src') || '') + ' ' + (f.getAttribute('title') || '');
    if (/recaptcha|hcaptcha|turnstile|arkoselabs|funcaptcha|captcha/i.test(s) && visible(f)) captcha = true;
  });
  const mfaRe = /(approve (the |a |your )?sign.?in request|open your authenticator app,? and enter the number|enter the number shown|check your (phone|device)|google sent a notification|tap yes on the notification|we sent a notification|waiting for approval)/i;
  const mfaHit = text.match(mfaRe);
  const chooserRe = /(use a verification code|enter a code|verification code from|authenticator app.{0,40}code|code from (my|your|the) (mobile )?(authenticator|app)|i can.?t use my microsoft authenticator|sign in another way|use a different verification option|try another way)/i;
  const chooser = buttons.some((b) => chooserRe.test(b.text));
  return {
    url: location.href, title: document.title || '',
    text: text.slice(0, 1500),
    inputs, buttons, errors,
    captcha,
    mfa_push: mfaHit ? text.slice(Math.max(0, mfaHit.index - 60), mfaHit.index + 200) : '',
    kmsi: /stay signed in\??/.test(low) || !!document.querySelector('#KmsiCheckboxField, #KmsiDescription'),
    devicecode: /enter code to allow access|enter the code displayed|devicelogin/.test(low + ' ' + location.href.toLowerCase()),
    consent: /are you trying to sign in to/.test(low),
    chooser,
  };
}
"""

# Is the element at the target's centre the target (or inside it)? A
# password-manager popup or cookie banner answers False.
_OCCLUDED_JS = r"""
(r) => {
  const el = document.querySelector('[data-neo-ref="' + r + '"]');
  if (!el) return 'gone';
  el.scrollIntoView({block: 'center', inline: 'center'});
  const b = el.getBoundingClientRect();
  const hit = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
  if (!hit) return 'clear';
  return (hit === el || el.contains(hit) || hit.contains(el)) ? 'clear' : 'covered';
}
"""

_CLEAR_JS = r"""
(r) => {
  const el = document.querySelector('[data-neo-ref="' + r + '"]');
  if (!el || el.tagName !== 'INPUT' && el.tagName !== 'TEXTAREA') return false;
  const proto = el.tagName === 'TEXTAREA' ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
  el.focus(); setter.call(el, '');
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return el.value === '';
}
"""

_CHOOSE_CODE_JS = r"""
() => {
  const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 1 && r.height > 1; };
  const PRIMARY = /(use a verification code|enter a code|verification code from|authenticator app.{0,40}code|code from (my|your|the) (mobile )?(authenticator|app))/i;
  const SECONDARY = /(i can.?t use my microsoft authenticator|sign in another way|use a different verification option|try another way)/i;
  const els = Array.from(document.querySelectorAll('[data-value="PhoneAppOTP"], button, a, [role="button"], [data-value], div.table, div[role="listitem"]')).filter(visible);
  const txt = (el) => (el.innerText || el.textContent || '').trim().slice(0, 200);
  const el = els.find((e) => e.getAttribute('data-value') === 'PhoneAppOTP')
        || els.find((e) => PRIMARY.test(txt(e))) || els.find((e) => SECONDARY.test(txt(e)));
  if (!el) return '';
  el.click();
  return txt(el).slice(0, 60);
}
"""

_DEVICE_CODE_RE = re.compile(r"\b([A-Z0-9]{8,9})\b")
_LOGIN_ONLY_RE = re.compile(r"^\s*(please\s+)?(sign|log)\s*(me\s+)?(in|on)\b", re.I)
_MORE_RE = re.compile(r"\b(then|and (then )?(open|go|click|navigate|download|find|check|read))\b", re.I)


@dataclass
class PaneHandle:
    """What the pilot may touch. Built by the pane session that owns the tab
    (``neo/web/routes/browser_session.py``) or by a test around a page."""
    get_page: Callable[[], Any]
    get_cdp: Callable[[], Any] = lambda: None
    # True while Neo holds the wheel. Checked before EVERY step.
    neo_driving: Callable[[], bool] = lambda: True
    # (kind, field) -> {"ok", "filled_username", ...} booleans only.
    # kind is "vault_fill" (field username|password|both) or "vault_otp".
    vault: Optional[Callable[[str, str], Awaitable[dict]]] = None
    has_totp: bool = False
    # Progress line for the pane UI: (stage, message).
    status: Optional[Callable[[str, str], Awaitable[None]]] = None
    # Wall with no vault entry handed to the run: host -> {"vault": cb,
    # "has_totp", "label"} for the requester's ONE usable entry for that site
    # (policy decided by the caller: own, Neo-vault, never ask-first
    # Bitwarden), or {"hint": {...}} to name an ask-first one, or None.
    vault_for_site: Optional[Callable[[str], Awaitable[Optional[dict]]]] = None
    # Navigation gate (internal hosts etc.): url -> normalized url or None.
    goto_ok: Callable[[str], Awaitable[Optional[str]]] | None = None
    # Set for a turn's run: addresses -> None, or why it may not click or type
    # there yet (neo.domain.browser_rule). Asked before every acting step.
    may_act: Callable[[list], Awaitable[Optional[dict]]] | None = None


@dataclass
class _Run:
    goal: str
    t0: float
    deadline: float
    steps: list = field(default_factory=list)
    submitted: set = field(default_factory=set)
    seen: dict = field(default_factory=dict)
    refused: int = 0
    check_ms: list = field(default_factory=list)
    macro_off: bool = False  # set once the checker hands the wheel to the model
    vault_refused: int = 0   # vault_* asks refused for want of an entry
    model_retries: int = 0   # model calls that needed a retry / the fallback

    def left(self) -> float:
        return self.deadline - time.monotonic()


def _frames(page) -> list:
    try:
        main = page.main_frame
        return [main] + [f for f in page.frames if f is not main]
    except Exception:  # noqa: BLE001
        return []


async def snapshot(page, *, main_only: bool = False) -> dict:
    """The page in one dict, merged across frames. Never an input value.

    ``main_only`` reads just the top frame (``_settle``'s cheap poll).
    Every snapshot also carries ``_main_sig``: the settle signature of
    the top frame alone, so a main-only poll compares like with like."""
    out: dict[str, Any] = {"url": "", "title": "", "text": "", "inputs": [], "buttons": [],
                           "errors": [], "captcha": False, "mfa_push": "", "kmsi": False,
                           "devicecode": False, "consent": False, "chooser": False}
    if page is None:
        return out
    frames = _frames(page)
    if main_only:
        frames = frames[:1]
    for i, fr in enumerate(frames):
        try:
            r = await fr.evaluate(_SNAPSHOT_JS, i)
        except Exception:  # noqa: BLE001 — detached / navigating frame
            continue
        if not isinstance(r, dict):
            continue
        if i == 0:
            out["_main_sig"] = _sig(r)
        if i == 0:
            out["url"], out["title"], out["text"] = r.get("url", ""), r.get("title", ""), r.get("text", "")
        elif r.get("text") and len(out["text"]) < 1500:
            out["text"] = (out["text"] + " | " + r["text"])[:1500]
        for k in ("inputs", "buttons", "errors"):
            out[k].extend(r.get(k) or [])
        for k in ("captcha", "kmsi", "devicecode", "consent", "chooser"):
            out[k] = out[k] or bool(r.get(k))
        out["mfa_push"] = out["mfa_push"] or r.get("mfa_push") or ""
    if not out["url"]:
        try:
            out["url"] = page.url
        except Exception:  # noqa: BLE001
            pass
    return out


def classify(s: dict) -> str:
    """What the page is asking for. Pure: tests hand in snapshots."""
    kinds = {i.get("kind") for i in s.get("inputs") or [] if not i.get("readonly")}
    loginish = bool(kinds & {"user", "password", "otp"}) or s.get("chooser") or s.get("kmsi")
    if s.get("captcha"):
        return "captcha"
    if s.get("errors") and loginish:
        return "error"
    if "otp" in kinds and not s.get("devicecode"):
        return "otp"
    if s.get("mfa_push") and not s.get("chooser"):
        return "mfa_push"
    if s.get("chooser"):
        return "chooser"
    if s.get("kmsi") and any(re.fullmatch(r"\s*yes\s*", b.get("text") or "", re.I)
                             or b.get("id") == "idSIButton9" for b in s.get("buttons") or []):
        return "kmsi"
    if s.get("devicecode") and ("other" in kinds or "otp" in kinds):
        return "devicecode"
    if s.get("consent"):
        return "consent"
    if "password" in kinds:
        users = [i for i in s["inputs"] if i.get("kind") == "user" and not i.get("readonly")]
        return "user_pass" if users else "password"
    if "user" in kinds:
        return "user"
    return "unknown"


def _login_only(goal: str) -> bool:
    g = (goal or "").strip()
    return not g or (bool(_LOGIN_ONLY_RE.search(g)) and not _MORE_RE.search(g))


def _ref_frame(page, ref: str):
    try:
        idx = int(str(ref).split(":", 1)[0].lstrip("f"))
    except ValueError:
        idx = 0
    frames = _frames(page)
    return frames[idx] if 0 <= idx < len(frames) else (frames[0] if frames else None)


def _button(s: dict, ref: str) -> dict | None:
    return next((b for b in s.get("buttons") or [] if b.get("ref") == ref), None)


def _input(s: dict, ref: str) -> dict | None:
    return next((i for i in s.get("inputs") or [] if i.get("ref") == ref), None)


async def _press_escape(page) -> None:
    try:
        await page.keyboard.press("Escape")
    except Exception:  # noqa: BLE001
        pass


async def safe_click(page, s: dict, ref: str) -> tuple[bool, str]:
    """Click ``ref`` unless it is a forbidden button. Clears an overlay with
    Escape first (and once more after a timeout), then falls back to a DOM
    click. Returns (ok, note)."""
    b = _button(s, ref)
    label = (b or {}).get("text") or ""
    if b is not None and FORBIDDEN_RE.search(label):
        return False, "forbidden"
    fr = _ref_frame(page, ref)
    if fr is None:
        return False, "no_frame"
    sel = f'[data-neo-ref="{ref}"]'
    try:
        state = await fr.evaluate(_OCCLUDED_JS, ref)
    except Exception:  # noqa: BLE001
        state = "clear"
    if state == "gone":
        return False, "gone"
    note = ""
    if state == "covered":
        await _press_escape(page)
        note = "escape"
    for attempt in range(2):
        try:
            await fr.locator(sel).first.click(timeout=2500)
            return True, note
        except Exception:  # noqa: BLE001 — overlay / animation
            await _press_escape(page)
            note = "escape"
    try:
        ok = await fr.evaluate(
            "(r) => { const el = document.querySelector('[data-neo-ref=\"' + r + '\"]');"
            " if (!el) return false; el.click(); return true; }", ref)
        return bool(ok), (note + "+dom_click").strip("+")
    except Exception:  # noqa: BLE001 — navigated away mid-click
        return True, note


async def clear_field(page, ref: str) -> bool:
    fr = _ref_frame(page, ref)
    if fr is None:
        return False
    try:
        return bool(await fr.evaluate(_CLEAR_JS, ref))
    except Exception:  # noqa: BLE001
        return False


async def type_text(page, ref: str, text: str, held=None) -> bool:
    """``held``: opened around typing that goes wherever the focus is.
    CLEAR, then type. Playwright ``fill`` replaces the value outright —
    the fix for the pane's old append-only ``type``."""
    fr = _ref_frame(page, ref)
    if fr is None:
        return False
    try:
        await fr.locator(f'[data-neo-ref="{ref}"]').first.fill(str(text), timeout=4000)
        return True
    except Exception:  # noqa: BLE001
        if not await clear_field(page, ref):
            return False
        try:
            async with (held() if held else contextlib.nullcontext()):
                await page.keyboard.insert_text(str(text))
            return True
        except _NoYes:
            raise
        except Exception:  # noqa: BLE001
            return False


def _primary_button(s: dict, words: tuple[str, ...]) -> str | None:
    rx = re.compile(r"^\s*(" + "|".join(words) + r")\s*$", re.I)
    for b in s.get("buttons") or []:
        if b.get("id") == "idSIButton9" or rx.match(b.get("text") or ""):
            if not FORBIDDEN_RE.search(b.get("text") or ""):
                return b["ref"]
    for b in s.get("buttons") or []:
        if b.get("submit") and not FORBIDDEN_RE.search(b.get("text") or ""):
            return b["ref"]
    return None


async def _submit_in(page, kind: str) -> bool:
    """Enter in the field the vault fill just marked (``data-neo-filled``)."""
    for fr in _frames(page):
        try:
            loc = fr.locator(f'[data-neo-filled="{kind}"]')
            if await loc.count() == 0:
                continue
            await loc.first.press("Enter", timeout=3000)
            return True
        except Exception:  # noqa: BLE001 — navigated mid-press is success
            return True
    return False


_SETTLE_POLL = 0.5  # seconds between _settle's main-frame polls


def _sig(s: dict) -> tuple:
    return (s.get("url"), classify(s), tuple(sorted(i["ref"] for i in s.get("inputs") or [])),
            tuple(s.get("errors") or []))


async def _settle(get_page, before: dict, run: _Run, timeout: float = 12.0) -> dict:
    """Wait until the page moves on from ``before`` (or shows an error)."""
    # Polling every frame every 0.25s ran on the web app's event
    # loop and helped stall prod. The wait polls the TOP frame only, every
    # _SETTLE_POLL seconds; the all-frame snapshot is taken once, after it.
    sig0 = before.get("_main_sig") or _sig(before)
    end = time.monotonic() + max(0.5, min(timeout, run.left()))
    await asyncio.sleep(0.15)
    while time.monotonic() < end:
        m = await snapshot(get_page(), main_only=True)
        if m.get("_main_sig", _sig(m)) != sig0 or m.get("errors") or m.get("captcha"):
            s = await snapshot(get_page())
            # Let a just-navigated page render its fields.
            if classify(s) == "unknown":
                await asyncio.sleep(0.4)
                s2 = await snapshot(get_page())
                if classify(s2) != "unknown" or s2.get("url") != s.get("url"):
                    s = s2
            return s
        await asyncio.sleep(_SETTLE_POLL)
    return await snapshot(get_page()) if get_page() is not None else before


# --------------------------------------------------- sign-in walls (no model)
#
# Google's "Verify it's you" password
# challenge stopped a background run with "The pilot model is unavailable",
# and the turn told Avery, in prose, to "type your password into the pane".
# A wall is now named from the URL / page ALONE — so it is named even when
# the model is down — and carried as ``wall`` next to the (still string)
# ``needs_human``: {"kind": password|2fa|captcha|sso|sign_in, "site": host,
# "ask": "<the ONE step needed>", "url": ...}.

WALL_KINDS = ("password", "2fa", "captcha", "sso", "sign_in")

# accounts.google.com/v3/signin/challenge/pwd, /signin/v2/challenge/totp, ...
_GOOGLE_CHALLENGE_RE = re.compile(r"/signin/(?:v\d+/)?challenge/([a-z]+)", re.I)
_GOOGLE_2FA = {"totp", "ipp", "ootp", "az", "dp", "sk", "bc", "iap", "ipe", "kpp", "pk",
               "selection", "skotp", "sq", "ap"}
_GOOGLE_SIGNIN_RE = re.compile(r"/(?:v\d+/)?(?:signin|servicelogin|accountchooser|"
                               r"interactivelogin)", re.I)
# Identity providers: their whole host IS the wall.
_SSO_HOSTS = ("login.microsoftonline.com", "login.microsoft.com", "login.live.com",
              "login.windows.net", "account.live.com", "sts.windows.net")
_SSO_SUFFIXES = (".okta.com", ".oktapreview.com", ".onelogin.com", ".auth0.com",
                 ".duosecurity.com", ".pingone.com", ".jumpcloud.com")
_LOGIN_PATH_RE = re.compile(
    r"/(?:log-?in|sign-?in|signon|sso|saml2?|oauth2?/authorize|authorize|auth/realms|"
    r"session/new|users/sign_in|account/login|challenge|verify|mfa|2fa|two-factor)\b", re.I)
_SSO_PATH_RE = re.compile(r"/(?:saml2?|sso|oauth2?/authorize|authorize|auth/realms)\b", re.I)


def _host(url: str) -> str:
    from urllib.parse import urlsplit
    try:
        return (urlsplit(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def _ask(kind: str, site: str, page_words: str = "") -> str:
    site = site or "the site"
    if kind == "password":
        return f"Enter your password for {site} in the live browser."
    if kind == "2fa":
        if page_words:
            return f"{site} is asking: {page_words.strip()[:160]}"
        return f"Approve the sign-in or enter the verification code for {site} in the live browser."
    if kind == "captcha":
        return f"Solve the CAPTCHA on {site} in the live browser."
    if kind == "sso":
        return f"Finish signing in at {site} in the live browser."
    return f"Sign in to {site} in the live browser."


def wall_from_url(url: str) -> Optional[dict]:
    """The wall a URL alone proves, else None. Pure and cheap — the auto-resume
    watcher calls it every few seconds."""
    host = _host(url)
    if not host:
        return None
    from urllib.parse import urlsplit
    try:
        path = urlsplit(str(url)).path or "/"
    except ValueError:
        path = "/"
    kind: Optional[str] = None
    if host == "accounts.google.com":
        m = _GOOGLE_CHALLENGE_RE.search(path)
        if m:
            c = m.group(1).lower()
            kind = ("password" if c == "pwd" else "captcha" if c == "recaptcha"
                    else "2fa" if c in _GOOGLE_2FA else "sign_in")
        elif _GOOGLE_SIGNIN_RE.search(path):
            kind = "sign_in"
    elif host in _SSO_HOSTS or host.endswith(_SSO_SUFFIXES):
        kind = "sso"
    elif _SSO_PATH_RE.search(path):
        kind = "sso"
    elif _LOGIN_PATH_RE.search(path):
        kind = "sign_in"
    if kind is None:
        return None
    return {"kind": kind, "site": host, "ask": _ask(kind, host), "url": str(url)[:300]}


def detect_wall(s: Optional[dict]) -> Optional[dict]:
    """The sign-in / verify wall this snapshot shows, WITHOUT a model, else
    None. The URL names the wall (Google challenge type, an identity
    provider's host); the page's own fields refine it (a password box on an
    SSO host is a password wall) or name it where the URL can't (a CAPTCHA
    or a code box anywhere; a login form on a login-looking path)."""
    if not isinstance(s, dict):
        return None
    url = str(s.get("url") or "")
    host = _host(url)
    by_url = wall_from_url(url)
    state = classify(s)
    page_kind: Optional[str] = {
        "captcha": "captcha", "otp": "2fa", "mfa_push": "2fa", "chooser": "2fa",
        "devicecode": "2fa", "password": "password", "user_pass": "password",
    }.get(state)
    if state == "user" and by_url is not None:
        page_kind = "sign_in"
    if state == "error" and by_url is not None:
        page_kind = by_url["kind"]
    if by_url is None and page_kind is None:
        return None
    if by_url is not None and by_url["kind"] in ("password", "2fa", "captcha"):
        kind = by_url["kind"]  # the URL is exact (Google says which challenge)
        if page_kind == "captcha":
            kind = "captcha"
    else:
        kind = page_kind or by_url["kind"]  # type: ignore[index]
    words = ""
    if kind == "2fa" and s.get("mfa_push"):
        words = str(s["mfa_push"])
    ask = _ask(kind, host, words)
    if state == "error" and s.get("errors"):
        ask = f"{host or 'The site'} says: {str(s['errors'][0])[:160]}"
    return {"kind": kind, "site": host, "ask": ask, "url": url[:300]}


def _need(run: _Run, reason: str, s: dict | None = None) -> dict:
    out = {"ok": False, "needs_human": reason, "summary": reason,
           "final_url": (s or {}).get("url", "")}
    # The human's wheel / no pane are not walls: nothing to watch or vault.
    wall = detect_wall(s) if s and reason not in ("human_driving", "not_ready") else None
    if wall is not None:
        out["wall"] = wall
    return out


def _wall_result(run: _Run, wall: dict, s: dict | None = None) -> dict:
    """A human wall: ``needs_human`` stays a STRING (every caller formats it)
    and is the ONE step asked; ``wall`` carries the structured form."""
    return {"ok": False, "needs_human": wall["ask"], "summary": wall["ask"],
            "wall": wall, "final_url": (s or {}).get("url", "") or wall.get("url", "")}


MODEL_DOWN = "pilot_model_unavailable"


def _model_down(run: _Run, why: str, s: dict | None = None) -> dict:
    """The pilot's model did not answer after every retry and the fallback.
    That is NOT a human wall: ``needs_human`` is None and the
    summary says Neo retries — unless the page itself is a wall, which is
    named without the model and still needs the human."""
    wall = detect_wall(s) if s else None
    if wall is not None:
        out = _wall_result(run, wall, s)
        out["model_unavailable"] = True
        return out
    return {"ok": False, "error": MODEL_DOWN, "needs_human": None,
            "summary": (f"The pilot's model didn't answer ({why}) after "
                        f"{len(model_chain())} tries incl. the fallback model. "
                        "Nothing on the page needs you; Neo will retry."),
            "final_url": (s or {}).get("url", "")}


async def _step(run: _Run, handle: PaneHandle, stage: str, msg: str) -> None:
    run.steps.append({"n": len(run.steps) + 1, "stage": stage,
                      "t": round(time.monotonic() - run.t0, 3)})
    log.info("pane_pilot step %d: %s", len(run.steps), stage)  # stage names only
    if handle.status is not None:
        try:
            await handle.status(stage, f"Step {len(run.steps)}: {msg}")
        except Exception:  # noqa: BLE001
            pass


_FILL_EXPECT = {
    "username": "The username/email field now holds the vault username exactly ONCE "
                "(no duplicated text, nothing appended). Next the macro presses Enter / Next.",
    "password": "The password field is filled (shown as its length). Next the macro "
                "presses Enter / Sign in.",
    "both": "The username field holds the vault username exactly ONCE and the password "
            "field is filled. Next the macro presses Sign in.",
}


class _NoYes(Exception):
    """The turn may not click or type on this page yet. ``args[0]``: what to say."""


async def _allowed(handle: PaneHandle) -> None:
    """Raises ``_NoYes`` unless the person let this turn act where the page is NOW."""
    if handle.may_act is None:
        return
    from neo.domain.browser_rule import page_urls
    no = await handle.may_act(await page_urls(handle.get_page(), handle.get_cdp()))
    if no:
        raise _NoYes(no)


@contextlib.asynccontextmanager
async def _held(handle: PaneHandle):
    """``_allowed``, and the page stays where it is until the key is pressed."""
    from neo.domain.browser_rule import PageMoving, held_still
    try:
        page = handle.get_page()
        turn = handle.may_act is not None
        cdp = handle.get_cdp() or (turn and await page.context.new_cdp_session(page))
        async with held_still(page, cdp, turn):
            await _allowed(handle)
            yield
    except PageMoving as e:
        raise _NoYes({"ok": False, "error": "page_moving", "msg": str(e)}) from None


async def _allowed_click(handle: PaneHandle, s: dict, ref: str) -> tuple[bool, str]:
    await _allowed(handle)
    return await safe_click(handle.get_page(), s, ref)


async def _allowed_submit(handle: PaneHandle, kind: str) -> bool:
    await _allowed(handle)
    return await _submit_in(handle.get_page(), kind)


async def _macro(run: _Run, handle: PaneHandle, vault_entry: bool,
                 judge: Judge) -> tuple[str, dict, dict | None]:
    """The login macro: it TYPES, the model CONFIRMS every step (``_check``).
    Returns (state, snapshot, final_or_None). A final dict ends the run;
    state "unknown" hands over to the model; a wrong/unknown verdict raises
    ``_Handoff``."""
    page = handle.get_page()
    s = await snapshot(page)
    otp_tries = 0
    while run.left() > 0:
        if not handle.neo_driving():
            return "human", s, _need(run, "human_driving", s)
        state = classify(s)
        run.seen[state] = run.seen.get(state, 0) + 1
        if state not in ("unknown",) and run.seen[state] > 3:
            return state, s, _need(run, f"Stuck on the {state.replace('_', ' ')} step.", s)
        page = handle.get_page()
        if state == "captcha":
            return state, s, _need(run, "CAPTCHA on the page. Solve it, then ask Neo again.", s)
        if state == "error":
            return state, s, _need(run, s["errors"][0], s)
        if state == "mfa_push":
            return state, s, _need(run, s["mfa_push"].strip(), s)
        if state in ("user", "user_pass", "password", "otp") and not (vault_entry and handle.vault):
            return state, s, None  # a sign-in form, but nothing to fill it from
        if state in ("user", "user_pass", "password"):
            await _allowed(handle)
            want = {"user": "username", "password": "password", "user_pass": "both"}[state]
            for i in s["inputs"]:
                if (want in ("username", "both") and i["kind"] == "user") or \
                        (want in ("password", "both") and i["kind"] == "password"):
                    await clear_field(page, i["ref"])
            await _step(run, handle, "username" if state == "user" else "password",
                        "username" if state == "user" else "password")
            res = await handle.vault("vault_fill", want)
            if not res.get("ok"):
                return state, s, _need(run, f"Couldn't fill the {want} field here.", s)
            kind = "username" if state == "user" else "password"
            stop = await _check(run, handle, _FILL_EXPECT[want], await snapshot(page), judge)
            if stop is not None:
                return state, s, stop
            run.submitted.add(kind)
            await _allowed_submit(handle, kind)
            s2 = await _settle(handle.get_page, s, run, timeout=4.0)
            if _sig(s2) == _sig(s):
                ref = _primary_button(s2, ("next", "sign in", "log in", "login", "continue",
                                           "submit", "verify"))
                if ref:
                    await _allowed_click(handle, s2, ref)
                s2 = await _settle(handle.get_page, s2, run)
            s = s2
            continue
        if state == "otp":
            if not handle.has_totp:
                return state, s, _need(run, "This page wants a verification code and the "
                                            "vault entry has no authenticator.", s)
            otp_tries += 1
            if otp_tries > 2:
                return state, s, _need(run, "The site didn't accept the code.", s)
            await _allowed(handle)
            for i in s["inputs"]:
                if i["kind"] == "otp":
                    await clear_field(page, i["ref"])
            await _step(run, handle, "otp", "authenticator code")
            res = await handle.vault("vault_otp", "")
            if not res.get("ok"):
                return state, s, _need(run, "Couldn't find the code box. Type the code on the page.", s)
            stop = await _check(run, handle, "The verification-code box is filled (shown as "
                                "its length, normally 6). Next the macro submits it.",
                                await snapshot(page), judge)
            if stop is not None:
                return state, s, stop
            run.submitted.add("otp")
            await _allowed_submit(handle, "otp")
            s2 = await _settle(handle.get_page, s, run, timeout=4.0)
            if _sig(s2) == _sig(s):
                ref = _primary_button(s2, ("verify", "next", "sign in", "submit", "continue"))
                if ref:
                    await _allowed_click(handle, s2, ref)
                s2 = await _settle(handle.get_page, s2, run)
            s = s2
            continue
        if state == "chooser":
            await _step(run, handle, "chooser", "choosing the verification-code option")
            picked = ""
            await _allowed(handle)
            for fr in _frames(page):
                try:
                    picked = await fr.evaluate(_CHOOSE_CODE_JS)
                except Exception:  # noqa: BLE001
                    continue
                if picked:
                    break
            if not picked:
                return state, s, _need(run, "Pick a sign-in method on the page.", s)
            s = await _settle(handle.get_page, s, run)
            stop = await _check(run, handle, f"Picked the sign-in method {picked!r}; the page "
                                "should now ask for a verification code.", s, judge)
            if stop is not None:
                return state, s, stop
            continue
        if state in ("kmsi", "consent"):
            await _step(run, handle, state, "stay signed in" if state == "kmsi" else "continue")
            ref = _primary_button(s, ("yes",) if state == "kmsi" else ("continue",))
            if not ref:
                return state, s, None
            ok, _note = await _allowed_click(handle, s, ref)
            if not ok:
                return state, s, _need(run, f"Couldn't press the {state} button.", s)
            s = await _settle(handle.get_page, s, run)
            stop = await _check(run, handle, (
                "Pressed Yes on 'Stay signed in?'; the page should move on to the signed-in site."
                if state == "kmsi" else "Pressed Continue on the consent prompt; the page should "
                "move on."), s, judge)
            if stop is not None:
                return state, s, stop
            continue
        if state == "devicecode":
            m = _DEVICE_CODE_RE.search(run.goal or "")
            box = next((i for i in s["inputs"] if i["kind"] in ("other", "otp")), None)
            if not m or not box:
                return state, s, _need(run, "Enter the device code on the page.", s)
            await _step(run, handle, "devicecode", "device code")
            await _allowed(handle)
            await type_text(page, box["ref"], m.group(1))
            run.submitted.add("devicecode")
            ref = _primary_button(s, ("next", "continue", "submit"))
            if ref:
                await _allowed_click(handle, s, ref)
            s = await _settle(handle.get_page, s, run)
            stop = await _check(run, handle, f"Entered device code {m.group(1)} and pressed "
                                "Next; the page should accept it and move on.", s, judge)
            if stop is not None:
                return state, s, stop
            continue
        return "unknown", s, None
    return "timeout", s, _need(run, "Ran out of time.", s)


# ---------------------------------------------------------------- the model

SYSTEM = (
    "You drive ONE browser tab toward the user's goal, one tool call per "
    "message. You see a compact page summary with element refs (f0:12). "
    "Prefer the fewest steps. Use vault_fill / vault_otp for any credential "
    "(you never see or type secrets). Never click pay/buy/place-order/"
    "delete-account buttons. Call done(summary) as soon as the goal is met; "
    "call need_human(reason) for a CAPTCHA, an approval prompt, an error you "
    "cannot fix, or anything that needs the user's decision. Once a field "
    "shows the right value, move on: press the page's own Next / Sign in / "
    "Verify button, or call resume to hand a fixed sign-in back to the fast "
    "macro. Never repeat an action that already worked; use read only when "
    "the summary lacks what you need."
)

TOOLS: list[dict] = [
    {"name": "goto", "description": "Open a URL.",
     "input_schema": {"type": "object", "properties": {"url": {"type": "string"}}, "required": ["url"]}},
    {"name": "click", "description": "Click an element by ref.",
     "input_schema": {"type": "object", "properties": {"ref": {"type": "string"}}, "required": ["ref"]}},
    {"name": "type", "description": "Clear the input, then type plain (non-secret) text.",
     "input_schema": {"type": "object", "properties": {"ref": {"type": "string"}, "text": {"type": "string"},
                                                       "enter": {"type": "boolean"}},
                      "required": ["ref", "text"]}},
    {"name": "key", "description": "Press a key (Enter, Escape, Tab...).",
     "input_schema": {"type": "object", "properties": {"key": {"type": "string"}}, "required": ["key"]}},
    {"name": "wait", "description": "Wait up to 3000 ms for the page.",
     "input_schema": {"type": "object", "properties": {"ms": {"type": "integer"}}}},
    {"name": "read", "description": "Get more page text (up to 6000 chars).",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "vault_fill", "description": "Fill the selected vault login, server-side.",
     "input_schema": {"type": "object", "properties": {"field": {"type": "string",
                      "enum": ["username", "password", "both"]}}, "required": ["field"]}},
    {"name": "vault_otp", "description": "Fill the vault entry's current authenticator code.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "resume", "description": "The flagged problem is fixed and the page is an "
     "ordinary sign-in step again: hand the wheel back to the fast login macro.",
     "input_schema": {"type": "object", "properties": {}}},
    {"name": "done", "description": "The goal is met.",
     "input_schema": {"type": "object", "properties": {"summary": {"type": "string"}}, "required": ["summary"]}},
    {"name": "need_human", "description": "Stop and hand back to the user.",
     "input_schema": {"type": "object", "properties": {"reason": {"type": "string"}}, "required": ["reason"]}},
]

_MACRO_STATES = {"user", "user_pass", "password", "otp", "chooser", "kmsi", "consent",
                 "error", "captcha", "mfa_push"}

Llm = Callable[[str, str], Awaitable[Optional[tuple[str, dict]]]]


def model() -> str:
    """The Settings > Models route for purpose ``pane_pilot``, else
    ``NEO_PANE_PILOT_MODEL``, else ``intelligence.PANE_PILOT_MODEL`` (Haiku
    5.5). An EXTERNAL routed id is skipped: the pilot needs Anthropic tool use."""
    from neo.core import intelligence
    from neo.core.config import setting

    routed = intelligence._routed(PURPOSE)
    if routed and not intelligence._is_external(routed):
        return routed
    return setting("PANE_PILOT_MODEL", "").strip() or intelligence.PANE_PILOT_MODEL


# Model outage is not a human wall: each model call is tried
# MODEL_TRIES times on the routed model with backoff, then once on the
# fallback (``NEO_PANE_PILOT_FALLBACK_MODEL``, else
# ``intelligence.PANE_PILOT_FALLBACK_MODEL``).
MODEL_TRIES = 3
RETRY_BACKOFF = (0.5, 1.5, 3.0)   # seconds before attempt 2, 3, 4...
FALLBACK_MODEL = None   # tests may pin one; None = the engine's constant


def fallback_model() -> Optional[str]:
    from neo.core.config import setting
    from neo.core import intelligence
    fb = ((setting("PANE_PILOT_FALLBACK_MODEL", "") or "").strip()
          or FALLBACK_MODEL or intelligence.PANE_PILOT_FALLBACK_MODEL)
    try:
        if intelligence._is_external(fb):
            return None
    except Exception:  # noqa: BLE001
        pass
    return fb


def model_chain() -> list[str]:
    """Which model each attempt uses: the primary MODEL_TRIES times, then the
    fallback (when it differs)."""
    try:
        primary = model()
    except Exception:  # noqa: BLE001
        from neo.core import intelligence
        primary = intelligence.PANE_PILOT_MODEL
    chain = [primary] * MODEL_TRIES
    fb = fallback_model()
    if fb and fb != primary:
        chain.append(fb)
    return chain



async def _call_model(run: "_Run", fn: Callable[..., Awaitable[Any]], system: str,
                      user: str, timeout: float, ok: Callable[[Any], bool]
                      ) -> tuple[Any, str]:
    """Call ``fn`` until ``ok(answer)``: MODEL_TRIES on the routed model with
    backoff, then the fallback model. ``fn`` that takes ``attempt`` is told
    which try this is (the default closures pick the model from it); a test
    stand-in without it is simply called again. Returns (answer|None, why)."""
    chain = model_chain()
    why = "no answer"
    for i in range(len(chain)):
        if i:
            if run.left() <= 1.0:
                break
            delay = RETRY_BACKOFF[min(i - 1, len(RETRY_BACKOFF) - 1)]
            await asyncio.sleep(max(0.0, min(delay, run.left() - 1.0)))
        kw = {"attempt": i} if _takes(fn, "attempt") else {}
        try:
            v = await asyncio.wait_for(fn(system, user, **kw),
                                       timeout=max(0.5, min(timeout, max(run.left(), 0.5))))
            why = "no answer"
        except asyncio.TimeoutError:
            v, why = None, "timed out"
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            v, why = None, type(e).__name__
        if ok(v):
            if i:
                run.model_retries += i
            return v, why
        log.info("pane_pilot model attempt %d/%d failed: %s", i + 1, len(chain), why)
    run.model_retries += len(chain)
    return None, why


_VAULT_TOOLS = ("vault_fill", "vault_otp")


def tools_for(vault_entry: bool) -> list[dict]:
    """The tools the model is OFFERED: no vault entry handed to this run, no
    vault tools at all (a run with no entry still had
    the model call vault_fill 3x on a Teams login)."""
    return TOOLS if vault_entry else [t for t in TOOLS if t["name"] not in _VAULT_TOOLS]


async def _anthropic_llm(system: str, user: str, *, tools: list[dict] | None = None,
                         requester: Optional[str] = None, model_id: Optional[str] = None,
                         ) -> Optional[tuple[str, dict]]:
    """One stateless tool-choice request; spend goes in the ledger."""
    from neo.core import intelligence

    return await intelligence.acall_tool(
        user, purpose=PURPOSE, system=system, tools=tools or TOOLS, model=model_id or model(),
        # Forced choice is a 400 on the Sonnet 5.5 fallback: acall_tool downgrades
        # it to auto + an "answer only with a tool" instruction per model, and a
        # reply with no tool call comes back None (the chain retries / falls on).
        tool_choice={"type": "any", "disable_parallel_tool_use": True},
        max_tokens=300, timeout=20.0,
        # FOR the person whose pane the pilot is driving.
        requester=requester)


def _field_line(i: dict) -> str:
    """One input as the model sees it. A secret field (password / code /
    card) is ALWAYS "<filled n chars>" — whatever the snapshot carried."""
    n = int(i.get("len") or 0)
    if i.get("secret") or i.get("kind") in ("password", "otp") or i.get("type") == "password":
        shown = f"<filled {n} chars>" if n else "(empty)"
    elif i.get("checked") is not None:
        shown = "checked" if i.get("checked") else "unchecked"
    else:
        v = i.get("value")
        shown = json.dumps(str(v)) if v else ("(empty)" if not n else f"<{n} chars>")
    return (f"  {i['ref']} {i['kind']}/{i['type']} "
            f"{(i.get('label') or i.get('name') or '')[:60]!r} = {shown}")


def page_brief(s: dict) -> str:
    """The compact page summary the model sees. Built ONLY from the
    snapshot; secret fields appear as their length (``_field_line``)."""
    lines = [f"URL: {s.get('url', '')}", f"TITLE: {s.get('title', '')}"]
    if s.get("errors"):
        lines.append("ERRORS: " + " | ".join(s["errors"][:3]))
    lines.append("INPUTS:")
    for i in (s.get("inputs") or [])[:25]:
        lines.append(_field_line(i))
    lines.append("CONTROLS:")
    for b in (s.get("buttons") or [])[:40]:
        if b.get("text"):
            lines.append(f"  {b['ref']} {b['tag']} {b['text']!r}")
    lines.append("TEXT: " + (s.get("text") or "")[:900])
    return "\n".join(lines)


# ------------------------------------------------------- the step checker

CHECK_SYSTEM = (
    "You check ONE browser step that a deterministic login macro just took. "
    "You get the macro's stated expectation and the page AFTER the step "
    "(secret fields show only their length). Answer with the verdict tool: "
    "ok = the page matches the expectation and it is safe to continue; "
    "wrong = something is off (e.g. a field holds the email twice or stray "
    "text, the wrong field was filled, an unexpected page or error); "
    "unknown = you cannot tell. On wrong, put the single fixing tool call in "
    "`next`: vault_fill {field: username|password|both} (clears the field, "
    "then fills from the vault), vault_otp {}, click {ref}, type {ref, text} "
    "(clears first, never for secrets), key {key}. Be brief."
)

VERDICT_TOOL = {
    "name": "verdict",
    "description": "Your verdict on the step.",
    "input_schema": {
        "type": "object",
        "properties": {
            "verdict": {"type": "string", "enum": ["ok", "wrong", "unknown"]},
            "reason": {"type": "string"},
            "next": {"type": "object", "description": "Optional fixing call: {tool, args}, "
                     "e.g. {\"tool\": \"vault_fill\", \"args\": {\"field\": \"username\"}}.",
                     "properties": {"tool": {"type": "string"}, "args": {"type": "object"}}},
        },
        "required": ["verdict", "reason"],
    },
}

Judge = Callable[[str, str], Awaitable[Optional[dict]]]


def judge_timeout() -> float:
    from neo.core.config import setting
    try:
        return max(1.0, float(setting("PANE_PILOT_CHECK_TIMEOUT", "") or 8.0))
    except ValueError:
        return 8.0


async def _anthropic_judge(system: str, user: str, *, requester: Optional[str] = None,
                           model_id: Optional[str] = None) -> Optional[dict]:
    """One stateless forced-tool request -> {verdict, reason, next?}."""
    from neo.core import intelligence

    out = await intelligence.acall_tool(
        user, purpose=PURPOSE, system=system, tools=[VERDICT_TOOL], model=model_id or model(),
        # Downgraded to auto on models that reject forced choice (see above);
        # no verdict call -> None -> the check reports it could not run.
        tool_choice={"type": "tool", "name": "verdict"},
        max_tokens=200, timeout=judge_timeout(),
        # FOR the person whose pane the pilot is driving.
        requester=requester)
    return out[1] if out else None


def _takes(fn: Any, name: str) -> bool:
    """Does ``fn`` accept keyword ``name``? (2-arg test stand-ins don't.)"""
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


class _Handoff(Exception):
    """The checker said wrong/unknown: the model takes the wheel."""

    def __init__(self, s: dict, note: str, nxt: Optional[dict]):
        super().__init__(note)
        self.s, self.note, self.next = s, note, nxt


async def _check(run: "_Run", handle: PaneHandle, expect: str, s: dict,
                 judge: Judge) -> Optional[dict]:
    """Ask the model whether the step just taken did what ``expect`` says.
    Returns a final dict (stop: the check could not run) or None (ok);
    raises ``_Handoff`` on wrong/unknown. Latency lands on the last step."""
    user = f"GOAL: {run.goal}\nMACRO EXPECTATION: {expect}\n\nPAGE AFTER THE STEP:\n{page_brief(s)}"
    t = time.monotonic()
    v, why = await _call_model(
        run, judge, CHECK_SYSTEM, user, judge_timeout(),
        lambda v: isinstance(v, dict) and v.get("verdict") in ("ok", "wrong", "unknown"))
    ms = int((time.monotonic() - t) * 1000)
    run.check_ms.append(ms)
    if run.steps:
        run.steps[-1]["check_ms"] = ms
    if not isinstance(v, dict) or v.get("verdict") not in ("ok", "wrong", "unknown"):
        # Stopped rather than continue blind — but a model outage is not a
        # human wall: no needs_human unless the PAGE is a wall.
        return _model_down(run, f"step checker {why}", s)
    if run.steps:
        run.steps[-1]["verdict"] = v["verdict"]
    if v["verdict"] == "ok":
        return None
    nxt = v.get("next") if isinstance(v.get("next"), dict) else None
    raise _Handoff(s, f"checker flagged: {str(v.get('reason') or v['verdict'])[:140]}", nxt)


_MODEL_TOOLS = {t["name"] for t in TOOLS}


async def _model_loop(run: _Run, handle: PaneHandle, s: dict, max_steps: int,
                      vault_entry: bool, llm: Llm, judge: Judge,
                      did: list[str] | None = None, first: Optional[dict] = None) -> dict:
    did = list(did or [])
    extra = ""
    pending: Optional[tuple[str, dict]] = None
    last_key: tuple | None = None
    repeats = 0
    if isinstance(first, dict) and first.get("tool") in _MODEL_TOOLS:
        pending = (str(first["tool"]), dict(first.get("args") or {}))
    for _ in range(max_steps):
        if run.left() <= 0:
            return _need(run, "Ran out of time.", s)
        if not handle.neo_driving():
            return _need(run, "human_driving", s)
        user = (f"GOAL: {run.goal}\n"
                f"VAULT ENTRY SELECTED: {'yes' + (' (has authenticator)' if handle.has_totp else '') if vault_entry else 'no (no vault tools; call need_human for any credential)'}\n"
                f"DONE SO FAR: {'; '.join(did[-12:]) or 'nothing'}\n\n{page_brief(s)}{extra}")
        extra = ""
        t = time.monotonic()
        fixing = pending is not None
        if pending is not None:
            # The checker already named the fix — no second round trip.
            pick, pending = pending, None
        else:
            # timeout / transport: retried, then the fallback model; never guess
            pick, why = await _call_model(
                run, llm, SYSTEM, user, judge_timeout() + 4,
                lambda v: isinstance(v, tuple) and len(v) == 2 and isinstance(v[1], dict))
        think_ms = int((time.monotonic() - t) * 1000)
        run.check_ms.append(think_ms)
        if pick is None:
            # This used to be needs_human ("The pilot model is
            # unavailable"), and the turn asked the human to act on a model
            # outage. It is error=pilot_model_unavailable, needs_human None.
            return _model_down(run, f"pilot model {why}", s)
        name, args = pick
        page = handle.get_page()
        if name in _VAULT_TOOLS and not (vault_entry and handle.vault):
            # Refused BEFORE it is a step: this run was handed no vault entry,
            # so nothing is filled from any entry, ever.
            await _step(run, handle, f"refused:{name}", "no vault entry for this run")
            run.steps[-1]["think_ms"] = think_ms
            run.vault_refused += 1
            if run.vault_refused >= 2:
                return _need(run, "This page needs a sign-in, and no vault login was "
                             "picked for this run.", s)
            did.append(f"{name} -> REFUSED: no vault entry was given to this run; "
                       "call need_human for credentials")
            continue
        key = (name, json.dumps(args, sort_keys=True, default=str), _sig(s))
        if key == last_key:
            repeats += 1
            if repeats >= 2:
                return _need(run, "The pilot kept repeating one step; finish on the page.", s)
            did.append(f"{name}: SAME as last step, page unchanged; pick a different action")
            last_key = key
            continue
        last_key, repeats = key, 0
        await _step(run, handle, f"model:{name}", name)
        run.steps[-1]["think_ms"] = think_ms
        if name == "done":
            return {"ok": True, "needs_human": None, "summary": str(args.get("summary") or "Done.")[:400],
                    "final_url": s.get("url", "")}
        if name == "need_human":
            return _need(run, str(args.get("reason") or "Needs you.")[:400], s)
        if name == "resume":
            if vault_entry and handle.vault and classify(s) in _MACRO_STATES:
                run.macro_off = False
                try:
                    _state, s, final = await _macro(run, handle, vault_entry, judge)
                except _Handoff as h:
                    run.macro_off = True
                    s = h.s
                    did.append(f"resumed macro, then {h.note}")
                    if isinstance(h.next, dict) and h.next.get("tool") in _MODEL_TOOLS:
                        pending = (str(h.next["tool"]), dict(h.next.get("args") or {}))
                    continue
                if final is not None:
                    return final
                if run.submitted and _login_only(run.goal):
                    await _step(run, handle, "landed", "checking the signed-in page")
                    try:
                        return await _check(run, handle, "The sign-in finished: the page has left "
                                             "the login form and shows no error.", s, judge) or {
                            "ok": True, "needs_human": None, "summary": "Signed in.",
                            "final_url": s.get("url", "")}
                    except _Handoff as h:
                        run.macro_off, s = True, h.s
                        did.append(h.note)
                        continue
                did.append("resume -> macro finished its part")
            else:
                did.append("resume -> refused: not a sign-in step the macro knows")
            continue
        note = "ok"
        if name == "goto":
            url = str(args.get("url") or "")
            target = await handle.goto_ok(url) if handle.goto_ok else (
                url if url.lower().startswith(("http://", "https://")) else None)
            if not target:
                note = "refused: bad or internal url"
            else:
                try:
                    if handle.may_act is not None:
                        from neo.domain.browser_rule import watch
                        watch(page)
                    await page.goto(target, wait_until="domcontentloaded", timeout=30000)
                except Exception as e:  # noqa: BLE001
                    note = f"error {type(e).__name__}"
        elif name == "click":
            ok, n = await _allowed_click(handle, s, str(args.get("ref") or ""))
            note = "ok" if ok else n
            if n == "forbidden":
                run.refused += 1
                note = "REFUSED: that button is the human's tap (payment / account deletion)"
        elif name == "type":
            inp = _input(s, str(args.get("ref") or ""))
            if inp is None:
                note = "no such input"
            elif inp.get("kind") == "password" or inp.get("type") == "password":
                note = "REFUSED: use vault_fill for password fields"
            else:
                await _allowed(handle)
                ok = await type_text(page, inp["ref"], str(args.get("text") or "")[:500],
                                     lambda: _held(handle))
                note = "ok" if ok else "could not type"
                if ok and args.get("enter"):
                    async with _held(handle):   # typing can move the page on
                        try:
                            await page.keyboard.press("Enter")
                        except Exception:  # noqa: BLE001
                            pass
        elif name == "key":
            async with _held(handle):
                try:
                    await page.keyboard.press(str(args.get("key") or "Escape")[:20])
                except Exception as e:  # noqa: BLE001
                    note = f"error {type(e).__name__}"
        elif name == "wait":
            await asyncio.sleep(min(max(int(args.get("ms") or 800), 0), 3000) / 1000)
        elif name == "read":
            try:
                txt = await page.evaluate("() => document.body ? document.body.innerText : ''")
                extra = "\nMORE TEXT: " + str(txt)[:6000]
            except Exception:  # noqa: BLE001
                note = "read failed"
        elif name in ("vault_fill", "vault_otp"):
            if not (vault_entry and handle.vault):
                note = "no vault entry selected"
            elif name == "vault_otp" and not handle.has_totp:
                note = "entry has no authenticator"
            else:
                fld = str(args.get("field") or "both").lower()
                if fld not in ("username", "password", "both"):
                    # A ref (the checker's free-form `next`): use its kind.
                    k = (_input(s, fld) or {}).get("kind")
                    fld = {"user": "username", "password": "password"}.get(k, "both")
                await _allowed(handle)
                for i in s.get("inputs") or []:  # replace, never append
                    if (name == "vault_otp" and i.get("kind") == "otp") or (
                            name == "vault_fill" and (
                                (fld in ("username", "both") and i.get("kind") == "user") or
                                (fld in ("password", "both") and i.get("kind") == "password"))):
                        await clear_field(page, i["ref"])
                res = await handle.vault(name, fld)
                note = "filled" if res.get("ok") else "no field"
                if res.get("ok"):
                    run.submitted.add("otp" if name == "vault_otp" else "password")
        else:
            note = "unknown tool"
        did.append(f"{name}({args.get('ref') or args.get('url') or args.get('field') or args.get('key') or ''})->{note}")
        if name in ("read", "wait") or note.startswith(("REFUSED", "refused", "no ")):
            s = await snapshot(handle.get_page())
        else:
            # A fill / plain type doesn't navigate: a short settle, not 2.5 s.
            quick = name in ("vault_fill", "vault_otp", "type") and not args.get("enter")
            s = await _settle(handle.get_page, s, run, timeout=0.5 if quick else 2.5)
        if s.get("captcha"):
            return _need(run, "CAPTCHA on the page. Solve it, then ask Neo again.", s)
        if (fixing and run.macro_off and vault_entry and handle.vault
                and note in ("ok", "filled") and classify(s) in _MACRO_STATES):
            # The checker's own fix ran: the checker confirms it, and on ok
            # the fast macro takes the wheel back (no model turn spent
            # deciding "move on" — Haiku tends to re-read instead).
            try:
                stop = await _check(run, handle, f"The flagged problem is fixed by {name}: each "
                                    "field holds its right value exactly once, nothing else.",
                                    s, judge)
            except _Handoff as h:
                s = h.s
                did.append(f"fix not confirmed ({h.note})")
                continue
            if stop is not None:
                return stop
            run.macro_off = False
            did.append("fix confirmed; macro resumed")
        if (vault_entry and handle.vault and not run.macro_off
                and classify(s) in _MACRO_STATES):
            # The model found the login form: the macro is faster from here.
            try:
                _state, s, final = await _macro(run, handle, vault_entry, judge)
            except _Handoff as h:
                run.macro_off = True
                s = h.s
                did.append(f"macro step rejected ({h.note})")
                if isinstance(h.next, dict) and h.next.get("tool") in _MODEL_TOOLS:
                    pending = (str(h.next["tool"]), dict(h.next.get("args") or {}))
                continue
            if final is not None:
                return final
            if run.submitted and _login_only(run.goal):
                await _step(run, handle, "landed", "checking the signed-in page")
                try:
                    return await _check(run, handle, "The sign-in finished: the page has left "
                                         "the login form and shows no error.", s, judge) or {
                        "ok": True, "needs_human": None, "summary": "Signed in.",
                        "final_url": s.get("url", "")}
                except _Handoff as h:
                    run.macro_off, s = True, h.s
                    did.append(h.note)
                    continue
            did.append("signed in with the vault entry")
    return _need(run, f"Stopped after {max_steps} steps.", s)


def _model_for_attempt(attempt: int) -> Optional[str]:
    chain = model_chain()
    return chain[min(max(int(attempt or 0), 0), len(chain) - 1)] if chain else None


_NO_VAULT_WALL_STATES = ("user", "user_pass", "password", "otp")


def _hard_wall(state: str, s: dict) -> Optional[dict]:
    """A wall the pilot can't pass without a credential it wasn't given —
    named WITHOUT the model, so a model outage can't hide it."""
    if state in _NO_VAULT_WALL_STATES:
        return detect_wall(s)
    if state == "unknown":
        w = wall_from_url(str(s.get("url") or ""))
        if w is not None and w["kind"] in ("password", "2fa", "captcha"):
            return detect_wall(s) or w
    return None


async def _attempt(run: _Run, handle: PaneHandle, vault_entry: bool, max_steps: int,
                   llm: Llm, judge: Judge) -> dict:
    """The macro, then (if needed) the model loop, with ``vault_entry``."""
    did: list[str] = []
    first: Optional[dict] = None
    try:
        state, s, final = await _macro(run, handle, vault_entry, judge)
        if final is None and state == "unknown" and run.submitted \
                and _login_only(run.goal):
            # The landing page is a step too: the model confirms it.
            await _step(run, handle, "landed", "checking the signed-in page")
            final = await _check(run, handle, "The sign-in finished: the page has left "
                                 "the login form and shows no error.", s, judge) or {
                "ok": True, "needs_human": None, "summary": "Signed in.",
                "final_url": s.get("url", "")}
    except _Handoff as h:
        run.macro_off = True
        state, s, final = "handoff", h.s, None
        did.append(f"macro step rejected ({h.note})")
        first = h.next
        await _step(run, handle, "model", "Neo's checker took over")
    if final is not None:
        return final
    if not (vault_entry and handle.vault):
        wall = _hard_wall(state, s)
        if wall is not None:
            return _wall_result(run, wall, s)
    return await _model_loop(run, handle, s, max(1, max_steps - len(run.steps)),
                             vault_entry, llm, judge, did=did, first=first)


async def drive(handle: PaneHandle, goal: str, *, vault_entry: bool = False,
                max_steps: int = 25, deadline_s: float = 120.0,
                llm: Llm | None = None, judge: Judge | None = None,
                requester: Optional[str] = None) -> dict:
    """Run the pilot on ``handle``. Returns {ok, steps, final_url, summary,
    needs_human, elapsed_s}. Never raises; never returns a secret."""
    t0 = time.monotonic()
    run = _Run(goal=str(goal or "")[:500], t0=t0, deadline=t0 + max(5.0, float(deadline_s)))
    max_steps = max(1, min(int(max_steps or 25), 60))
    res: dict
    try:
        if handle.get_page() is None:
            res = _need(run, "not_ready")
        elif not handle.neo_driving():
            res = _need(run, "human_driving")
        else:
            if llm is None:
                _tools = tools_for(vault_entry)

                async def llm(system: str, user: str, attempt: int = 0):  # noqa: E306
                    # Looked up at call time (tests patch it); a 2-arg stand-in
                    # that takes no tool list just gets the prompt.
                    fn = _anthropic_llm
                    kw: dict = {}
                    if _takes(fn, "tools"):
                        kw["tools"] = _tools
                    if _takes(fn, "requester"):
                        kw["requester"] = requester
                    if _takes(fn, "model_id"):
                        kw["model_id"] = _model_for_attempt(attempt)
                    return await fn(system, user, **kw)
            if judge is None:
                async def judge(system: str, user: str, attempt: int = 0):  # noqa: E306
                    fn = _anthropic_judge  # looked up at call time (tests patch it)
                    kw = {}
                    if _takes(fn, "requester"):
                        kw["requester"] = requester
                    if _takes(fn, "model_id"):
                        kw["model_id"] = _model_for_attempt(attempt)
                    return await fn(system, user, **kw)
            res = await _attempt(run, handle, vault_entry, max_steps, llm, judge)
            wall = res.get("wall") if not res.get("ok") else None
            if (wall and not vault_entry and handle.vault is None
                    and handle.vault_for_site is not None and run.left() > 5
                    and handle.neo_driving()):
                # Before asking the human: the requester's own vault login
                # for this site, when policy lets Neo use it unasked.
                try:
                    found = await handle.vault_for_site(str(wall.get("site") or ""))
                except Exception:  # noqa: BLE001 — a lookup failure is "no entry"
                    found = None
                if isinstance(found, dict) and callable(found.get("vault")):
                    handle.vault = found["vault"]
                    handle.has_totp = bool(found.get("has_totp"))
                    await _step(run, handle, "vault",
                                f"signing in with your vault login for {wall.get('site')}")
                    run.seen.clear()
                    res = await _attempt(run, handle, True, max_steps, llm, judge)
                    res["auto_vault"] = True
                elif isinstance(found, dict) and isinstance(found.get("hint"), dict):
                    res["wall"] = {**wall, "vault_hint": found["hint"]}
    except asyncio.CancelledError:
        raise
    except _NoYes as e:
        no = e.args[0]
        res = {**_need(run, str(no.get("msg") or "This needs a yes.")),
               "error": no.get("error") or "needs_yes", "held": no.get("held")}
    except Exception as e:  # noqa: BLE001 — type only: a message could echo page input
        log.warning("pane_pilot stopped: %s", type(e).__name__)
        res = _need(run, f"Pilot stopped ({type(e).__name__}).")
    res["steps"] = run.steps
    res["elapsed_s"] = round(time.monotonic() - t0, 3)
    if run.check_ms:
        res["model_ms"] = {"calls": len(run.check_ms),
                           "avg": int(sum(run.check_ms) / len(run.check_ms)),
                           "max": max(run.check_ms)}
    if run.refused:
        res["refused_clicks"] = run.refused
    if run.model_retries:
        res["model_retries"] = run.model_retries
    if handle.status is not None:
        try:
            if res.get("ok"):
                await handle.status("done", res.get("summary") or "Done.")
            elif res.get("wall") and res.get("needs_human"):
                await handle.status("waiting_on_you", res["wall"].get("ask") or res["needs_human"])
            elif res.get("error") == MODEL_DOWN:
                await handle.status("model_unavailable", res.get("summary") or MODEL_DOWN)
            else:
                await handle.status("needs_human", res.get("needs_human") or "Needs you.")
        except Exception:  # noqa: BLE001
            pass
    return res


async def run(task_number: int, goal: str, *, requester: str,
              vault_entry_id: str | None = None, platform: str | None = None,
              max_steps: int = 25, deadline_s: float = 120.0,
              human_initiated: bool = False, url: str | None = None,
              app: Any = None) -> dict:
    """In-process entry (anything inside the web app): find ``requester``'s
    pane in ``task_number`` — re-adopting a parked one, or STARTING a fresh
    one at ``url`` when there is none — and drive it.
    ``vault_entry_id`` must be the requester's OWN entry; it is re-checked
    here."""
    from neo.web.routes import browser_session as bs

    drv, reason = await bs._ensure_driver(app, int(task_number), requester, platform or None,
                                          autostart=True, start_url=url)
    if not drv or "pilot" not in drv:
        return {"ok": False, "error": reason or "no_pane", "needs_human": None, "steps": [],
                "final_url": "", "summary": "No live browser pane in this task.", "elapsed_s": 0.0}
    has_totp = False
    from neo.web import pane_passkeys as _pk  # a Neo passkey entry
    if vault_entry_id and _pk.is_passkey_entry(str(vault_entry_id)):
        code, out = await _pk.route_act(int(task_number), requester, {
            "action": "passkey_use", "entry_id": str(vault_entry_id)})
        if code != 200:
            return {"ok": False, "error": out.get("error") or "no_entry", "needs_human": None,
                    "steps": [], "final_url": "", "summary": "No such passkey in your vault.",
                    "elapsed_s": 0.0}
        goal = _pk.pilot_goal(goal, {"rp_id": out.get("rp_id")})
        vault_entry_id = None
    if vault_entry_id:
        from neo.web.routes import vault as _vr
        vault = _vr._vault_module()
        entry = _vr._visible_entry(vault, str(vault_entry_id), requester) if vault.is_provisioned() else None
        if entry is None or (entry.get("kind") or "login") not in ("login", None):
            return {"ok": False, "error": "no_entry", "needs_human": None, "steps": [],
                    "final_url": "", "summary": "No such login in your vault.", "elapsed_s": 0.0}
        vault_entry_id = str(entry.get("id") or vault_entry_id)
        has_totp = bool(entry.get("has_totp"))
    code, out = await drv["pilot"]({
        "goal": goal, "_vault_entry": vault_entry_id or "", "_has_totp": has_totp,
        "max_steps": max_steps, "deadline_s": deadline_s,
        "_human_initiated": bool(human_initiated)})
    out.setdefault("status_code", code)
    return out


def to_json(res: dict) -> str:
    return json.dumps(res, default=str)
