"""Credit-card autofill for the streamed browser.

When the page has payment fields, offer Fill card from the vault. The pane
(docked or popped out, either runtime) gets a ``payment`` beat whenever the
page shows card fields; a tap — or a turn's ``vault_card_fill`` step — fills
number / expiry / CVC / name (+ billing zip if stored) SERVER-SIDE. Unlike a
login Fill, the plaintext never travels to the browser that tapped: the
socket carries only the entry id in, and booleans out.

Detection covers ``autocomplete="cc-*"`` and inputs labelled card number /
expiration / CVV / security code, in the main frame and every child frame
Playwright can reach (same-origin iframes and most hosted-field OOPIFs).
A payment iframe the page shows but no reachable frame answers for (a
Stripe/Adyen/Braintree box we can't get into) is named in ``unreachable`` so
the pane can say so plainly rather than fail silently.

It NEVER presses Place order / Pay / Buy: filling is all it does.

CROSS-ORIGIN PAYMENT IFRAMES. A Stripe Elements checkout can report
``unreachable_frame`` for b.stripecdn.com and
m.stripe.network, and its "Card" row can itself be inside the Stripe iframe, so
the number field is never even rendered. Three things close that:

1. EXPAND: when no card number is visible, a "Card" / "Credit card" /
   "Debit card" tab, radio or accordion row (in ANY reachable frame, the
   payment iframe included) is clicked once to reveal the fields. The match
   is exact-label only and anything that reads as Pay / Subscribe / Buy /
   Place order / Confirm / Submit / Checkout is refused by
   :func:`_is_expander_text`, in Python and in the page script.
2. EVERY FRAME: frames are walked recursively (``child_frames``), and a
   frame counts as reachable when it ANSWERED the scan, not only when it had
   fields, so Stripe's hidden controller frame no longer reads as blocked.
3. CDP FALLBACK: a payment iframe still unanswered (an OOPIF the runtime's
   frame tree did not expose, e.g. a desktop-bridge tab adopted mid-life) is
   reached over the DevTools protocol: ``Target.setAutoAttach`` on the page
   session lists its iframe targets, each is attached, scanned with
   ``Runtime.evaluate`` and filled with focus + ``Input.insertText`` (the
   same input path a keystroke takes, which Stripe's masked fields accept),
   then read back for a non-empty value. Works over both runtimes: the
   headless VPS browser and ``connect_over_cdp`` on the desktop bridge.

Answers stay booleans; nothing here logs or returns a PAN, CVC or expiry.
"""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

log = logging.getLogger("neo.vault_card")

FIELDS = ("number", "exp", "exp_month", "exp_year", "cvc", "name", "zip")

