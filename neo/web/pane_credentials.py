"""Save-to-vault prompts for the streamed browser.

Avery: "Like LastPass or Bitwarden... when you do a connect card and you type
in your password and username somewhere, it should detect that and say,
here's the connection, do you want to save the username and password to the
vault." And: "If you're setting a new password somewhere, it can remember it.
And ... a flow to easily connect and save its own OTP key when setting up a
new account."

How it works, on every page a browser-session streams (pane or CONNECT_CARD
window, server or desktop runtime):

1. ``CAPTURE_JS`` runs in the page. On a submit (form submit, Enter in a
   field, a click on a submit-looking button, or the page unloading with a
   filled password) it hands ``{username, password, new_password}`` to the
   ``__neoCred`` binding. It also watches the DOM for an authenticator setup
   (an ``otpauth://`` URI, a QR code BarcodeDetector can read, or a
   "setup key" shown as text) and hands ``{totp}`` the same way.
2. ``CredentialWatcher`` decides, against the REQUESTER's own vault entries
   for that host, whether there is anything to offer: a new login (save), a
   changed password (update), or an authenticator key (save key). It keeps
   the plaintext in memory on the server and sends the client ONLY
   ``{t: cred_offer, id, action, host, username, label}``. Never the secret.
3. The human answers on their own socket (``cred_reply``: save / never /
   dismiss). Only then is anything written, owned by the requester.

The host comes from the FRAME's real URL (Playwright's binding source), never
from the page's payload, so a page cannot ask to be saved as another site.
Offers expire after ``OFFER_TTL`` seconds. They belong to the PANE, not the
socket: a phone that backgrounds the app drops its socket, and
the reconnect builds a new watcher. When that watcher forgot the offer, the
Save bar the human still saw answered "That prompt expired" (a save had never
once landed from a phone). With ``scope`` (the pane key), every socket of one
pane shares one ``_PaneState``, a reconnect re-sends the pending prompt, and
the state is cleared on a real close or after ``OFFER_TTL`` idle.
"""
from __future__ import annotations

import base64
import logging
import re
import secrets
import time
import weakref
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, unquote, urlparse

log = logging.getLogger("neo.pane_credentials")

BINDING = "__neoCred"

# page -> the watcher of the session streaming it NOW. A parked pane is
# re-adopted by a NEW session; the binding (exposed once per page) must reach
# that session's socket, not the dead one that first exposed it.
_SINKS: "weakref.WeakKeyDictionary[Any, CredentialWatcher]" = weakref.WeakKeyDictionary()
_BOUND: "weakref.WeakSet[Any]" = weakref.WeakSet()
OFFER_TTL = 15 * 60
PENDING_USER_TTL = 10 * 60


class _PaneState:
    """Everything a pane's save prompts remember, shared by every socket of
    that pane (see the module docstring)."""

    __slots__ = ("offers", "pending_user", "never", "undo", "seen_keys", "answered",
                 "superseded", "touched")

    def __init__(self) -> None:
        self.offers: dict[str, dict[str, Any]] = {}
        self.pending_user: dict[str, tuple[str, float]] = {}
        self.never: set[str] = set()
        # id -> how to revert an automatic key save: ("delete", entry_id) for
        # an entry it created, ("restore", entry_id, old_secret) otherwise.
        self.undo: dict[str, tuple] = {}
        self.seen_keys: set[str] = set()
        # id -> (the secret-free result already sent for it, when). A second
        # answer to the SAME prompt (a double tap, a queued copy flushed on
        # reconnect, a second mounted pane) gets that result again instead of
        # "expired" (entry 108 was saved, then the
        # repeat's "expired" was drawn over the success).
        self.answered: dict[str, tuple[dict[str, Any], float]] = {}
        # old login offer id -> (the id that replaced it, when). One submit
        # can reach the binding more than once (the click, then pagehide as
        # the form navigates away), and a sign-in that bounces through an
        # IdP submits several pages; a Save bar still carrying the older id
        # (its replacement went to a socket that was mid-reconnect, or the
        # tap raced it) must land on the replacement, never "expired"
        # (BUG-M1).
        self.superseded: dict[str, tuple[str, float, str, str]] = {}
        self.touched = time.time()

    def clear(self) -> None:
        self.offers.clear()
        self.answered.clear()
        self.superseded.clear()
        self.pending_user.clear()
        self.undo.clear()
        self.never.clear()
        self.seen_keys.clear()


# pane key -> its state. Plaintext here is bounded: a real close clears it,
# and a pane nobody reconnects to is purged after OFFER_TTL idle.
_STATES: dict[Any, _PaneState] = {}


def _purge_idle(now: float | None = None) -> None:
    now = time.time() if now is None else now
    for k in [k for k, st in _STATES.items() if now - st.touched > OFFER_TTL]:
        _STATES.pop(k).clear()


def _state_for(scope: Any) -> _PaneState:
    _purge_idle()
    st = _STATES.get(scope)
    if st is None:
        st = _STATES[scope] = _PaneState()
    st.touched = time.time()
    return st

