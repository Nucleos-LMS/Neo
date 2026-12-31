"""Native-app sign-in handoff for the iOS shell (Apple M1b).

Why: Google refuses OAuth inside an embedded WebView, and a Capacitor shell
opens any off-host page (accounts.google.com, login.microsoftonline.com) in
Safari-the-app, which has its OWN cookie jar. So the iOS app runs the provider
sign-in in an ASWebAuthenticationSession (the system auth sheet) and the
session has to be HANDED BACK to the app's WebView afterwards.

The handoff, all on this instance's own origin:

  1. WebView  POST /auth/native/begin        -> a nonce made and signed here,
                                                remembered on the WEBVIEW's
                                                session cookie, and the address
                                                scheme this one attempt answers on
  2. Auth sheet GET /auth/<p>/native-start?n=<nonce>
                                             -> ordinary OAuth dance, inside
                                                the sheet's cookie jar
  3. Callback (inside the sheet) mints a SHORT-LIVED signed code naming the
     signed-in user + that nonce, and shows a page that names the account. Its
     button goes to neo-<random>://auth/complete?code=..&iss=<this server>,
     which only the sheet the app opened for this attempt is waiting for.
  4. WebView  GET /auth/native/redeem?code=..
                                             -> accepted ONLY when the code's
                                                nonce equals the one on THIS
                                                WebView's session (popped, so
                                                single use). Signs the WebView in.

Two people can be tricked, and each has a lock:

* Being signed in as somebody else: a code can never be redeemed in a WebView
  that did not begin that very sign-in (the nonce).
* Finishing a sign-in somebody else began. The link in step 2 can be sent to
  anyone, and the beginner holds the matching WebView, so the code must never
  reach them. Any app may claim a fixed scheme such as neo://. So the scheme is
  made here for each attempt, cannot be guessed or chosen, and dies with the
  attempt in ATTEMPT_MAX_AGE seconds. An iPhone or iPad app has to list its
  schemes when it is built, so none can be listening on this one, and in an
  ordinary browser the button leads nowhere. Other systems let a program claim
  a scheme while it runs, so there the address is not given out at all.

A hostile app ON the phone can do more: begin an attempt itself and open its own
sheet. iOS gives an answer to the app that opened the sheet, whatever the
scheme. Only an https address on a domain Neo's app is signed for is different:
iOS lets no other app wait there (iOS 17.4 and later). So an app that has such
an address sends it when it begins (RETURN_TO_HEADER). If it is one of
return_addresses(), the attempt is of that kind, sealed in the nonce, and its
answer goes to that address and nowhere else, behind "#", which a browser does
not send to the host. An app too old for it cannot prove that it is Neo, so as
long as those are served (NEO_APP_RETURN=any, the default) a hostile app can say
it is one. NEO_APP_RETURN=https refuses them, and closes that.

Fails closed: no session secret, a stale/forged code or a nonce mismatch all
end on the sign-in page, never on a signed-in session.
"""
from __future__ import annotations

import functools
import hashlib
import hmac
import html
import logging
import os
import re
import secrets
import time
from typing import Any
from urllib.parse import urlencode

log = logging.getLogger(__name__)

# Appended to the WKWebView user agent by capacitor.config.ts (ios.appendUserAgent).
NATIVE_IOS_UA = "NeoApp-iOS"
# Sent by a page that waits on the scheme it is given. Any other page is an old
# copy that waits on neo://: it is refused at once, and loads the current script.
APP_RETURN_HEADER = "x-neo-app-return"
# The https address Neo's app is signed for, sent by the page when the app has one.
RETURN_TO_HEADER = "x-neo-app-return-to"
# No address is built in: whoever signs an app for one names it in
# NEO_APP_RETURN_ADDRESS. Its host serves one static file and no code reaches it.
# The app waits at this path and no other; only the host is its own.
_RETURN_RE = re.compile(r"https://[a-z0-9.-]+/neo-app/return")
CODE_MAX_AGE = 180          # seconds between the provider callback and redeem
ATTEMPT_MAX_AGE = 15 * 60   # seconds between beginning and the provider callback
NONCE_KEY = "native_auth_nonce"
HANDOFF_KEY = "native_handoff"
_SALT = "neo-native-auth-v1"
APP_TOO_OLD = "app_too_old"
# "h<which address>-" when it answers on https, random, time begun, seal over all
_NONCE_RE = re.compile(r"(?:h([0-9a-f]{16})-)?[0-9a-f]{32}([0-9a-f]{8})[0-9a-f]{40}")
USER_KEYS = ("email", "name", "provider", "user_id", "role")