# Classify every visible card field in THIS frame; mark it data-neo-card=<kind>
# so the fill can target it by locator. Also list iframes that look like a
# payment box whose document this frame can't open (cross-origin).
_CARD_SCAN_JS = r"""
() => {
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  };
  const all = [];
  const walk = (root) => {
    root.querySelectorAll('input, select').forEach((el) => all.push(el));
    root.querySelectorAll('*').forEach((el) => { if (el.shadowRoot) walk(el.shadowRoot); });
  };
  walk(document);
  const labelText = (el) => {
    let t = '';
    try { (el.labels ? Array.from(el.labels) : []).forEach((l) => { t += ' ' + l.textContent; }); } catch (e) {}
    const lb = el.getAttribute('aria-labelledby');
    if (lb) lb.split(/\s+/).forEach((id) => { const n = document.getElementById(id); if (n) t += ' ' + n.textContent; });
    return t;
  };
  const kindOf = (el) => {
    const ac = (el.getAttribute('autocomplete') || '').toLowerCase().split(/\s+/).pop();
    const AC = { 'cc-number': 'number', 'cc-exp': 'exp', 'cc-exp-month': 'exp_month',
      'cc-exp-year': 'exp_year', 'cc-csc': 'cvc', 'cc-name': 'name' };
    if (AC[ac]) return AC[ac];
    const nm = (el.getAttribute('name') || '').toLowerCase();
    const idl = (el.getAttribute('id') || '').toLowerCase();
    const stable = (el.getAttribute('data-elements-stable-field-name') || '').toLowerCase();
    // Stripe Payment Element: bare names number/expiry/cvc/postalCode, ids
    // Field-numberInput etc, stable names cardNumber/cardExpiry/cardCvc.
    if (nm === 'number' || stable === 'cardnumber' || /^field-?numberinput/.test(idl)) return 'number';
    if (nm === 'expiry' || stable === 'cardexpiry' || /^field-?expiryinput/.test(idl)) return 'exp';
    if (nm === 'cvc' || stable === 'cardcvc' || /^field-?cvcinput/.test(idl)) return 'cvc';
    if (nm === 'postalcode' || /^field-?postalcodeinput/.test(idl)) return 'zip';
    const h = [el.getAttribute('name'), el.getAttribute('id'), el.getAttribute('aria-label'),
      el.getAttribute('placeholder'), el.getAttribute('data-elements-stable-field-name'),
      labelText(el)].join(' ').toLowerCase();
    if (/card.?number|cardnumber|credit.?card|debit.?card|\bcc.?num|\bpan\b/.test(h)) return 'number';
    if (/\bcvv\b|\bcvc\b|\bcsc\b|\bcid\b|security.?code|card.?code|verification.?(code|number)/.test(h)) return 'cvc';
    if (/exp(iry|iration)?.?(date)?.?\(?mm.?\/?.?yy|mm.?\/.?yy|expir(y|ation).?date|\bexp.?date\b/.test(h)) return 'exp';
    if (/exp(iry|iration)?.?month|\bexp.?mm\b|card.?month|cc.?month/.test(h)) return 'exp_month';
    if (/exp(iry|iration)?.?year|\bexp.?yy|card.?year|cc.?year/.test(h)) return 'exp_year';
    if (/expir(y|ation)|\bexp\b/.test(h)) return 'exp';
    if (/name.?on.?card|card.?holder|cardholder|holder.?name|cc.?name/.test(h)) return 'name';
    if (ac === 'postal-code' || /\bzip\b|postal|post.?code|zipcode/.test(h)) return 'zip';
    return '';
  };
  const found = {};
  document.querySelectorAll('[data-neo-card]').forEach((e) => e.removeAttribute('data-neo-card'));
  for (const el of all) {
    if (el.disabled || el.readOnly || !visible(el)) continue;
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    if (el.tagName === 'INPUT' && !['text', 'tel', 'number', 'password', 'search', ''].includes(t)) continue;
    const k = kindOf(el);
    if (!k || found[k]) continue;
    found[k] = true;
    el.setAttribute('data-neo-card', k);
  }
  const PAY = /stripe|adyen|braintree|checkout\.com|squareup|square\.site|paypal|recurly|chargebee|cybersource|authorize\.net|worldpay|spreedly|shopify.*card|card-?fields|hosted-?fields|payment/i;
  const blocked = [];
  document.querySelectorAll('iframe').forEach((f) => {
    let readable = false;
    try { readable = !!(f.contentDocument && f.contentDocument.body); } catch (e) { readable = false; }
    if (readable || !visible(f)) return;
    const src = f.getAttribute('src') || '';
    const tag = [src, f.getAttribute('name'), f.getAttribute('title')].join(' ');
    if (!PAY.test(tag) && !/card|cvc|cvv|expir/i.test(f.getAttribute('title') || '')) return;
    let host = '';
    try { host = new URL(src, location.href).hostname; } catch (e) { host = ''; }
    blocked.push(host || 'a payment provider');
  });
  return { fields: Object.keys(found), blocked, origin: location.origin };
}
"""