# ---------------------------------------------------------------------------
# Page side. Idempotent (guarded by a window flag); walks open shadow roots;
# never stores a value anywhere but the binding call.
# ---------------------------------------------------------------------------
CAPTURE_JS = r"""
(() => {
  if (window.__neoCredOn) return; window.__neoCredOn = true;
  const B = '__neoCred';
  const call = (p) => { try { if (typeof window[B] === 'function') window[B](p); } catch (e) {} };
  const typ = (el) => (el.getAttribute('type') || 'text').toLowerCase();
  const visible = (el) => { const r = el.getBoundingClientRect(); return r.width > 1 && r.height > 1; };
  const inputsIn = (root) => {
    const out = [];
    const walk = (r) => {
      r.querySelectorAll('input').forEach((el) => out.push(el));
      r.querySelectorAll('*').forEach((el) => { if (el.shadowRoot) walk(el.shadowRoot); });
    };
    walk(root); return out;
  };
  const hint = (el) => [el.name, el.id, el.getAttribute('autocomplete'), el.getAttribute('aria-label'),
    el.placeholder].join(' ').toLowerCase();
  const userish = (el) => ['text', 'email', 'tel', ''].includes(typ(el)) && el.value &&
    !/search|otp|code|captcha|zip|postal|card|cvc|cvv/.test(hint(el));
  let lastUser = '';
  const remember = (root) => {
    const u = inputsIn(root).filter((el) => userish(el) && visible(el));
    const best = u.find((el) => /user|email|login|account|identifier/.test(hint(el))) || u[0];
    if (best && best.value) lastUser = best.value.trim();
  };
  const harvest = (scope) => {
    const root = (scope && scope.closest && scope.closest('form')) || document;
    remember(root);
    let pw = inputsIn(root).filter((el) => typ(el) === 'password' && el.value);
    if (!pw.length && root !== document) pw = inputsIn(document).filter((el) => typ(el) === 'password' && el.value);
    if (!lastUser) remember(document);
    if (!pw.length) {
      if (lastUser) call({ kind: 'username', username: lastUser });
      return;
    }
    const vals = pw.map((el) => el.value);
    const marked = pw.find((el) => (el.getAttribute('autocomplete') || '').toLowerCase() === 'new-password');
    let password = vals[vals.length - 1], isNew = false;
    if (vals.length >= 2 && vals[vals.length - 1] === vals[vals.length - 2]) { isNew = true; }
    else if (marked) { password = marked.value; isNew = true; }
    call({ kind: 'login', username: lastUser, password, new_password: isNew });
  };
  // Debounce IDENTICAL harvests only: the email step's Next and the password
  // step's Log in a few hundred ms apart are different events (two-step login shape).
  let lastSent = 0, lastKey = '';
  const fire = (scope) => {
    const now = Date.now();
    const key = JSON.stringify([lastUser, inputsIn(document).filter((el) => typ(el) === 'password').map((el) => el.value)]);
    if (key === lastKey && now - lastSent < 400) return;
    lastSent = now; lastKey = key; harvest(scope);
  };
  document.addEventListener('submit', (e) => fire(e.target), true);
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && e.target && e.target.tagName === 'INPUT') fire(e.target);
  }, true);
  document.addEventListener('click', (e) => {
    const b = e.target && e.target.closest && e.target.closest('button, input[type=submit], [role=button], a');
    if (!b) return;
    const t = ((b.innerText || b.value || b.getAttribute('aria-label') || '') + '').toLowerCase();
    if (b.type === 'submit' || /sign ?in|log ?in|next|continue|submit|create|sign ?up|register|save|update|change|reset|verify/.test(t)) fire(b);
  }, true);
  // A submit control that is not a <button>/word we know (a styled div, another
  // language): a click on a pointer-cursor element while a password is filled
  // and visible counts, unless it is a show/hide toggle or a forgot link.
  document.addEventListener('click', (e) => {
    const el = e.target && e.target.nodeType === 1 ? e.target : null;
    if (!el || el.closest('button, input, [role=button], a, label')) return;
    const c = el.closest('div, span, li, img, svg, p');
    if (!c) return;
    let cur = ''; try { cur = getComputedStyle(c).cursor; } catch (x) {}
    if (cur !== 'pointer') return;
    const t = ((c.innerText || '') + ' ' + (c.getAttribute('aria-label') || '') + ' ' + (c.getAttribute('title') || '') +
      ' ' + (c.className && c.className.baseVal !== undefined ? c.className.baseVal : c.className || '')).toLowerCase();
    if (/show|hide|reveal|toggle|visib|eye|forgot|reset|help|cancel|back/.test(t)) return;
    if (inputsIn(document).some((x) => typ(x) === 'password' && x.value && visible(x))) fire(c);
  }, true);
  document.addEventListener('input', (e) => { if (e.target && userish(e.target)) remember(e.target.closest('form') || document); }, true);
  window.addEventListener('pagehide', () => {
    if (inputsIn(document).some((el) => typ(el) === 'password' && el.value)) harvest(null);
  }, true);

  // --- authenticator setup: otpauth URI, a readable QR, or a shown key ---
  const seen = new Set();
  const offerTotp = (p) => { const k = JSON.stringify(p); if (seen.has(k)) return; seen.add(k); call(Object.assign({ kind: 'totp' }, p)); };
  const B32 = /\b([A-Z2-7]{4}(?:[ -]?[A-Z2-7]{4}){3,15}=*)\b/;
  const scanTotp = async () => {
    const html = document.documentElement ? document.documentElement.innerHTML : '';
    const m = html.match(/otpauth:\/\/totp\/[^"'<>\s]+/i);
    if (m) { offerTotp({ uri: m[0].replace(/&amp;/g, '&') }); return; }
    if ('BarcodeDetector' in window) {
      try {
        const det = new BarcodeDetector({ formats: ['qr_code'] });
        const cands = [...document.querySelectorAll('img, canvas, svg')].filter((el) => {
          const r = el.getBoundingClientRect(); return r.width >= 80 && r.height >= 80 && Math.abs(r.width - r.height) < r.width * 0.25;
        }).slice(0, 6);
        for (const el of cands) {
          let src = el;
          if (el.tagName.toLowerCase() === 'svg') {
            const img = new Image(); img.src = 'data:image/svg+xml;base64,' + btoa(unescape(encodeURIComponent(new XMLSerializer().serializeToString(el))));
            await img.decode().catch(() => {}); src = img;
          }
          const codes = await det.detect(src).catch(() => []);
          const hit = codes.find((c) => /^otpauth:\/\/totp\//i.test(c.rawValue || ''));
          if (hit) { offerTotp({ uri: hit.rawValue }); return; }
        }
      } catch (e) {}
    }
    const text = document.body ? document.body.innerText || '' : '';
    if (/authenticator|2fa|two.?factor|two.?step|mfa|totp|setup key|secret key|manual|can.?t scan|enter (this|the) (key|code)/i.test(text)) {
      const k = text.match(B32);
      if (k) offerTotp({ secret: k[1] });
    }
  };
  let tmr = 0;
  const kick = () => { clearTimeout(tmr); tmr = setTimeout(scanTotp, 700); };
  try { new MutationObserver(kick).observe(document, { childList: true, subtree: true, characterData: true }); } catch (e) {}
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', kick); else kick();
})();
"""


