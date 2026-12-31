"""Refuse a signed-in session that has ended, however good its cookie is.

Runs just INSIDE SessionMiddleware (add it before; Starlette: earlier =
inner), so it sees the session as the browser sent it, before a turn token or
a guest link is considered. It

  * gives every identity in the session its own ``sid``, "<id>.<signed in at,
    ms in hex>", when it signs in (one place, whatever the sign-in route; one short
    field, because the cookie has to fit nginx's header buffer), and
  * takes an identity back out when its id was ended by "Sign out" or
    the person was signed out everywhere (``neo/core/web_sessions.py``).

The session then looks signed out to every route. Another account in the same
browser stays signed in but is never made the active one here: a request
meant for one person must not run as another.

Requests with no signed-in cookie (paired devices, turn and job tokens, app
links) are untouched.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from starlette.concurrency import run_in_threadpool
from starlette.requests import HTTPConnection

from neo.core import web_sessions

log = logging.getLogger("neo.web.session_guard")

ENDED_FLAG = "neo.session_ended"
_GUEST = "guest_link"


def _signed_part(scope, name: str) -> str:
    """The cookie up to its signature, read the way SessionMiddleware reads
    it. A second parser could miss a cookie the session was loaded from, and
    one signature can be spelled several ways; either would give an ended
    session a new id."""
    return HTTPConnection(scope).cookies.get(name, "").rpartition(".")[0]


def _is_ident(d: Any) -> bool:
    return isinstance(d, dict) and isinstance(d.get("email"), str) and bool(d["email"])


def _is_injected(d: dict) -> bool:
    from .turn_auth import INJECTED_MARK
    return d.get(INJECTED_MARK) is not None


def _entries(session) -> list[dict]:
    """The active user and the roster, as they are."""
    got = []
    if _is_ident(session.get("user")):
        got.append(session["user"])
    for a in session.get("accounts") or [] if isinstance(session.get("accounts"), list) else []:
        if _is_ident(a):
            got.append(a)
    return got


def _guest_sid(g: Any) -> str:
    """A guest link opened in one browser: the link id plus when it opened."""
    if not isinstance(g, dict) or not g.get("j"):
        return ""
    return "G" + web_sessions.legacy_sid(f"{g.get('j')}:{g.get('s')}", str(g.get("e") or ""))


def _id(d: dict) -> str:
    return str(d["sid"]).partition(".")[0]


def _at(d: dict) -> float:
    """When this sign-in happened, in epoch seconds (0 = not known)."""
    try:
        return float(int(str(d.get("sid") or "").partition(".")[2], 16)) / 1000
    except ValueError:
        return 0.0


def _stamp(session, make) -> None:
    """Give every identity without a ``sid`` one. ``make(email)`` answers
    (id, at); the active user and its roster twin always share it."""
    user, roster = session.get("user"), session.get("accounts")
    roster = roster if isinstance(roster, list) else []
    made: dict[str, str] = {}

    def fix(d):
        if not _is_ident(d) or d.get("sid") or _is_injected(d):
            return d
        e = d["email"].lower()
        if e not in made:
            sid, at = make(e)
            made[e] = f"{sid}.{int(at * 1000):x}"
        return {**d, "sid": made[e]}

    new_user, new_roster = fix(user), [fix(a) for a in roster]
    if new_user is not user:
        session["user"] = new_user
    if any(a is not b for a, b in zip(new_roster, roster)):
        session["accounts"] = new_roster


def session_sids(session, email: str | None = None) -> list[str]:
    """The sign-ins this session holds (one person's, or all of them)."""
    want = (email or "").strip().lower()
    out = [_id(d) for d in _entries(session)
           if d.get("sid") and (not want or d["email"].lower() == want)]
    if not want and _guest_sid(session.get(_GUEST)):
        out.append(_guest_sid(session.get(_GUEST)))
    return out


def signed_in_at(session) -> float:
    """When the ACTIVE person signed in on this browser (0 = not known)."""
    u = session.get("user")
    return _at(u) if _is_ident(u) else 0.0


def keep_signed_in(session, emails) -> None:
    """Straight after ``end_everywhere``: carry this browser's sign-in past it,
    with a new id and a later moment, so copies of the old cookie stay ended."""
    who = {e.strip().lower() for e in emails}
    sid = f"{web_sessions.new_sid()}.{int(time.time() * 1000) + 2:x}"

    def fresh(d):
        if not _is_ident(d) or _is_injected(d) or d["email"].lower() not in who:
            return d
        return {**d, "sid": sid}

    if _is_ident(session.get("user")):
        session["user"] = fresh(session["user"])
    if isinstance(session.get("accounts"), list):
        session["accounts"] = [fresh(a) for a in session["accounts"]]


class SessionGuardMiddleware:
    def __init__(self, app, *, get_store, session_cookie: str = "vulcan_session"):
        self.app = app
        self.get_store = get_store
        self.cookie = session_cookie

    async def __call__(self, scope, receive, send):
        kind = scope.get("type")
        session = scope.get("session") if kind in ("http", "websocket") else None
        if not isinstance(session, dict):
            return await self.app(scope, receive, send)

        guest = _guest_sid(session.get(_GUEST))
        if any(not d.get("sid") for d in _entries(session)):
            # Signed in before sessions had ids: carried over, not signed out.
            raw = _signed_part(scope, self.cookie)
            _stamp(session, lambda e: (web_sessions.legacy_sid(raw, e), 0))
        idents = {_id(d): (_id(d), d["email"], _at(d)) for d in _entries(session)}
        if guest:
            idents[guest] = (guest, "", float("inf"))
        if idents:
            try:
                gone = await run_in_threadpool(
                    web_sessions.ended, self.get_store(), list(idents.values()))
            except web_sessions.SessionsUnreadable:
                log.error("session check failed: the state database is unreadable")
                return await self._unavailable(kind, send)
            if gone:
                changed = getattr(session, "modified", False)
                self._drop(session, gone, guest)
                # Only this request forgets it. Sending the emptied cookie
                # back would let a slow request that left with the old cookie
                # overwrite the one a password change or a new sign-in has
                # just set, and sign that browser out.
                if hasattr(session, "modified"):
                    session.modified = changed
                scope[ENDED_FLAG] = True
        # What came in, by person: signing in again here keeps the same id,
        # so signing out later ends the older copies of this cookie too.
        held = {d["email"].lower(): _id(d) for d in _entries(session)}
        if kind == "websocket":
            live = [idents[s] for s in session_sids(session) if s in idents]
            return await self._socket(scope, receive, send, live)

        async def _send(message):
            if message.get("type") == "http.response.start":
                cur = scope.get("session")
                if isinstance(cur, dict) and any(not d.get("sid") for d in _entries(cur)):
                    now = time.time()
                    _stamp(cur, lambda e: (held.get(e) or web_sessions.new_sid(), now))
            await send(message)

        return await self.app(scope, receive, _send)

    @staticmethod
    def _drop(session, gone: set[str], guest: str) -> None:
        user, roster = session.get("user"), session.get("accounts")
        if _is_ident(user) and _id(user) in gone:
            session.pop("user", None)
            session.pop("must_change_password", None)
        if isinstance(roster, list):
            keep = [a for a in roster if not (_is_ident(a) and _id(a) in gone)]
            if len(keep) != len(roster):
                if keep:
                    session["accounts"] = keep
                else:
                    session.pop("accounts", None)
        if guest and guest in gone:
            session.pop(_GUEST, None)

    @staticmethod
    async def _unavailable(kind, send):
        if kind == "websocket":
            await send({"type": "websocket.close", "code": 1013})
            return
        body = json.dumps({"error": "temporarily_unavailable"}).encode()
        await send({"type": "http.response.start", "status": 503,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(body)).encode()),
                                (b"retry-after", b"5"), (b"cache-control", b"no-store")]})
        await send({"type": "http.response.body", "body": body})

    async def _socket(self, scope, receive, send, live) -> None:
        """An open socket outlives the request that opened it, so it is
        checked again on every message: after sign-out it reads as hung up."""
        if not live:
            return await self.app(scope, receive, send)

        def over() -> bool:
            return any(web_sessions.ended_here(*i) for i in live)

        async def hang_up():
            try:
                await send({"type": "websocket.close", "code": 4401})
            except Exception:  # noqa: BLE001 - already closed
                pass

        async def _receive():
            message = await receive()
            if over():
                await hang_up()
                return {"type": "websocket.disconnect", "code": 4401}
            return message

        async def _send(message):
            if over():
                await hang_up()
                raise OSError("the session behind this socket ended")
            await send(message)

        return await self.app(scope, _receive, _send)
