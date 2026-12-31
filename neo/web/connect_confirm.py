"""Ask whose Neo a new connection goes to, before anything is taken.

THE FAULT. The one-time ``state`` proves that the browser that finishes a
connection is the browser that began it. It does not prove that the PERSON
knows whose Neo that browser is signed in to. A hostile phone app can sign the
system sign-in sheet in to Neo as the attacker and open a Connect address in it.
The person sees only the service's own page, agrees, and their service was kept
in the attacker's account. The same session at start and finish is no proof.

THE RULE, for every service, in one place in front of the callback routes: a
callback that would store a connection first shows a page with the service, the
Neo account and the server, and does nothing until the person presses Connect.
It asks BEFORE the service's one-time code is exchanged, so until the yes there
is no token to use, keep or revoke. "Don't connect" burns the attempt; no answer
lets it lapse.

The answer
  * is a form post to the same address, so it needs no route of its own;
  * is looked up by a random token, taken in one step (used once) and dead
    after ASK_SECONDS;
  * counts only from the browser that was shown the page (a cookie per question,
    HttpOnly, SameSite=Strict) and for the account the page named;
  * is refused from another site, from a frame (the page cannot be framed), and
    from a Neo turn.

The iPhone and iPad app has already asked, in the sign-in sheet, by the time its
WebView opens the callback (native_return.py): that page says the same, and the
code reaches the app only through its button. The button's address carries that
yes (``allow``): a random token, good once, for that exact address and account.
So the person is not asked twice, and a page that was only seen is not a yes.

WHAT IT DOES NOT STOP. Somebody who presses Connect without reading. A hostile
app that shows the pages in its own web view can press for them, but there it
sees the service's password too.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import logging
import re
import secrets
from types import SimpleNamespace
from urllib.parse import parse_qs, quote, urlsplit

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request
from starlette.responses import HTMLResponse

from . import oauth_state
from .oauth_state_cache import OAuthStateCache

log = logging.getLogger(__name__)

ASK_SECONDS = 5 * 60
_MAX_BODY = 4096
CONFIRMED = "neo.connect_confirmed"
_YES = re.compile(r"(.*)&neo_yes=([A-Za-z0-9_-]{32})", re.S)
# "$" in a route's pattern also accepts one line feed at the end.
_CALLBACK = re.compile(r"/(?:auth|connections)/([^/]+)/callback\n?")
# These two also sign people in to Neo; only a connect of theirs is asked about.
_SIGN_IN = ("google", "microsoft")
_POLICY = ("default-src 'none'; style-src 'self'; img-src 'self'; form-action 'self'; "
           "frame-ancestors 'none'; base-uri 'none'")
_HEADERS = {"Cache-Control": "no-store", "X-Frame-Options": "DENY",
            "Content-Security-Policy": _POLICY, "Referrer-Policy": "same-origin"}


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _email(session) -> str:
    user = (session or {}).get("user")
    return str((user.get("email") if isinstance(user, dict) else "") or "").strip().lower()


def _store(app) -> OAuthStateCache:
    """Where questions wait. Never "no store, so do not ask"."""
    cache = getattr(getattr(app.state, "oauth", None), "cache", None)
    if hasattr(cache, "_pop"):
        return cache
    own = getattr(app.state, "connect_confirm_store", None)
    if own is None:
        own = app.state.connect_confirm_store = OAuthStateCache()
    return own


def _slug(path: str) -> str:
    m = _CALLBACK.fullmatch(path)
    return m.group(1) if m else ""


def _held(session, state: str) -> bool:
    """Would the callback accept this state from this browser and account? If
    not it refuses by itself, and a question would only mislead."""
    rings = (session or {}).get(oauth_state.SESSION_KEY)
    me = oauth_state._who(session)
    return any(isinstance(e, (list, tuple)) and len(e) == 3 and e[0] == state and e[2] == me
               for ring in (rings.values() if isinstance(rings, dict) else ())
               for e in (ring if isinstance(ring, list) else ()))


async def google_connect(request: Request) -> dict | None:
    """The connect this Google callback belongs to, or None for a plain sign-in.
    The same choice as provider_callback in routes/auth.py, without using it up."""
    state = request.query_params.get("state")
    cache = getattr(getattr(request.app.state, "oauth", None), "cache", None)
    record = None
    if cache is not None and state:
        try:
            record = json.loads(await cache.get("_connect_google_" + state) or "null")
        except Exception:  # noqa: BLE001 - unreadable: the slot decides; the route checks again
            record = None
    slot = request.session.get("google_connect")
    if isinstance(record, dict):
        return record
    if isinstance(slot, dict) and (not slot.get("state") or slot.get("state") == state):
        return slot
    return None


def describe(slug: str, who: str, connect: dict | None = None) -> SimpleNamespace:
    """What the person is told: the service's name, where they agreed, the
    account they were to choose there, and whether everyone here will share it."""
    from neo.core import connections, integrations_registry as reg
    from neo.domain import app_auth
    from . import org_connection_gate as gate
    said = SimpleNamespace(name=slug, at="", account="", shared=False)
    try:
        if connect is not None:
            from .routes import auth
            slug = str(connect.get("slug") or "")
            cfg = auth.GOOGLE_CONNECT_TARGETS.get(slug) or {}
            said.name = "Google"
            said.at = "accounts.google.com"
            said.account = str(cfg.get("expected_account") or connect.get("hint") or "")
            said.shared = bool(cfg) and not cfg.get("per_user")
            return said
        row = reg.get_integration(slug, viewer=who)
        spec = app_auth.oauth_record(slug, viewer=who)
        said.name = str((spec or {}).get("display_name") or getattr(row, "display_name", "") or slug)
        if spec:    # a person here chose this name; the address is what counts
            said.at = urlsplit(str(spec["oauth"].get("authorize_url") or "")).hostname or ""
        mode = str(getattr(row, "identity_mode", "") or "")
        said.shared = gate.is_org_row(row) or (mode == "split" and connections.is_primary(who))
    except Exception:  # noqa: BLE001 - the question is asked with what is known
        log.warning("connect_confirm: %s could not be described", slug, exc_info=True)
    return said


def server_name(request: Request) -> str:
    return urlsplit(oauth_state.public_origin(request)).netloc or "this server"


def sentence(said: SimpleNamespace, who: str, server: str) -> str:
    """The one sentence both pages use (HTML)."""
    account = f" account <b>{html.escape(said.account)}</b>" if said.account else " account you just chose"
    return (f"This connects the {html.escape(said.name)}{account} to Neo for "
            f"<b>{html.escape(who)}</b> on {html.escape(server)}.")


def shared_note(said: SimpleNamespace) -> str:
    return ("<p>Everyone in that Neo organization shares this connection.</p>" if said.shared else "")


_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex">
<title>{title}</title>
<link rel="stylesheet" href="/static/oauth-finish.css"></head>
<body><main class="finish-card">
<h1 class="finish-heading">{title}</h1>
<div class="finish-body">{body}</div>
<div class="finish-actions">{action}</div>
</main></body></html>"""
_BACK = '<a class="finish-btn" href="/app">Back to Neo</a>'