def _host(url: str) -> str:
    try:
        return (urlparse(url or "").hostname or "").strip(".").lower()
    except ValueError:
        return ""


def _registrable(host: str) -> str:
    parts = [x for x in (host or "").lower().split(".") if x]
    return ".".join(parts[-2:]) if len(parts) >= 2 else ".".join(parts)


def _b32_ok(secret: str) -> str | None:
    s = re.sub(r"[\s-]", "", secret or "").upper().rstrip("=")
    if not (16 <= len(s) <= 128) or not re.fullmatch(r"[A-Z2-7]+", s):
        return None
    try:
        base64.b32decode(s + "=" * (-len(s) % 8))
    except Exception:  # noqa: BLE001
        return None
    return s


def parse_totp(payload: dict[str, Any]) -> dict[str, str] | None:
    """{secret, issuer, account} from an otpauth URI or a bare key, else None.
    Only SHA1/6-digit/30s keys are accepted: that is what vault.totp_code
    generates, and saving a key whose codes would be wrong is worse than none."""
    uri = str(payload.get("uri") or "")
    if uri:
        try:
            u = urlparse(uri)
        except ValueError:
            return None
        if u.scheme.lower() != "otpauth" or u.netloc.lower() != "totp":
            return None
        q = {k.lower(): v[0] for k, v in parse_qs(u.query).items() if v}
        if q.get("algorithm", "SHA1").upper() != "SHA1":
            return None
        if q.get("digits", "6") != "6" or q.get("period", "30") != "30":
            return None
        secret = _b32_ok(q.get("secret", ""))
        if not secret:
            return None
        label = unquote(u.path.lstrip("/"))
        issuer = q.get("issuer", "")
        account = label
        if ":" in label:
            issuer = issuer or label.split(":", 1)[0].strip()
            account = label.split(":", 1)[1].strip()
        return {"secret": secret, "issuer": issuer, "account": account}
    secret = _b32_ok(str(payload.get("secret") or ""))
    return {"secret": secret, "issuer": "", "account": ""} if secret else None