def _frames(page) -> list:
    """Main frame first, then every frame the runtime exposes, walked
    recursively through ``child_frames`` too (de-duplicated)."""
    try:
        main = page.main_frame
    except Exception:  # noqa: BLE001
        return []
    out: list = []
    seen: set[int] = set()

    def add(fr) -> None:
        if fr is None or id(fr) in seen:
            return
        seen.add(id(fr))
        out.append(fr)
        try:
            kids = list(fr.child_frames)
        except Exception:  # noqa: BLE001
            kids = []
        for k in kids:
            add(k)

    add(main)
    try:
        for f in page.frames:
            add(f)
    except Exception:  # noqa: BLE001
        pass
    return out


# ------------------------------------------------------------------ expand
#
# Exact labels that reveal a card form. Anything outside this set is never
# clicked; anything that also reads as a purchase is refused outright.
_EXPANDER_LABELS = frozenset({
    "card", "cards", "credit card", "debit card", "credit or debit card",
    "credit/debit card", "debit/credit card", "credit / debit card",
    "add card", "add a card", "new card", "use a new card", "add new card",
    "add payment method", "card details", "bank card",
})
_PURCHASE_WORDS = ("pay", "subscribe", "buy", "purchase", "place order", "order",
                   "confirm", "submit", "checkout", "check out", "complete",
                   "upgrade", "start trial", "donate", "save and", "continue")


def _norm_label(t: str) -> str:
    return " ".join(str(t or "").lower().replace("\u00a0", " ").split()).strip(" .:")


def _is_expander_text(t: str) -> bool:
    """True only for an exact card-reveal label that names no purchase."""
    n = _norm_label(t)
    if not n or n not in _EXPANDER_LABELS:
        return False
    return not any(w in n.split() or (" " in w and w in n) for w in _PURCHASE_WORDS)


_EXPAND_JS = r"""
(labels) => {
  const want = new Set(labels);
  const PURCHASE = /\b(pay|subscribe|buy|purchase|order|confirm|submit|checkout|check out|complete|upgrade|donate|continue)\b/i;
  const norm = (t) => (t || '').replace(/\u00a0/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase().replace(/^[ .:]+|[ .:]+$/g, '');
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== 'hidden' && cs.display !== 'none';
  };
  const cands = document.querySelectorAll(
    '[role=tab], [role=radio], [role=button], button, label, summary, ' +
    'input[type=radio], [aria-expanded], [data-value], [data-testid]');
  for (const el of cands) {
    if (!visible(el) || el.disabled) continue;
    if (el.getAttribute('aria-selected') === 'true' || el.getAttribute('aria-checked') === 'true'
        || el.checked) continue;
    const ty = (el.getAttribute('type') || '').toLowerCase();
    if (ty === 'submit' || ty === 'image') continue;
    // A <button> with no type inside a form SUBMITS it: never that one.
    if (el.tagName === 'BUTTON' && !ty && el.form) continue;
    let t = norm(el.getAttribute('aria-label') || el.innerText || el.textContent || el.value || '');
    if (el.tagName === 'INPUT' && el.labels && el.labels[0]) t = norm(el.labels[0].innerText);
    if (!t && el.getAttribute('data-value')) t = norm(el.getAttribute('data-value'));
    if (!want.has(t) || PURCHASE.test(t)) continue;
    el.click();
    return t;
  }
  return '';
}
"""


async def _expand_card_form(page) -> bool:
    """Click ONE card-reveal control (exact label, never a purchase) in any
    reachable frame. True when something was clicked."""
    labels = sorted(_EXPANDER_LABELS)
    for fr in _frames(page):
        try:
            hit = await fr.evaluate(_EXPAND_JS, labels)
        except Exception:  # noqa: BLE001
            continue
        if hit and _is_expander_text(str(hit)):
            log.info("vault card: expanded a %r control", str(hit))  # a label, never a value
            return True
    return False


def _host(url: str) -> str:
    try:
        return urlparse(url or "").hostname or ""
    except Exception:  # noqa: BLE001
        return ""