def is_native_ios(request: Any) -> bool:
    try:
        return NATIVE_IOS_UA in (request.headers.get("user-agent") or "")
    except Exception:  # noqa: BLE001
        return False


def _seal(what: str, value: str) -> str:
    """40 hex characters only this server can make, or "" without a secret."""
    secret = os.environ.get("VULCAN_SESSION_SECRET") or ""
    if not secret:
        return ""
    return hmac.new(secret.encode(), f"{_SALT}:{what}:{value}".encode(),
                    hashlib.sha256).hexdigest()[:40]


def https_only() -> bool:
    """Has this server's owner turned the older kind of answer off? Anything
    but the two known words counts as yes: a typing error must not reopen it."""
    return (os.environ.get("NEO_APP_RETURN") or "any").strip().lower() != "any"


def return_addresses() -> list[str]:
    raw = os.environ.get("NEO_APP_RETURN_ADDRESS") or ""
    return list(_known(raw))


@functools.lru_cache(maxsize=4)
def _known(raw: str) -> tuple[str, ...]:
    asked = [p.strip() for p in raw.split(",") if p.strip()]
    good = tuple(a for a in asked if _RETURN_RE.fullmatch(a))
    if len(good) < len(asked):
        log.warning("NEO_APP_RETURN_ADDRESS: %d of %d addresses cannot be used and are left out",
                    len(asked) - len(good), len(asked))
    return good


def return_to(asked: str | None) -> str:
    """The address the app says it is signed for, if this server knows it. What
    was asked for is only ever compared: a hostile app would name its own."""
    return next((a for a in return_addresses() if a == asked), "")


def _mark(address: str) -> str:
    return hashlib.sha256(address.encode()).hexdigest()[:16]


def new_nonce(now: float | None = None, to: str = "") -> str:
    """One attempt, answering at ``to`` (from return_to) or on its own scheme.
    "" when this server has no session secret."""
    n = f"h{_mark(to)}-" if to else ""
    n += secrets.token_hex(16) + format(int(time.time() if now is None else now), "08x")
    seal = _seal("nonce", n)
    return n + seal if seal else ""


def valid_nonce(n: str | None, max_age: int = ATTEMPT_MAX_AGE) -> bool:
    """Made here, and not older than ``max_age``."""
    m = _NONCE_RE.fullmatch(n) if isinstance(n, str) else None
    if not m or not 0 <= int(time.time()) - int(m.group(2), 16) <= max_age:
        return False
    seal = _seal("nonce", n[:-40])
    return bool(seal) and hmac.compare_digest(seal, n[-40:])


def callback_scheme(nonce: str) -> str:
    """The address scheme one attempt answers on."""
    return "neo-" + _seal("scheme", nonce)


def answer_target(nonce: str) -> str:
    """Where one attempt's answer goes: its https address, or its scheme. "" when
    that is not allowed (any more) on this server."""
    m = _NONCE_RE.fullmatch(nonce)
    if m and m.group(1):
        return next((a for a in return_addresses() if _mark(a) == m.group(1)), "")
    return "" if https_only() else callback_scheme(nonce)


def target_json(target: str) -> dict[str, str]:
    """What the page is told to wait for."""
    return {"callback_url" if target.startswith("https://") else "callback_scheme": target}


def new_scheme() -> str:
    """The same for a connection, which has no nonce (native_return.py)."""
    return "neo-" + secrets.token_hex(20)


def _serializer():
    secret = os.environ.get("VULCAN_SESSION_SECRET") or ""
    if not secret:
        return None
    from itsdangerous import URLSafeTimedSerializer
    return URLSafeTimedSerializer(secret, salt=_SALT)