class CredentialWatcher:
    """Per-socket decider over a pane's pending offers. Plaintext lives only
    in the offers (memory) until saved, expired, or the pane really closes.
    ``scope`` is the pane key; without one the state is private to this
    watcher (and dies with it)."""

    def __init__(self, requester: str | None, send: Callable[[dict], Awaitable[None]],
                 *, vault_mod: Any = None, owner_is_primary: bool = False,
                 enabled: bool = True, auto_totp: bool = True,
                 fill_code: Callable[[str], Awaitable[bool]] | None = None,
                 scope: Any = None) -> None:
        self.requester = (requester or "").strip().lower()
        self._send = send
        self._vault = vault_mod
        self._primary = owner_is_primary
        self.enabled = enabled and bool(self.requester)
        self._scope = (self.requester, scope) if scope is not None else None
        st = _state_for(self._scope) if self._scope is not None else _PaneState()
        self._st = st
        # The same objects as the pane state's: mutate in place, never rebind.
        self._offers = st.offers
        self._pending_user = st.pending_user
        self._saved_notice: dict[tuple[str, str], float] = {}
        self._never = st.never
        self._undo = st.undo
        self._seen_keys = st.seen_keys
        self._answered = st.answered
        self._superseded = st.superseded
        self.auto_totp = auto_totp
        self._fill_code = fill_code
        # neo.web.pane_passkeys sets this: told (entry id, credential id)
        # after a Neo passkey is saved, so the session can use it at once.
        self.on_passkey_saved: Callable[[str, str], Any] | None = None

    # -- vault access ------------------------------------------------------
    def _v(self):
        if self._vault is None:
            from neo.core import vault as _v
            self._vault = _v
        return self._vault

    def _logins_for(self, host: str) -> list[dict[str, Any]]:
        v = self._v()
        if not v.is_provisioned():
            return []
        reg = _registrable(host)
        out = []
        for e in v.list_entries(kind="login", owner=self.requester,
                                owner_is_primary=self._primary):
            hosts = {_host(u if "://" in u else "https://" + u)
                     for u in [e.get("url") or "", *(e.get("urls") or [])] if u}
            if host in hosts or (reg and reg in {_registrable(h) for h in hosts}):
                out.append(e)
        return out

    def _stored_password(self, entry_id: str) -> str:
        try:
            return str(self._v().reveal(entry_id).get("password") or "")
        except Exception:  # noqa: BLE001
            return ""

    # -- page wiring ---------------------------------------------------------
    async def attach(self, page: Any) -> None:
        """Expose the binding + install the detector on one streamed page.
        Page-scoped on purpose: on the desktop bridge the context is the
        person's real Chrome, and their other tabs are none of our business."""
        if not self.enabled:
            return
        try:
            _SINKS[page] = self
        except TypeError:
            return
        if page in _BOUND:
            return
        _BOUND.add(page)

        async def _on(source: dict, payload: Any) -> None:
            sink = _SINKS.get(page)
            frame = (source or {}).get("frame")
            url = getattr(frame, "url", "") or ""
            # An about:srcdoc / about:blank frame (a framed login form):
            # it inherits its parent's origin: offer for the nearest
            # http(s) ancestor, else the page, rather than drop the capture.
            hop = frame
            for _ in range(8):
                if urlparse(url).scheme in ("http", "https"):
                    break
                hop = getattr(hop, "parent_frame", None)
                url = (getattr(hop, "url", "") if hop is not None else (getattr(page, "url", "") or "")) or ""
                if hop is None:
                    break
            if sink is None:
                return
            try:
                await sink.handle(url, payload if isinstance(payload, dict) else {})
            except Exception:  # noqa: BLE001 — never echo a credential
                log.warning("cred capture failed: %s", "handler")

        try:
            await page.expose_binding(BINDING, _on)
            await page.add_init_script(CAPTURE_JS)
        except Exception:  # noqa: BLE001 — closed page / already bound
            pass
        for fr in list(getattr(page, "frames", []) or []):
            try:
                await fr.evaluate(CAPTURE_JS)
            except Exception:  # noqa: BLE001
                pass

    # -- decisions -------------------------------------------------------------
    def _gc(self) -> None:
        now = time.time()
        self._st.touched = now
        for k in [k for k, o in self._offers.items() if now - o["at"] > OFFER_TTL]:
            self._offers.pop(k, None)
        for k in [k for k, (_, at) in self._pending_user.items() if now - at > PENDING_USER_TTL]:
            self._pending_user.pop(k, None)
        for k in [k for k, (_, at) in self._answered.items() if now - at > OFFER_TTL]:
            self._answered.pop(k, None)
        for k in [k for k, (_, at, _u, _a) in self._superseded.items() if now - at > OFFER_TTL]:
            self._superseded.pop(k, None)

    async def handle(self, url: str, payload: dict[str, Any]) -> dict | None:
        """Decide what (if anything) to offer for one capture. Returns the
        offer sent to the client (secret-free), or None."""
        if not self.enabled:
            return None
        host = _host(url)
        if not host or urlparse(url).scheme not in ("http", "https"):
            return None
        self._gc()
        reg = _registrable(host)
        kind = payload.get("kind")
        if kind == "username":
            u = str(payload.get("username") or "").strip()[:320]
            if u:
                self._pending_user[reg] = (u, time.time())
            return None
        if reg in self._never:
            return None
        if kind == "login":
            return await self._login(host, reg, payload)
        if kind == "totp":
            return await self._totp(host, reg, payload)
        return None

    async def _login(self, host: str, reg: str, p: dict[str, Any]) -> dict | None:
        pw = str(p.get("password") or "")
        if not pw or len(pw) > 1024:
            return None
        user = str(p.get("username") or "").strip()[:320]
        if not user and reg in self._pending_user:
            user = self._pending_user[reg][0]
        if user:
            self._pending_user[reg] = (user, time.time())
        entries = self._logins_for(host)
        same_user = [e for e in entries if (e.get("username") or "").lower() == user.lower()] if user else []
        target = same_user[0] if same_user else (entries[0] if (entries and not user) else None)
        if target is not None:
            if self._stored_password(str(target["id"])) == pw:
                # Already saved exactly: say so (once a minute per site+user)
                # rather than leave the person guessing whether capture ran.
                key = (reg, user.lower())
                now = time.time()
                if now - self._saved_notice.get(key, 0) < 60:
                    return None
                self._saved_notice[key] = now
                notice = {"t": "cred_offer", "id": "", "action": "saved", "host": host,
                          "username": user, "label": target.get("label") or host,
                          "new_password": False, "with_totp": False, "entry_id": target["id"]}
                log.info("cred already saved scope=%s host=%s", self._scope, host)
                await self._send(notice)
                return notice
            action = "update"
        else:
            action = "save"
        live = [(k, o) for k, o in self._offers.items()
                if o["reg"] == reg and o["action"] in ("save", "update")]
        for k, o in live:
            if (o.get("password") == pw and o.get("action") == action
                    and (o.get("username") or "").lower() == user.lower()):
                # The SAME login again (the click, then the form's submit or
                # pagehide; a re-post on the next IdP page): keep the prompt
                # the human already sees, under its id. A fresh id here is
                # what left the bar holding an id the server had dropped.
                o["at"] = time.time()
                return o.get("wire")
        # One live login offer per site: a later, different submit replaces
        # it, and the old id keeps pointing at its replacement.
        oid = secrets.token_urlsafe(9)
        gone = {k for k, _ in live}
        for k, o in live:
            self._offers.pop(k, None)
            self._superseded[k] = (oid, time.time(), (o.get("username") or "").lower(),
                                   o.get("action") or "")
        for k, (to, at, u, a) in list(self._superseded.items()):
            if to in gone:
                self._superseded[k] = (oid, at, u, a)
        while len(self._superseded) > 32:
            self._superseded.pop(next(iter(self._superseded)))
        totp = next((o for o in self._offers.values() if o["reg"] == reg and o["action"] == "totp"), None)
        rec = self._offers[oid] = {
            "at": time.time(), "host": host, "reg": reg, "action": action,
            "username": user, "password": pw, "entry_id": target["id"] if target else None,
            "new_password": bool(p.get("new_password")),
        }
        rec["wire"] = offer = {"t": "cred_offer", "id": oid, "action": action, "host": host,
                 "username": user, "label": (target or {}).get("label") or host,
                 "new_password": bool(p.get("new_password")), "with_totp": bool(totp),
                 # The matched entry's id (never a value) so "Details" can
                 # open it and show what this Save would change.
                 "entry_id": target["id"] if target else None}
        log.info("cred offer scope=%s id=%s action=%s host=%s", self._scope, oid, action, host)
        await self._send(offer)
        return offer

    async def _totp(self, host: str, reg: str, p: dict[str, Any], *,
                    force_save: bool = False, manual: bool = False) -> dict | None:
        parsed = parse_totp(p)
        if not parsed:
            return None
        if parsed["secret"] in self._seen_keys:
            return None
        entries = self._logins_for(host)
        user = parsed["account"] or (self._pending_user.get(reg) or ("", 0))[0]
        match = [e for e in entries if user and (e.get("username") or "").lower() == user.lower()]
        target = match[0] if match else (entries[0] if len(entries) == 1 else None)
        if target is not None and target.get("has_totp"):
            try:
                if self._v().reveal(str(target["id"])).get("totp_secret", "").replace(" ", "").upper() == parsed["secret"]:
                    return None
            except Exception:  # noqa: BLE001
                pass
        oid = secrets.token_urlsafe(9)
        self._offers[oid] = {
            "at": time.time(), "host": host, "reg": reg, "action": "totp",
            "secret": parsed["secret"], "username": user,
            "entry_id": target["id"] if target else None,
            "issuer": parsed["issuer"],
        }
        offer = {"t": "cred_offer", "id": oid, "action": "totp", "host": host,
                 "username": user, "label": (target or {}).get("label") or parsed["issuer"] or host,
                 "existing": bool(target)}
        self._offers[oid]["wire"] = offer
        if self.auto_totp or force_save:
            # Setting up an authenticator is the one capture we never just
            # offer: finish the site's setup without the key and the account
            # is locked behind a code nobody can produce. Save it NOW, say so,
            # and keep an Undo.
            res = await self.reply(oid, "save", auto=True)
            await self._send(res)
            return res
        log.info("cred offer scope=%s id=%s action=totp host=%s", self._scope, oid, host)
        await self._send(offer)
        return offer

    async def offer_passkey(self, cred: dict[str, Any]) -> dict | None:
        """A credential Neo's virtual authenticator just CREATED (the page
        ran navigator.credentials.create in this pane; neo.web.pane_passkeys
        read it back over CDP). Offer it on the save bar like a login. The
        key material stays here, in memory; the wire carries only
        {id, action: passkey, host: rpId, username, label}."""
        if not self.enabled:
            return None
        rp = str(cred.get("rpId") or "").strip(".").lower()
        cid = str(cred.get("credentialId") or "")
        key = str(cred.get("privateKey") or "")
        if not rp or not cid or not key:
            return None
        self._gc()
        reg = _registrable(rp)
        if f"passkey:{reg}" in self._never:
            return None
        if any(o.get("action") == "passkey" and o.get("passkey", {}).get("credentialId") == cid
               for o in self._offers.values()):
            return None
        user = str(cred.get("userName") or "").strip()[:320]
        oid = secrets.token_urlsafe(9)
        label = f"Neo passkey - {rp}"
        self._offers[oid] = {
            "at": time.time(), "host": rp, "reg": reg, "action": "passkey",
            "username": user, "entry_id": None,
            "passkey": {"credentialId": cid, "privateKey": key, "rpId": rp,
                        "userHandle": str(cred.get("userHandle") or ""),
                        "signCount": int(cred.get("signCount") or 0)},
        }
        offer = {"t": "cred_offer", "id": oid, "action": "passkey", "host": rp,
                 "username": user, "label": label}
        self._offers[oid]["wire"] = offer
        log.info("cred offer scope=%s id=%s action=passkey host=%s", self._scope, oid, rp)
        await self._send(offer)
        return offer

    async def _save_passkey(self, oid: str, o: dict[str, Any],
                            edits: dict[str, Any] | None) -> dict[str, Any]:
        v = self._v()
        pk = o.get("passkey") or {}
        label = ""
        if isinstance(edits, dict) and str(edits.get("label") or "").strip():
            label = str(edits["label"]).strip()[:200]
        e = v.add_passkey(label or f"Neo passkey - {pk.get('rpId')}",
                          rp_id=pk.get("rpId", ""), credential_id=pk.get("credentialId", ""),
                          private_key=pk.get("privateKey", ""),
                          user_handle=pk.get("userHandle", ""),
                          sign_count=int(pk.get("signCount") or 0),
                          username=o.get("username") or "", owner=self.requester)
        self._undo[oid] = ("delete", e.get("id"))
        cb = self.on_passkey_saved
        if cb is not None:
            try:
                r = cb(str(e.get("id")), str(pk.get("credentialId") or ""))
                if hasattr(r, "__await__"):
                    await r
            except Exception:  # noqa: BLE001
                log.warning("passkey saved hook failed (entry %s)", e.get("id"))
        return {"t": "cred_saved", "id": oid, "ok": True, "choice": "save",
                "action": "passkey", "entry_id": e.get("id"), "label": e.get("label"),
                "host": o["host"], "undo": True}

    async def add_totp(self, url: str, value: str) -> dict[str, Any]:
        """The manual path: "Add authenticator" on a card. ``value`` is the
        site's setup key or an otpauth:// URI; the host is the page's."""
        v = (value or "").strip()
        payload = {"kind": "totp", ("uri" if v.lower().startswith("otpauth://") else "secret"): v}
        host = _host(url)
        if not host:
            return {"t": "cred_saved", "ok": False, "error": "no_site", "action": "totp"}
        if not parse_totp(payload):
            return {"t": "cred_saved", "ok": False, "error": "bad_key", "action": "totp"}
        self._gc()
        res = await self._totp(host, _registrable(host), payload, force_save=True, manual=True)
        return res or {"t": "cred_saved", "ok": True, "action": "totp", "already": True}

    async def undo(self, oid: str) -> dict[str, Any]:
        u = self._undo.pop(str(oid or ""), None)
        if u is None:
            return {"t": "cred_undone", "id": oid, "ok": False}
        # An undone save must not be replayed as "saved" to a late repeat.
        self._answered.pop(str(oid or ""), None)
        v = self._v()
        try:
            if u[0] == "delete":
                v.delete_entry(str(u[1]))
            else:
                v.update_entry(str(u[1]), totp_secret=u[2])
        finally:
            u = ()  # noqa: F841 — drop the old secret
        return {"t": "cred_undone", "id": oid, "ok": True}

    # -- the detail view ---------------------------------------------------------
    def peek(self, oid: str) -> dict[str, Any]:
        """The pending offer's own plaintext, for the eye on the "Details"
        view of the save bar. Sent ONLY on the human's own pane socket (the
        same socket their typed password already rode in on): never to the
        model, never logged. Does not consume the offer."""
        self._gc()
        o = self._offers.get(str(oid or ""))
        if o is None:
            return {"t": "cred_peek", "id": oid, "ok": False, "error": "expired"}
        totp = next((x for x in self._offers.values()
                     if x["reg"] == o["reg"] and x["action"] == "totp"), None)
        out: dict[str, Any] = {"t": "cred_peek", "id": oid, "ok": True}
        if o.get("password"):
            out["password"] = o["password"]
        secret = o.get("secret") or (totp or {}).get("secret")
        if secret:
            out["totp_secret"] = secret
        return out

    _EDITABLE = ("label", "username", "password", "totp_secret", "url", "note")

    def _apply_edits(self, o: dict[str, Any], edits: dict[str, Any] | None) -> dict[str, str]:
        """Fold the human's edits from the detail view into the pending
        offer. Returns the fields that only an entry can hold (label, url,
        note, totp_secret); username/password are written onto the offer."""
        extra: dict[str, str] = {}
        if not isinstance(edits, dict):
            return extra
        for k in self._EDITABLE:
            if k not in edits or edits[k] is None:
                continue
            v = str(edits[k])[:4096]
            if k == "username":
                o["username"] = v.strip()[:320]
            elif k == "password":
                if v:
                    o["password"] = v
            elif k == "label":
                if v.strip():
                    extra["label"] = v.strip()
            elif k == "url":
                if v.strip():
                    extra["url"] = v.strip()
            else:
                extra[k] = v
        return extra

    # -- the human's answer ----------------------------------------------------
    async def reply(self, oid: str, choice: str, *, auto: bool = False,
                    edits: dict[str, Any] | None = None) -> dict[str, Any]:
        """Apply the requester's answer. Returns a secret-free result the
        session sends back as ``cred_saved`` (and, for a key, whether a
        current code was filled). ``edits`` come from the Details view
        (label / username / password / totp_secret / url / note)."""
        key = str(oid or "")
        o = self._offers.pop(key, None)
        if o is None and key in self._superseded:
            # The bar still showed a login this pane has since replaced with
            # a newer submit for the same site. Answer the replacement: it
            # is the same site, and the newest password is the one that
            # signed in. The replacement's own id is what gets remembered.
            to, _at, was_user, was_action = self._superseded[key]
            live = self._offers.get(to) or {}
            if to in self._offers and (
                    was_user != (live.get("username") or "").lower()
                    or was_action != live.get("action")):
                # The replacement is not what this prompt showed: another
                # account (or a blank one), or an UPDATE of a stored entry
                # where the human tapped a plain save. Never answer it on
                # this tap; show the live prompt for its own explicit tap.
                wire = self._offers[to].get("wire")
                if wire:
                    await self._send(dict(wire))
                return {"t": "cred_saved", "id": oid, "ok": False, "error": "expired"}
            if to in self._offers:
                log.info("cred reply superseded scope=%s id=%s -> %s choice=%s",
                         self._scope, key, to, choice)
                res = await self.reply(to, choice, auto=auto, edits=edits)
                if res.get("ok") and not res.get("deferred"):
                    self._answered[key] = (dict(res), time.time())
                return res
            prev = self._answered.get(to)
            if prev is not None:
                return dict(prev[0], repeat=True)
        if o is None:
            prev = self._answered.get(key)
            if prev is not None:
                log.info("cred reply repeat scope=%s id=%s choice=%s -> original answer",
                         self._scope, key, choice)
                return dict(prev[0], repeat=True)
            log.info("cred reply unknown scope=%s id=%s choice=%s live=%s",
                     self._scope, key, choice, sorted(self._offers))
            return {"t": "cred_saved", "id": oid, "ok": False, "error": "expired"}
        res = await self._answer(key, o, choice, auto=auto, edits=edits)
        if res.get("ok") and not res.get("deferred"):
            # Secret-free by construction (it is what goes on the wire).
            self._answered[key] = (dict(res), time.time())
            while len(self._answered) > 32:
                self._answered.pop(next(iter(self._answered)))
        log.info("cred reply scope=%s id=%s choice=%s ok=%s err=%s",
                 self._scope, key, choice, res.get("ok"), res.get("error"))
        return res

    async def _answer(self, oid: str, o: dict[str, Any], choice: str, *, auto: bool,
                      edits: dict[str, Any] | None) -> dict[str, Any]:
        if o.get("action") == "passkey":
            try:
                if choice == "never":
                    self._never.add(f"passkey:{o['reg']}")
                    return {"t": "cred_saved", "id": oid, "ok": True, "choice": "never",
                            "action": "passkey", "host": o["host"]}
                if choice != "save":
                    return {"t": "cred_saved", "id": oid, "ok": True, "choice": "dismiss",
                            "action": "passkey"}
                if not self._v().is_provisioned():
                    return {"t": "cred_saved", "id": oid, "ok": False,
                            "error": "vault_not_set_up", "action": "passkey"}
                return await self._save_passkey(oid, o, edits)
            finally:
                o.pop("passkey", None)
        if choice == "never":
            self._never.add(o["reg"])
            for k in [k for k, x in self._offers.items() if x["reg"] == o["reg"]]:
                self._offers.pop(k, None)
            return {"t": "cred_saved", "id": oid, "ok": True, "choice": "never", "host": o["host"]}
        if choice != "save":
            return {"t": "cred_saved", "id": oid, "ok": True, "choice": "dismiss"}
        v = self._v()
        if not v.is_provisioned():
            return {"t": "cred_saved", "id": oid, "ok": False, "error": "vault_not_set_up"}
        origin = f"https://{o['host']}"
        if not auto and o["action"] == "totp" and o["entry_id"] is None and any(
                x["reg"] == o["reg"] and x["action"] in ("save", "update")
                for x in self._offers.values()):
            # A login for this site is waiting on its own Save: keep the key
            # and let that one Save write both (no half-entry with only a key).
            self._offers[oid] = o
            return {"t": "cred_saved", "id": oid, "ok": True, "choice": "save",
                    "action": "totp", "deferred": True}
        try:
            if o["action"] in ("save", "update"):
                # A key captured earlier on this site rides along with the login.
                totp = next((x for x in self._offers.values()
                             if x["reg"] == o["reg"] and x["action"] == "totp"), None)
                extra = {"totp_secret": totp["secret"]} if totp else {}
                edited = self._apply_edits(o, edits)
                label = edited.pop("label", "")
                site = edited.pop("url", "")
                extra.update(edited)
                if not o["entry_id"]:
                    again = [x for x in self._logins_for(o["host"])
                             if (x.get("username") or "").lower() == (o["username"] or "").lower()]
                    if again:
                        o["entry_id"] = again[0]["id"]
                if o["entry_id"]:
                    cur_user = str((v.get_entry_safe(str(o["entry_id"])) or {}).get("username") or "")
                    if o["username"] and (not cur_user or (edits and "username" in edits)):
                        extra["username"] = o["username"]
                    if label:
                        extra["label"] = label
                    e = v.update_entry(str(o["entry_id"]), password=o["password"], **extra)
                    for site_url in {origin, *([site] if site else [])}:
                        try:
                            v.add_site(str(o["entry_id"]), site_url)
                        except Exception:  # noqa: BLE001
                            pass
                else:
                    note = extra.pop("note", "")
                    e = v.add_entry(label or o["host"], "login", url=site or origin,
                                    username=o["username"], password=o["password"],
                                    owner=self.requester, **extra)
                    if note:
                        e = v.update_entry(str(e.get("id")), note=note)
                    if site and _host(site if "://" in site else "https://" + site) != o["host"]:
                        try:
                            v.add_site(str(e.get("id")), origin)
                        except Exception:  # noqa: BLE001
                            pass
                if totp:
                    for k in [k for k, x in self._offers.items() if x is totp]:
                        self._offers.pop(k, None)
                return {"t": "cred_saved", "id": oid, "ok": True, "choice": "save",
                        "entry_id": e.get("id"), "label": e.get("label"), "action": o["action"],
                        "with_totp": bool(totp)}
            # action == "totp"
            entry_id = o["entry_id"]
            self._seen_keys.add(o["secret"])
            if entry_id is None:
                e = v.add_entry(o["issuer"] or o["host"], "login", url=origin,
                                username=o["username"], totp_secret=o["secret"],
                                owner=self.requester)
                entry_id = e.get("id")
                self._undo[oid] = ("delete", entry_id)
            else:
                old_secret = ""
                try:
                    old_secret = str(v.reveal(str(entry_id)).get("totp_secret") or "")
                except Exception:  # noqa: BLE001
                    pass
                e = v.update_entry(str(entry_id), totp_secret=o["secret"])
                self._undo[oid] = ("restore", entry_id, old_secret)
                old_secret = ""  # noqa: F841
            # A login offer still waiting for this site now updates THIS entry.
            for x in self._offers.values():
                if x["reg"] == o["reg"] and x["action"] == "save" and x["entry_id"] is None:
                    x["entry_id"], x["action"] = entry_id, "update"
            filled = False
            if self._fill_code is not None:
                try:
                    filled = bool(await self._fill_code(str(entry_id)))
                except Exception:  # noqa: BLE001
                    filled = False
            return {"t": "cred_saved", "id": oid, "ok": True, "choice": "save",
                    "action": "totp", "entry_id": entry_id, "label": e.get("label"),
                    "host": o["host"], "auto": auto, "filled_code": filled,
                    "undo": oid in self._undo}
        finally:
            o.pop("password", None)
            o.pop("secret", None)

    async def resume(self) -> dict | None:
        """A (re)connected socket: show it the prompt this pane is still
        waiting on, under the SAME id, so a tap after an iOS background/
        foreground lands instead of answering "expired". Returns what was
        sent (secret-free) or None."""
        if not self.enabled:
            return None
        self._gc()
        live = [o for o in self._offers.values() if o.get("wire")]
        pick = (max((o for o in live if o["action"] in ("save", "update")),
                    key=lambda o: o["at"], default=None)
                or max(live, key=lambda o: o["at"], default=None))
        if pick is None:
            return None
        wire = dict(pick["wire"])
        if wire.get("action") in ("save", "update"):
            wire["with_totp"] = any(x["reg"] == pick["reg"] and x["action"] == "totp"
                                    for x in self._offers.values())
        await self._send(wire)
        return wire

    def drop(self, *, keep: bool = False) -> None:
        """Socket over. ``keep`` (the pane parked: a dropped phone socket, a
        displaced one) leaves the pending offers for the reconnect, bounded
        by OFFER_TTL. Otherwise the pane is really done: forget every pending
        plaintext."""
        if keep and self._scope is not None:
            self._st.touched = time.time()
            return
        log.info("cred drop scope=%s offers=%s", self._scope, sorted(self._offers))
        self._st.clear()
        if self._scope is not None and _STATES.get(self._scope) is self._st:
            _STATES.pop(self._scope, None)