_PAY_IFRAME_JS = r"""
() => {
  const PAY = /stripe|adyen|braintree|checkout\.com|squareup|paypal|recurly|chargebee|cybersource|authorize\.net|worldpay|spreedly|card|payment|elements-inner/i;
  let n = 0;
  document.querySelectorAll('iframe').forEach((f) => {
    const tag = [f.getAttribute('src'), f.getAttribute('name'), f.getAttribute('title'), f.className].join(' ');
    if (!PAY.test(tag)) return;
    const r = f.getBoundingClientRect();
    if (r.width < 2 || r.height < 2) return;   // the hidden controller frame
    try { f.scrollIntoView({block: 'center', inline: 'nearest'}); n += 1; } catch (e) {}
  });
  return n;
}
"""


async def _reveal_payment_frames(page, ms: int = 600) -> int:
    """Scroll every visible payment iframe into view (Stripe renders the
    Payment Element lazily, below the address box) and wait for it to paint.
    Scrolling only: never clicks. Returns how many iframes were scrolled."""
    n = 0
    for fr in _frames(page):
        try:
            n += int(await fr.evaluate(_PAY_IFRAME_JS) or 0)
        except Exception:  # noqa: BLE001
            continue
    if n:
        await _settle(page, ms)
    return n


async def scan(page) -> dict[str, Any]:
    """{has, fields, frames: [(frame, kinds)], unreachable: [hosts]}.

    ``has`` needs a card NUMBER somewhere (an address form's lone zip field
    is not a checkout). ``unreachable`` lists payment iframe hosts the page
    shows that no reachable frame answered for."""
    fields: set[str] = set()
    per: list[tuple[Any, list[str]]] = []
    blocked: list[str] = []
    answered: set[str] = set()
    for fr in _frames(page):
        try:
            r = await fr.evaluate(_CARD_SCAN_JS)
        except Exception:  # noqa: BLE001 — detached / navigating / unreachable frame
            continue
        if not isinstance(r, dict):
            continue
        # A frame that ANSWERED is reachable, fields or not (Stripe's hidden
        # controller frame is not "blocked" just because it has no inputs).
        answered.add(_host(str(r.get("origin") or "")))
        kinds = [k for k in (r.get("fields") or []) if k in FIELDS]
        if kinds:
            per.append((fr, kinds))
            fields.update(kinds)
        blocked.extend(str(h) for h in (r.get("blocked") or []))
    unreachable = sorted({h for h in blocked if h not in answered})
    has = "number" in fields or bool(unreachable)
    return {"has": has, "fields": sorted(fields) if has else [],
            "unreachable": unreachable, "frames": per}


def public_state(st: dict[str, Any]) -> dict[str, Any]:
    """What the pane is told: no frames, no values — just the shape."""
    return {"has": bool(st.get("has")), "fields": list(st.get("fields") or []),
            "unreachable": list(st.get("unreachable") or [])}


def _values(entry: dict[str, Any]) -> dict[str, str]:
    mm = "".join(ch for ch in str(entry.get("exp_month") or "") if ch.isdigit())
    yy = "".join(ch for ch in str(entry.get("exp_year") or "") if ch.isdigit())
    mm = mm.zfill(2)[-2:] if mm else ""
    yyyy = ("20" + yy) if len(yy) == 2 else yy
    return {
        "number": "".join(ch for ch in str(entry.get("card_number") or "") if ch.isdigit()),
        "exp": f"{mm}/{yyyy[-2:]}" if mm and yyyy else "",
        "exp_month": mm, "exp_year": yyyy,
        "cvc": str(entry.get("cvv") or "").strip(),
        "name": str(entry.get("cardholder") or "").strip(),
        "zip": str(entry.get("billing_zip") or "").strip(),
    }


async def _fill_one(fr, kind: str, value: str) -> bool:
    loc = fr.locator(f'[data-neo-card="{kind}"]').first
    try:
        if await loc.count() == 0:
            return False
        tag = (await loc.evaluate("el => el.tagName")) or ""
        if tag.upper() == "SELECT":
            opts = await loc.evaluate(
                "el => Array.from(el.options).map(o => [o.value, o.textContent.trim()])")
            want = {value, value.lstrip("0"), value[-2:]}
            for v, t in opts or []:
                if v in want or t in want or (t[:2].isdigit() and t[:2] == value[-2:].zfill(2)
                                              and kind == "exp_month"):
                    await loc.select_option(value=v, timeout=3000)
                    return True
            return False
        await loc.fill(value, timeout=4000)
        got = await loc.input_value(timeout=2000)
        return bool(got)
    except Exception:  # noqa: BLE001 — never echo the value
        return False