def mint_code(user: dict[str, Any], nonce: str) -> str | None:
    s = _serializer()
    if s is None or not valid_nonce(nonce) or not answer_target(nonce) or not (user or {}).get("email"):
        return None
    return s.dumps({"u": {k: user.get(k) for k in USER_KEYS}, "n": nonce})


def _app_url(target: str, request: Any, **answer: str) -> str:
    """``iss`` names this server: an app that knows several servers refuses an
    answer from one it did not ask, or a hostile server could send the sheet
    here and be given a code for the person's account on this one."""
    host = (request.headers.get("host") or "").lower()
    said = urlencode({**answer, "iss": "https://" + host})
    return f"{target}#{said}" if target.startswith("https://") else f"{target}://auth/complete?{said}"


def callback_url(code: str, nonce: str, request: Any) -> str:
    """Where the auth sheet hands a sign-in's code to the app."""
    return _app_url(answer_target(nonce), request, code=code)


def return_url(path: str, target: str, request: Any) -> str:
    """Where the auth sheet hands a connection's callback back to the app
    (neo/web/native_return.py)."""
    return _app_url(target, request, **{"return": path})


def app_device(request: Any) -> str:
    """Can this browser be the app's sign-in sheet? "yes" for an iPhone or
    iPad, "ask" for an iPad that calls itself a Mac (the page looks closer),
    "no" for everything else."""
    ua = request.headers.get("user-agent") or ""
    if re.search(r"\b(iPhone|iPad|iPod)\b", ua):
        return "yes"
    return "ask" if "Macintosh" in ua else "no"


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>{title}</title>
<link rel="stylesheet" href="/static/oauth-finish.css">{script}</head>
<body><main class="finish-card">
<h1 class="finish-heading">{title}</h1>
<div class="finish-body">{body}</div>
<div class="finish-actions">{action}</div>
</main></body></html>"""
_ELSEWHERE = ("<p>This can only be finished in the Neo app on an iPhone or iPad. "
              "Nothing was handed over.</p><p>If someone sent you this link, close this page.</p>")


def _page(title: str, body: str, action: str = "", script: str = "", status: int = 200):
    from starlette.responses import HTMLResponse
    return HTMLResponse(_PAGE.format(title=title, body=body, action=action, script=script),
                        status_code=status,
                        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})


def elsewhere_page():
    return _page("Open this in the Neo app", _ELSEWHERE, status=400)


def expired_page():
    return _page("This sign-in took too long",
                 "<p>Go back to the Neo app and start again.</p>", status=400)


def finish_page(request: Any, what: str, url: str, more: str = ""):
    """The last step in the sheet: say whose account this is about (``what``,
    already HTML) and hand ``url`` to the app on a tap."""
    device = app_device(request)
    if device == "no":
        return elsewhere_page()
    body = (f"<p>{what}</p>{more}<p>Continue only if that is you and you started this in the Neo app. "
            "If someone sent you this link, close this page.</p>")
    link = html.escape(url)
    if device == "yes":
        return _page("Finish in the Neo app", body,
                     f'<a class="finish-btn" href="{link}">Continue in Neo</a>')
    return _page("Finish in the Neo app", body,
                 f'<a class="finish-btn" data-app-href="{link}" hidden>Continue in Neo</a>'
                 f'<div class="finish-body" data-elsewhere hidden>{_ELSEWHERE}</div>',
                 '<script src="/static/js/app-return.js" defer></script>')


def redeem_code(code: str | None, session_nonce: str | None,
                max_age: int = CODE_MAX_AGE) -> dict[str, Any] | None:
    """The user dict the code names, or None (stale, forged, wrong nonce)."""
    s = _serializer()
    if s is None or not code or not valid_nonce(session_nonce, ATTEMPT_MAX_AGE + CODE_MAX_AGE):
        return None
    try:
        data = s.loads(code, max_age=max_age)
    except Exception:  # noqa: BLE001 — BadSignature / SignatureExpired / junk
        return None
    if not isinstance(data, dict):
        return None
    n = data.get("n")
    if not isinstance(n, str) or not hmac.compare_digest(n, session_nonce or ""):
        return None
    u = data.get("u")
    if not isinstance(u, dict) or not u.get("email"):
        return None
    return {k: u.get(k) for k in USER_KEYS}