def _page(title: str, body: str, action: str = _BACK, status: int = 200) -> HTMLResponse:
    return HTMLResponse(_PAGE.format(title=html.escape(title, quote=False), body=body, action=action),
                        status_code=status, headers=_HEADERS)


def _refuse(why: str, status: int = 400) -> HTMLResponse:
    return _page("Nothing was connected", f"<p>{why}</p>", status=status)


_AGAIN = "Go back to Neo and press Connect again."


def _cookie(token: str) -> str:
    return "__Host-neo-ask-" + _hash(token)[:16]


async def allow(app, path: str, who: str) -> str:
    """The address for the button in the app's sign-in sheet: ``path`` (with its
    query) plus the yes that pressing it gives."""
    token = secrets.token_urlsafe(24)
    await _store(app).set("_connect_ok_" + _hash(token), f"{_hash(path)} {who.strip().lower()}", ASK_SECONDS)
    return f"{path}&neo_yes={token}"


class ConnectConfirmMiddleware:
    """Innermost: right in front of the routes, behind the session, the sign-out
    guard, the turn token and the way back to the app."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        slug = _slug(scope.get("path") or "") if scope["type"] == "http" else ""
        if not slug or scope["method"] not in ("GET", "POST"):
            return await self.app(scope, receive, send)
        request = Request(scope, receive)
        if scope["method"] == "POST":
            return await self._answer(request, slug, scope, receive, send)
        ask = await self._question(request, slug)
        if ask is True:
            scope = {**scope, CONFIRMED: True}
        elif ask is not None:
            return await ask(scope, receive, send)
        await self.app(scope, receive, send)

    async def _question(self, request: Request, slug: str):
        """The page to show; True when the yes was already given; None when this
        callback cannot store a connection."""
        q, who = request.query_params, _email(request.session)
        if not who or not (q.get("code") or q.get("installation_id")):
            return None
        connect = None
        if slug == "google":
            connect = await google_connect(request)
            if connect is None:
                return None
            starter = str(connect.get("user") or "").strip().lower()
            if starter and starter != who:
                await _burn(request, slug, q.get("state"))
                return _refuse("You are signed in to Neo as somebody else than when this began. " + _AGAIN)
        elif slug in _SIGN_IN or not _held(request.session, q.get("state") or ""):
            return None
        path, query = request.scope["path"], request.scope["query_string"].decode("latin-1")
        store = _store(request.app)
        pressed = _YES.fullmatch(query)
        if pressed:
            query = pressed.group(1)
            if store._pop("_connect_ok_" + _hash(pressed.group(2))) == f"{_hash(f'{path}?{query}')} {who}":
                return True
        said = await run_in_threadpool(describe, slug, who, connect)
        token, proof = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        await store.set("_connect_ask_" + _hash(token), json.dumps(
            {"path": path, "query": query, "who": who, "proof": _hash(proof), "name": said.name}), ASK_SECONDS)
        at = f"<p>You gave your permission at {html.escape(said.at)}.</p>" if said.at else ""
        body = (f"<p>{sentence(said, who, server_name(request))}</p>{at}{shared_note(said)}"
                "<p>Is that your own Neo account? If not, or if you did not start this yourself, "
                "press Don't connect: whoever has that account could use what you connect.</p>")
        form = (f'<form method="post" action="{html.escape(quote(path))}" class="finish-ask">'
                f'<input type="hidden" name="ask" value="{token}">'
                '<button class="finish-btn" name="answer" value="yes">Connect</button>'
                '<button class="finish-btn finish-btn-secondary" name="answer" value="no">'
                "Don't connect</button></form>")
        page = _page(f"Connect {said.name} to this Neo account?", body, form)
        page.set_cookie(_cookie(token), proof, max_age=ASK_SECONDS, path="/",
                        secure=True, httponly=True, samesite="strict")
        log.info("connect_confirm: asking slug=%s", slug)
        return page

    async def _answer(self, request: Request, slug: str, scope, receive, send):
        from .origin_guard import origin_ok
        from .turn_auth import from_turn
        h, who = request.headers, _email(request.session)
        if not who:
            page = _refuse("You are not signed in to Neo in this browser.", 401)
        elif from_turn(request.session.get("user")):
            page = _refuse("Only a person can answer this.", 403)
        elif not h.get("origin") or not origin_ok(h) \
                or h.get("sec-fetch-site", "same-origin") != "same-origin":
            page = _refuse("The answer did not come from Neo's own page. " + _AGAIN, 403)
        else:
            page = None
        form = await _form(request) if page is None else {}
        token = form.get("ask", "")
        if page is None and not token:
            page = _refuse(_AGAIN)
        if page is not None:
            return await page(scope, receive, send)

        name, raw = _cookie(token), _store(request.app)._pop("_connect_ask_" + _hash(token))
        ask = json.loads(raw) if raw else None
        if ask is None:
            page = _refuse("This question was already answered, or it waited too long. " + _AGAIN)
        elif not hmac.compare_digest(ask["proof"], _hash(request.cookies.get(name, ""))) \
                or ask["path"] != scope["path"]:
            page = _refuse("This question was shown in another browser. " + _AGAIN, 403)
        elif ask["who"] != who:
            page = _refuse("You are signed in to Neo as somebody else than when this was asked. " + _AGAIN, 403)
        elif form.get("answer") != "yes":
            back = Request({**scope, "query_string": ask["query"].encode("latin-1")})
            await _burn(back, slug, back.query_params.get("state"))
            log.info("connect_confirm: declined slug=%s", slug)
            page = _refuse(f"Neo took nothing from {html.escape(ask['name'])} and kept nothing. "
                           f"{html.escape(ask['name'])} may still list Neo among the apps you allowed; "
                           "you can remove it there.", 200)

        async def _send(message):
            if message["type"] == "http.response.start":    # the question's cookie has done its work
                gone = f"{name}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Strict"
                message = {**message, "headers": [*(message.get("headers") or []),
                                                  (b"set-cookie", gone.encode())]}
            await send(message)

        if page is not None:
            return await page(scope, receive, _send)
        log.info("connect_confirm: agreed slug=%s", slug)
        sent = False

        async def _empty():
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": b"", "more_body": False}

        await self.app({**scope, "method": "GET", "query_string": ask["query"].encode("latin-1"),
                        "headers": [(k, v) for k, v in scope["headers"]
                                    if k.lower() not in (b"content-length", b"content-type", b"origin")],
                        CONFIRMED: True}, _empty, _send)


async def _form(request: Request) -> dict[str, str]:
    body = b""
    async for part in request.stream():
        body += part
        if len(body) > _MAX_BODY:
            return {}
    try:
        got = parse_qs(body.decode("ascii"), max_num_fields=8)
    except ValueError:
        return {}
    return {k: v[0] for k, v in got.items() if len(v) == 1}


async def _burn(request: Request, slug: str, state: str | None) -> None:
    """Forget the attempt, so the code in its address can no longer be used here."""
    if not state:
        return
    session = request.session
    rings = session.get(oauth_state.SESSION_KEY)
    if isinstance(rings, dict):
        session[oauth_state.SESSION_KEY] = {
            k: [e for e in ring if not (isinstance(e, (list, tuple)) and e and e[0] == state)]
            for k, ring in rings.items() if isinstance(ring, list)}
    marker = f"_state_{slug}_{state}"
    session.pop(marker, None)
    slot = session.get("google_connect")
    if slug == "google" and isinstance(slot, dict) and slot.get("state") in (None, "", state):
        session.pop("google_connect", None)
    for store, keys in ((getattr(getattr(request.app.state, "oauth", None), "cache", None),
                         (marker, "_connect_google_" + state)),
                        (getattr(request.app.state, "pkce_store", None), (f"_pkce_{slug}_{state}",))):
        for key in keys if store is not None else ():
            try:
                await store.delete(key)
            except Exception:  # noqa: BLE001 - the session no longer holds the state either way
                log.warning("connect_confirm: %s not cleared", slug, exc_info=True)