async def fill(page, entry: dict[str, Any]) -> dict[str, Any]:
    """Fill ``entry`` (a REVEALED kind=card vault entry) into the page.

    Returns ONLY booleans per field plus ``unreachable`` hosts. The caller
    drops ``entry`` straight after; nothing here logs, stores or returns a
    PAN, CVC or expiry."""
    out: dict[str, Any] = {"ok": False, "filled": {k: False for k in
                                                   ("number", "exp", "cvc", "name", "zip")},
                           "unreachable": []}
    if page is None or (entry or {}).get("kind") != "card":
        out["error"] = "not_a_card" if page is not None else "not_ready"
        return out
    await _reveal_payment_frames(page)
    st = await scan(page)
    if "number" not in st["fields"]:
        # A collapsed "Card" tab/accordion (often inside the payment iframe
        # itself): reveal the fields once, then look again.
        if await _expand_card_form(page):
            await _settle(page)
            await _reveal_payment_frames(page)
            st = await scan(page)
    out["unreachable"] = st["unreachable"]
    vals = _values(entry)
    try:
        for fr, kinds in st["frames"]:
            for k in kinds:
                # A zip box only counts beside a card field in the same
                # document — never a lone address form's zip.
                if k == "zip" and not (set(kinds) - {"zip"}):
                    continue
                v = vals.get(k) or ""
                if not v:
                    continue
                ok = await _fill_one(fr, k, v)
                slot = "exp" if k in ("exp", "exp_month", "exp_year") else k
                out["filled"][slot] = out["filled"][slot] or ok
        if not out["filled"]["number"]:
            # No number went in (a payment box nobody answered for, OR frames
            # that answered with no field, e.g. a nested OOPIF): go in over CDP.
            got = await cdp_fill(page, vals)
            for slot, ok in got.get("filled", {}).items():
                out["filled"][slot] = out["filled"].get(slot, False) or ok
            if got.get("reached"):
                out["unreachable"] = [h for h in out["unreachable"]
                                      if h not in set(got["reached"])]
            if got.get("via"):
                out["via"] = got["via"]
    finally:
        vals = {}  # noqa: F841 — drop the plaintext
    if out["filled"]["number"]:
        out["unreachable"] = []  # the card went in; leftover hidden frames don't matter
    out["ok"] = out["filled"]["number"] or any(out["filled"].values())
    if not out["ok"]:
        out["error"] = "unreachable_frame" if out["unreachable"] else "no_field"
    return out


async def _settle(page, ms: int = 700) -> None:
    try:
        await page.wait_for_timeout(ms)
    except Exception:  # noqa: BLE001
        pass


# --------------------------------------------------------------- CDP path
#
# Reaching an OOPIF without Playwright's frame tree: the page's own CDP
# session auto-attaches to its iframe targets (non-flat, so every message to
# a child goes through Target.sendMessageToTarget on THIS session — the only
# shape Playwright's CDPSession can address), and each child is scanned and
# filled like a frame. Values ride the DevTools pipe only (as with any
# Playwright fill) and are never logged or returned.

_CDP_FOCUS_JS = r"""
((kind) => {
  const el = document.querySelector('[data-neo-card="' + kind + '"]');
  if (!el || el.tagName === 'SELECT') return false;
  try { el.scrollIntoView({block: 'center'}); } catch (e) {}
  el.focus();
  try { el.select(); } catch (e) {}
  if (el.value) { el.value = ''; el.dispatchEvent(new Event('input', {bubbles: true})); }
  return document.activeElement === el;
})(%s)
"""
_CDP_HAS_VALUE_JS = r"""
((kind) => {
  const el = document.querySelector('[data-neo-card="' + kind + '"]');
  if (!el) return false;
  el.dispatchEvent(new Event('change', {bubbles: true}));
  el.blur();
  return !!(el.value && el.value.length);
})(%s)
"""


