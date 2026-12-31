"""Bring a connection sign-in back to the app that started it.

The iPhone and iPad app shows its pages in a WebView with its own cookies.
A service's sign-in page runs in the system sign-in sheet, which has other
cookies. So the service used to send the person back to a browser that Neo did
not know, and the connection ended in "not signed in" or "state mismatch".

One path for every service, with nothing about any of them in it:

  1. The app asks for the start page itself, with ``X-Neo-App-Return: 1``. The
     start route does what it always does (who may connect, the one-time
     ``state`` in THIS session). Its redirect to the service is given to the app
     as JSON, and the state is noted here as "started in the app" by this
     person. Only a signed-in person's connection is noted, never a sign-in
     to Neo itself.
  2. The sheet opens the service's page. The service sends the sheet to Neo's
     ordinary callback address. That browser does not hold the state, and the
     state was started in the app: a page names the Neo account the service is
     being connected to, and its button hands the same address to the app as
     ``neo-<random>://auth/complete?return=<path>&iss=<this server>``. Nothing
     is exchanged or stored for the sheet. The service's page can be sent to
     somebody else, so the scheme is made for this one attempt and no other app
     can be waiting on it (neo/web/native_auth.py says why), and it is a tap
     and not a redirect so they see whose account it is.
  3. The app opens that path in its WebView, where the ordinary callback checks
     the state against the session that made it.

An app that is signed for an https address says so, and then the answer goes
there (``https://<address>#return=<path>&iss=<this server>``). native_auth.py
says why, and what NEO_APP_RETURN=https refuses.

The state check is unchanged, so an answer to somebody else's sign-in is
refused exactly as before. Each note works once and for 30 minutes.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from urllib.parse import parse_qs, urlparse

from starlette.concurrency import run_in_threadpool
from starlette.requests import Request

from . import connect_confirm, native_auth
from .oauth_state import SESSION_KEY, TTL_SECONDS

log = logging.getLogger(__name__)

HEADER = native_auth.APP_RETURN_HEADER.encode()
TO_HEADER = native_auth.RETURN_TO_HEADER.encode()
_MAX_STATE = 2048
# The addresses that start a connection (CONNECT_PATH in nativeAuth.ts). A
# sign-in to Neo has its own way back, bound to the app's nonce: native_auth.py.
_CONNECT = re.compile(r"/auth/[^/]+/(start|connect/[^/]+)/?")

def _key(state: str) -> str:
    return "_app_return_" + hashlib.sha256(state.encode()).hexdigest()


def _state_of(query: str) -> str:
    vals = parse_qs(query).get("state") or [""]
    return vals[0] if len(vals) == 1 and len(vals[0]) <= _MAX_STATE else ""


def _holds(session, state: str) -> bool:
    """Did this session start the sign-in ``state`` belongs to?"""
    if not session:
        return False
    rings = session.get(SESSION_KEY)
    for ring in (rings.values() if isinstance(rings, dict) else ()):
        for entry in ring if isinstance(ring, list) else ():
            if isinstance(entry, (list, tuple)) and entry and entry[0] == state:
                return True
    # Authlib's own markers: _state_<provider>_<state>
    return any(isinstance(k, str) and k.startswith("_state_") and k.endswith("_" + state)
               for k in session)


class NativeReturnMiddleware:
    """Inside SessionMiddleware, so it reads the session and any cookie the
    route sets still goes out."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "GET":
            return await self.app(scope, receive, send)
        headers = dict(scope.get("headers") or [])
        cache = getattr(getattr(scope["app"].state, "oauth", None), "cache", None) \
            if scope.get("app") else None
        if cache is None:
            return await self.app(scope, receive, send)
        if headers.get(HEADER) == b"1":
            who = str(((scope.get("session") or {}).get("user") or {}).get("email") or "")
            if not who or not _CONNECT.fullmatch(scope["path"]):
                who = ""
            to = native_auth.return_to((headers.get(TO_HEADER) or b"").decode("latin-1"))
            if who and not to and native_auth.https_only():
                from starlette.responses import JSONResponse
                return await JSONResponse({"error": native_auth.APP_TOO_OLD}, status_code=409)(scope, receive, send)
            return await self._start(scope, receive, send, cache, who, to)
        state = _state_of((scope.get("query_string") or b"").decode("latin-1"))
        who = await cache.get(_key(state)) \
            if state and not _holds(scope.get("session"), state) else None
        if who:
            await cache.delete(_key(state))
            target, _, who = str(who).partition(" ")
            if native_auth.https_only() and not native_auth.return_to(target):
                return await native_auth.expired_page()(scope, receive, send)
            path = scope["path"] + "?" + scope["query_string"].decode("latin-1")
            log.info("native_return path=%s", scope["path"])
            resp = await self._finish(Request(scope), path, target, who)
            return await resp(scope, receive, send)
        return await self.app(scope, receive, send)

    @staticmethod
    async def _finish(request, path: str, target: str, who: str):
        """The question for the app (connect_confirm.py): its button is the yes,
        and the only way the service's answer reaches the app."""
        slug = path.split("/")[2]
        connect = None
        if slug == "google":
            try:
                connect = json.loads(await request.app.state.oauth.cache.get(
                    "_connect_google_" + (request.query_params.get("state") or "")) or "{}")
            except ValueError:
                connect = {}
        said = await run_in_threadpool(connect_confirm.describe, slug, who, connect)
        what = connect_confirm.sentence(said, who, connect_confirm.server_name(request))
        q = request.query_params
        if native_auth.app_device(request) != "no" and (q.get("code") or q.get("installation_id")):
            path = await connect_confirm.allow(request.app, path, who)
        return native_auth.finish_page(request, what, native_auth.return_url(path, target, request),
                                       connect_confirm.shared_note(said))

    async def _start(self, scope, receive, send, cache, who, to):
        turned = False

        async def _send(message):
            nonlocal turned
            if message["type"] == "http.response.start" and 300 <= message["status"] < 400:
                raw = list(message.get("headers") or [])
                target = next((v.decode("latin-1") for k, v in raw if k.lower() == b"location"), "")
                if target:
                    turned = True
                    answer = {"url": target}
                    if who:
                        answer.update(native_auth.target_json(await self._note(target, cache, who, to)))
                    body = json.dumps(answer).encode()
                    keep = [(k, v) for k, v in raw if k.lower() not in
                            (b"location", b"content-length", b"content-type")]
                    await send({**message, "status": 200, "headers": keep + [
                        (b"content-type", b"application/json"), (b"cache-control", b"no-store"),
                        (b"content-length", str(len(body)).encode())]})
                    await send({"type": "http.response.body", "body": body})
                    return
            if not turned:
                await send(message)

        await self.app(scope, receive, _send)

    @staticmethod
    async def _note(target: str, cache, who: str, to: str) -> str:
        """Remember who started this and where its answer goes: the app's https
        address, or a scheme for this one attempt."""
        u = urlparse(target)
        state = _state_of(u.query)
        if not (u.scheme == "https" and u.netloc and state):
            return ""
        back = to or native_auth.new_scheme()
        await cache.set(_key(state), f"{back} {who}", TTL_SECONDS)
        return back