class _ChildSessions:
    """Non-flat CDP child sessions on one page session. Nested OOPIFs (an
    iframe inside the Stripe iframe, in yet another process) attach on their
    PARENT child's session; ``parent`` records that chain so a message to a
    grandchild is wrapped in Target.sendMessageToTarget once per hop, and the
    grandchild's replies are unwrapped the same way."""

    def __init__(self, cdp) -> None:
        import asyncio
        self.cdp = cdp
        self.targets: dict[str, dict] = {}   # sessionId -> targetInfo
        self.parent: dict[str, str] = {}     # child sessionId -> parent sessionId
        self.armed: set[str] = set()         # children asked to auto-attach their own
        self._next = 0
        self._waiting: dict[tuple[str, int], "asyncio.Future"] = {}
        cdp.on("Target.attachedToTarget", lambda ev: self._attached(ev, None))
        cdp.on("Target.receivedMessageFromTarget", lambda ev: self._message(ev))

    def _attached(self, ev: dict, via: str | None) -> None:
        info = (ev or {}).get("targetInfo") or {}
        sid = (ev or {}).get("sessionId")
        if sid and info.get("type") == "iframe":
            self.targets[sid] = info
            if via:
                self.parent[sid] = via

    def _message(self, ev: dict, via: str | None = None) -> None:
        import json as _json
        sid = (ev or {}).get("sessionId")
        try:
            msg = _json.loads((ev or {}).get("message") or "{}")
        except Exception:  # noqa: BLE001
            return
        method = msg.get("method")
        if method == "Target.attachedToTarget":      # a nested OOPIF under ``sid``
            self._attached(msg.get("params") or {}, sid)
            return
        if method == "Target.receivedMessageFromTarget":   # a grandchild's reply
            self._message(msg.get("params") or {}, sid)
            return
        fut = self._waiting.pop((sid, msg.get("id")), None)
        if fut is not None and not fut.done():
            fut.set_result(msg)

    async def send(self, sid: str, method: str, params: dict | None = None,
                   timeout: float = 5.0) -> dict:
        import asyncio
        import json as _json
        self._next += 1
        mid = self._next
        fut = asyncio.get_event_loop().create_future()
        self._waiting[(sid, mid)] = fut
        payload = _json.dumps({"id": mid, "method": method, "params": params or {}})
        hop, target = sid, None
        chain = []
        while hop in self.parent:                    # innermost -> outermost
            chain.append(hop)
            hop = self.parent[hop]
        # ``hop`` is now the top-level child session the page session can address.
        for inner in chain:
            self._next += 1
            payload = _json.dumps({"id": self._next, "method": "Target.sendMessageToTarget",
                                   "params": {"sessionId": inner, "message": payload}})
        await self.cdp.send("Target.sendMessageToTarget", {"sessionId": hop, "message": payload})
        try:
            msg = await asyncio.wait_for(fut, timeout)
        finally:
            self._waiting.pop((sid, mid), None)
        if "error" in msg:
            raise RuntimeError(str((msg.get("error") or {}).get("message") or "cdp error")[:120])
        return msg.get("result") or {}

    async def arm_nested(self) -> None:
        """Ask every known child to auto-attach ITS iframes (repeat until no
        new target appears, bounded)."""
        import asyncio
        for _ in range(3):
            fresh = [sid for sid in list(self.targets) if sid not in self.armed]
            if not fresh:
                return
            for sid in fresh:
                self.armed.add(sid)
                try:
                    await self.send(sid, "Target.setAutoAttach", {
                        "autoAttach": True, "waitForDebuggerOnStart": False, "flatten": False},
                        timeout=2.0)
                except Exception:  # noqa: BLE001
                    pass
            await asyncio.sleep(0.4)

    async def evaluate(self, sid: str, expr: str):
        r = await self.send(sid, "Runtime.evaluate",
                            {"expression": expr, "returnByValue": True, "awaitPromise": True})
        if r.get("exceptionDetails"):
            return None
        return (r.get("result") or {}).get("value")


async def _open_cdp(page):
    try:
        return await page.context.new_cdp_session(page)
    except Exception:  # noqa: BLE001 — not Chromium / page gone
        return None


async def cdp_fill(page, vals: dict[str, str], *, attach_wait_s: float = 1.5) -> dict[str, Any]:
    """Fill card fields in the page's cross-origin iframe TARGETS over CDP.

    ``vals`` is :func:`_values` output. Returns ``{"filled": {slot: bool},
    "reached": [hosts], "via": "cdp"|None}``. Never presses anything: the
    only input is focus + ``Input.insertText`` into a field this module
    itself marked as a card field. Never raises."""
    import asyncio
    out: dict[str, Any] = {"filled": {k: False for k in ("number", "exp", "cvc", "name", "zip")},
                           "reached": [], "via": None}
    cdp = await _open_cdp(page)
    if cdp is None:
        return out
    kids = _ChildSessions(cdp)
    try:
        try:
            await cdp.send("Target.setAutoAttach", {"autoAttach": True,
                                                    "waitForDebuggerOnStart": False,
                                                    "flatten": False})
        except Exception:  # noqa: BLE001
            return out
        deadline = asyncio.get_event_loop().time() + attach_wait_s
        while asyncio.get_event_loop().time() < deadline:
            await asyncio.sleep(0.15)
            if kids.targets:
                await asyncio.sleep(0.25)  # siblings attach in a burst
                break
        await kids.arm_nested()
        import json as _json
        scan_expr = "(" + _CARD_SCAN_JS.strip() + ")()"
        for sid, info in list(kids.targets.items()):
            try:
                if await kids.evaluate(sid, "(" + _PAY_IFRAME_JS.strip() + ")()"):
                    await asyncio.sleep(0.4)
                r = await kids.evaluate(sid, scan_expr)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(r, dict):
                continue
            out["reached"].append(_host(str(info.get("url") or r.get("origin") or "")))
            kinds = [k for k in (r.get("fields") or []) if k in FIELDS]
            if "number" not in kinds:
                # The "Card" row of a collapsed accordion lives in this
                # iframe too: reveal it (exact label, never a purchase).
                try:
                    hit = await kids.evaluate(sid, "(" + _EXPAND_JS.strip() + ")("
                                              + _json.dumps(sorted(_EXPANDER_LABELS)) + ")")
                except Exception:  # noqa: BLE001
                    hit = ""
                if hit and _is_expander_text(str(hit)):
                    await asyncio.sleep(0.6)
                    try:
                        r2 = await kids.evaluate(sid, scan_expr)
                    except Exception:  # noqa: BLE001
                        r2 = None
                    if isinstance(r2, dict):
                        kinds = [k for k in (r2.get("fields") or []) if k in FIELDS]
            for k in kinds:
                if k == "zip" and not (set(kinds) - {"zip"}):
                    continue
                v = vals.get(k) or ""
                if not v:
                    continue
                slot = "exp" if k in ("exp", "exp_month", "exp_year") else k
                if out["filled"].get(slot):
                    continue
                try:
                    if not await kids.evaluate(sid, _CDP_FOCUS_JS % _json.dumps(k)):
                        continue
                    await kids.send(sid, "Input.insertText", {"text": v})
                    ok = bool(await kids.evaluate(sid, _CDP_HAS_VALUE_JS % _json.dumps(k)))
                except Exception:  # noqa: BLE001 — never echo the value
                    ok = False
                out["filled"][slot] = ok
                if ok:
                    out["via"] = "cdp"
        return out
    finally:
        try:
            await cdp.send("Target.setAutoAttach", {"autoAttach": False,
                                                    "waitForDebuggerOnStart": False,
                                                    "flatten": False})
        except Exception:  # noqa: BLE001
            pass
        try:
            await cdp.detach()
        except Exception:  # noqa: BLE001
            pass
