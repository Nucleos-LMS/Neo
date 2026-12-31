"""Turn-token auth for ``/api/*`` over loopback (tenant boundary, phase 3b).

An isolated turn (phase 3: its own OS user, no ``state.db``, no browser
cookie) still needs the ordinary API: register an app, read its own task,
patch a draft. Every ``/api`` route resolves its caller the same way —
``request.session.get("user")`` (``routes/auth._user_from_session``, ~200
call sites). So this is ONE choke point instead of 200 edits: an ASGI
middleware that sits INSIDE ``SessionMiddleware`` and, for a request that

* is LOOPBACK (127.0.0.1 / ::1) with NO forwarded header — exactly the
  broker's ``_is_local`` rule; anything that came through the proxy carries
  X-Forwarded-For and is never eligible, so a token leaked to the internet
  is worth nothing;
* targets ``/api/``;
* has no signed-in session user already (a real cookie always wins);
* carries ``X-Neo-Turn-Token`` that ``turn_principal.verify`` accepts;

puts the token's requester into ``scope["session"]["user"]`` for the
duration of the request. The identity is the requester's OWN user row with
their OWN role — never widened; a token with no requester means the primary
user, exactly as ``ECHO_REQUESTER`` unset does. An email with no user row is
not signed in (fail closed). The injected user is removed again before the
response starts, so ``SessionMiddleware`` never mints a cookie for a turn.

Audited as ``turn_api_auth`` (task, requester, path), once per (task, method,
path) per process — enough to answer "what did turns call" without a row per
poll. ``ECHO_TURN_API_AUTH=0`` turns the whole thing off.
"""
from __future__ import annotations

import json
import logging
import os
import re
from neo.core.config import setting
from typing import Any, Optional
from .org_settings import primary_user_email as _primary_email  # noqa: E402

log = logging.getLogger("neo.web.turn_auth")

HEADER = b"x-neo-turn-token"
from neo.core import turn_principal as _tp  # noqa: E402
from neo.core.turn_principal import LEGACY_HEADER as _LEGACY_HEADER  # noqa: E402
LEGACY_HEADER = _LEGACY_HEADER.lower().encode()  # the pre-rename header, still accepted
FORWARDED = (b"x-forwarded-for", b"x-forwarded-host", b"x-real-ip", b"forwarded")
LOOPBACK = ("127.0.0.1", "::1")
PREFIX = "/api/"
# WEBSOCKETS. The same loopback-only rule now covers
# the pane VIEWER socket, so a turn (or the release gate's stream test) can
# watch a pane and count real frames instead of being told "Not signed in."
# Only these paths, only the turn token (never a job credential: its scope is
# written for HTTP methods), only loopback with no forwarded header, and only
# when the socket carries no signed-in session already. Anything that came
# through nginx has X-Forwarded-For and is refused exactly as /api/* is.
WS_PREFIXES = ("/ws/browser-session/",)
AUDIT_EVENT = "turn_api_auth"
INJECTED_MARK = "_turn_token"
#: The one phone call this token speaks for (turn_principal.mint ``call_id``).
CALL_MARK = "_phone_call"
# Job credentials: a detached background job's own,
# pane-only identity — see neo.core.job_credential. The session it injects
# carries INJECTED_MARK too (so every "is this a turn?" check, e.g. the
# vault's human-only reveal, still says yes) plus these two marks.
JOB_HEADER = b"x-neo-job-token"
JOB_MARK = "_job_cred"
JOB_NAME_MARK = "_job_name"
JOB_AUDIT_EVENT = "job_api_auth"
JOB_REFUSED_EVENT = "job_api_refused"

_AUDITED: set = set()
_AUDITED_MAX = 20000

# HUMAN-TAP ROUTES. A turn token signs a
# model-driven process in AS its requester, and until this list existed that
# included every button the requester taps: Send on a draft card, Create
# invite on a schedule card, Confirm on an action card, Approve on a borrow
# request or a bot plan, and Approve & ship on Neo's own code. A turn (or
# a prompt injection riding one: an email it was asked to summarise) could
# therefore POST the tap itself, and the "Neo drafts, the human sends" rule
# held only because the model chose to follow it. The tap IS the human's
# consent; a token is never a tap. These routes answer 403 to a turn token.
# Cancelling things (DELETE a scheduled send, dismiss a card) stays open: it
# can only stop an effect, never cause one.
HUMAN_TAP_ROUTES = (
    ("POST", re.compile(r"^/api/tasks/[^/]+/drafts/.+/send/?$")),
    ("POST", re.compile(r"^/api/tasks/[^/]+/drafts/.+/schedule/?$")),
    ("POST", re.compile(r"^/api/tasks/[^/]+/actions/.+/confirm/?$")),
    ("POST", re.compile(r"^/api/tasks/[^/]+/schedule/[^/]+/book/?$")),
    ("POST", re.compile(r"^/api/connections/borrow-requests/[^/]+/approve/?$")),
    ("POST", re.compile(r"^/api/connections/[^/]+/past-use/?$")),
    ("POST", re.compile(r"^/api/bots/[^/]+/rounds/[^/]+/approve/?$")),
    ("POST", re.compile(r"^/api/access-requests/[^/]+/decide/?$")),
    # Allowing a protected act on a signed-in tab, lifting a
    # failed-script block, or a device browser restart — the human's tap.
    ("POST", re.compile(r"^/api/browser-broker/[^/]+/allow/?$")),
    # Shipping, staging, resolving or re-configuring Neo's own code: every
    # write under /api/selfmod is the super admin's hand, never a turn's.
    ("*", re.compile(r"^/api/selfmod(/.*)?$")),
    # Org administration and Neo's own release/update plane: who is a member and with what role, which email domains
    # may act, what CAPABILITY an app is granted, building a change request,
    # and installing/publishing Neo releases. Each widens what some actor can
    # do, so each is the admin's own tap. Creating an app (POST /api/org/apps)
    # stays open to a turn: it grants nothing until a human approves it.
    ("*", re.compile(r"^/api/org/members(/.*)?$")),
    ("*", re.compile(r"^/api/org/domains(/.*)?$")),
    ("POST", re.compile(r"^/api/org/apps/[^/]+/permissions(/.*)?/?$")),
    ("*", re.compile(r"^/api/change-requests/[^/]+/build/?$")),
    ("*", re.compile(r"^/api/neo/updates(/.*)?$")),
    ("*", re.compile(r"^/api/neo/releases(/.*)?$")),
    # The same update settings (automatic installs, channel, window) and the
    # sign-in switches, by their other address.
    ("*", re.compile(r"^/api/org/config/?$")),
    # Setting a member's password, the
    # org's settings, an app's owner list, and sharing a vault entry or
    # adding a site it fills on all widen what someone can do: a human tap.
    ("*", re.compile(r"^/api/org/users/[^/]+/password/?$")),
    ("*", re.compile(r"^/api/org/settings(/.*)?$")),
    ("*", re.compile(r"^/api/org/teams-channels(/.*)?$")),
    ("*", re.compile(r"^/api/org/home-template/?$")),
    ("*", re.compile(r"^/api/org/apps/[^/]+/owners(/.*)?$")),
    # Swapping a key for another account's, and lending out a connection.
    # The older page's form is the same button.
    ("POST", re.compile(r"^(/api)?/integrations/[^/]+/key/?$")),
    ("PATCH", re.compile(r"^/api/integrations/[^/]+/sharing/?$")),
    ("POST", re.compile(r"^/api/integrations/[^/]+/enable/?$")),
    # Running an app by hand uses its key at once; a turn asks through
    # /internal/apps/run instead.
    ("POST", re.compile(r"^/api/apps/[^/]+/run/?$")),
    # The yes to a send that a turn asked for (neo/core/service_send.py).
    ("*", re.compile(r"^/api/held-sends(/.*)?$")),
    # Files cookies, handed over or read from the person's own browser, as
    # their sign-in to a site.
    ("POST", re.compile(r"^/api/browser-capture/[^/]+/?$")),
    ("POST", re.compile(r"^/api/browser-connect/[^/]+/save/?$")),
    # Anything that makes a sign-in: with a password of its own choosing, or
    # a paired computer, a turn could come back as the person and press yes.
    ("*", re.compile(r"^/api/me/password/?$")),
    ("*", re.compile(r"^/api/desktop/pair/?$")),
    ("POST", re.compile(r"^/api/org/invites/?$")),
    ("POST", re.compile(r"^/api/me/invites/[^/]+/accept/?$")),
    # Where a task's answers are posted.
    ("POST", re.compile(r"^/api/tasks/[^/]+/channels/?$")),
    ("POST", re.compile(r"^/api/tasks/[^/]+/participants/?$")),
    ("POST", re.compile(r"^/api/tasks/[^/]+/teams-members/add/?$")),
    # Makes a file open to anyone with the link.
    ("POST", re.compile(r"^/api/tasks/[^/]+/attachment-shares/?$")),
    # An answer to a meeting goes to its organizer.
    ("POST", re.compile(r"^/api/meetings/respond/?$")),
    # A phone that is let in as the person, and a number that costs money.
    # Registering calls or texts a code to whatever number it is given.
    ("POST", re.compile(r"^/api/phone/(register|verify|claim)/?$")),
    ("PATCH", re.compile(r"^/api/phone/?$")),
    # The org's own setup, its keys, and who a group share reaches.
    ("*", re.compile(r"^/api/org/config(/.*)?$")),
    ("*", re.compile(r"^/api/setup/[^/]+/(credentials|manifest)/?$")),
    ("*", re.compile(r"^/api/org/connect-providers/[^/]+/?$")),
    ("*", re.compile(r"^/api/org/groups(/.*)?$")),
    ("PATCH", re.compile(r"^/api/org/apps/[^/]+/visibility/?$")),
    ("POST", re.compile(r"^/api/vault/[^/]+/share/?$")),
    ("POST", re.compile(r"^/api/vault/[^/]+/sites/?$")),
    # Deleting an account is its owner's own hand (the route says so too).
    ("*", re.compile(r"^/api/me/account(/.*)?$")),
)
_READ_METHODS = ("GET", "HEAD", "OPTIONS")
# That list names taps. Every other write is refused too unless
# neo/web/turn_routes.py says a turn may make it, so a route added tomorrow
# is closed to turns until somebody opens it.
REFUSED_EVENT = "turn_api_refused"


def _norm_path(path: str) -> str:
    """Collapse repeated slashes so '//api//tasks/..' cannot dodge a pattern."""
    return re.sub(r"/{2,}", "/", path or "")


def is_human_tap(method: str, path: str) -> bool:
    """True for a route only a person's own tap may call (see HUMAN_TAP_ROUTES)."""
    m = (method or "").upper()
    p = _norm_path(path)
    for want, rx in HUMAN_TAP_ROUTES:
        if want == "*":
            if m not in _READ_METHODS and rx.match(p):
                return True
        elif m == want and rx.match(p):
            return True
    return False


def from_turn(user: Any) -> bool:
    """Was this sign-in made from a turn's or a job's token, not by a person?"""
    return isinstance(user, dict) and (user.get(INJECTED_MARK) is not None or bool(user.get(JOB_MARK)))


def _refused(scope: dict) -> bool:
    """True when no turn or job token may make this request at all."""
    from .turn_routes import rule  # noqa: WPS433
    m, p = str(scope.get("method") or ""), str(scope.get("path") or "")
    if is_human_tap(m, p):
        return True
    return (scope.get("type") == "http" and _norm_path(p).startswith(PREFIX)
            and rule(m, p) == "no")


def enabled() -> bool:
    return (setting("TURN_API_AUTH", "1").strip().lower()
            not in ("0", "off", "false", "no"))


def is_loopback(scope: dict) -> bool:
    """The broker's rule, on a raw ASGI scope."""
    client = scope.get("client") or ("", 0)
    host = (client[0] if client else "") or ""
    if host not in LOOPBACK:
        return False
    for k, v in scope.get("headers") or []:
        if k.lower() in FORWARDED and v:
            return False
    return True


def _header(scope: dict, name: bytes) -> str:
    for k, v in scope.get("headers") or []:
        if k.lower() == name:
            try:
                return v.decode("latin-1").strip()
            except Exception:  # noqa: BLE001
                return ""
    return ""


def _store(scope: dict) -> Any:
    app = scope.get("app")
    store = getattr(getattr(app, "state", None), "store", None)
    return getattr(store, "_base", None) or store


def _requesterless_identity(store: Any, task_number: int) -> Optional[str]:
    """Who a token minted WITHOUT a requester stands for: the TASK'S OWNER.

    An empty requester must never mean the primary user, i.e. the super
    admin's own row and role, on every /api route: a member's turn whose
    requester lookup failed at intake would then act as the super admin. The task row is the host's own record of
    whose turn this is, so use it. A legacy NULL-owner row keeps the
    primary-user meaning (the store already treats owner IS NULL as the
    primary's). No store, or no such task: no identity at all (fail closed).
    A task shared with anyone else: no identity either (multi-user phase 2).
    """
    if store is None:
        return None
    try:
        task = store.get_task(int(task_number))
    except Exception:  # noqa: BLE001
        return None
    if not task:
        return None
    owner = (task.get("owner_email") or "").strip().lower()
    # Multi-user phase 2: the owner is only a safe answer when the owner is
    # the ONLY person in the task. On a shared task a token with no requester
    # could be anyone's turn, so it is nobody's (fail closed).
    try:
        shared = store.list_task_shares(int(task_number)) or []
    except Exception:  # noqa: BLE001 — unknown sharing = assume shared
        return None
    if shared:
        return None
    return owner or (_primary_email() or "").strip().lower() or None


def requesterless_identity(store: Any, task_number: int) -> Optional[str]:
    """Public form of the rule above, for the loopback routes (turn store,
    mail broker) that must answer the same question the same way."""
    return _requesterless_identity(store, task_number)


def _eligible_path(scope: dict) -> bool:
    """/api/* over HTTP, or a WS_PREFIXES path over a websocket."""
    path = str(scope.get("path") or "")
    kind = scope.get("type")
    if kind == "http":
        return path.startswith(PREFIX)
    if kind == "websocket":
        return path.startswith(WS_PREFIXES)
    return False


def resolve(scope: dict) -> Optional[dict]:
    """The session-shaped user a token stands for, or None. Pure: no writes."""
    if not enabled():
        return None
    if not _eligible_path(scope):
        return None
    if not is_loopback(scope):
        return None
    if _refused(scope):
        return None
    raw = _header(scope, HEADER) or _header(scope, LEGACY_HEADER)
    if not raw:
        return None
    from neo.core import turn_principal as tp  # noqa: WPS433

    p, why = tp.check(raw)
    if not p:
        # No audit row here (resolve stays pure); one log line with the
        # reason so an /api/* refusal is not opaque. Never the
        # token itself.
        log.info("turn token refused path=%s reason=%s",
                 str(scope.get("path") or ""), why)
        return None
    store = _store(scope)
    email = (p.get("requester") or "").strip().lower()
    if not email:
        email = _requesterless_identity(store, int(p["task_number"]))
        if not email:
            return None
    user = turn_user(store, email, int(p["task_number"]))
    if user and p.get("call_id"):
        user[CALL_MARK] = p["call_id"]
    return user


def turn_user(store: Any, email: str, task_number: int) -> Optional[dict]:
    """The signed-in user a turn of this person's task stands for, or None."""
    try:
        row = store.get_user(email) if store is not None else None
    except Exception:  # noqa: BLE001
        row = None
    if not row:
        return None
    return {
        "email": email,
        "name": row.get("name") or "",
        "provider": "turn-token",
        "user_id": row.get("id") or row.get("user_id"),
        "role": row.get("role") or "member",
        INJECTED_MARK: int(task_number),
    }


def resolve_job(scope: dict) -> tuple[Optional[dict], Optional[str]]:
    """``(session_user, None)`` for a valid job credential on a route it may
    call; ``(None, "scope")`` when the credential is valid but the route is
    outside its scope (the caller answers 403); ``(None, None)`` otherwise
    (not signed in). Pure: no writes."""
    if not enabled():
        return None, None
    if scope.get("type") != "http" or not str(scope.get("path") or "").startswith(PREFIX):
        return None, None
    if not is_loopback(scope):
        return None, None
    raw = _header(scope, JOB_HEADER)
    if not raw:
        return None, None
    from neo.core import job_credential as jc  # noqa: WPS433

    p = jc.verify(raw)
    if not p:
        return None, None
    if not jc.allowed(str(scope.get("method") or ""), str(scope.get("path") or ""),
                      int(p["task_number"])):
        return None, "scope"
    store = _store(scope)
    try:
        row = store.get_user(p["requester"]) if store is not None else None
    except Exception:  # noqa: BLE001
        row = None
    if not row:
        return None, None
    return {
        "email": p["requester"],
        "name": row.get("name") or "",
        "provider": "job-token",
        "user_id": row.get("id") or row.get("user_id"),
        "role": row.get("role") or "member",
        INJECTED_MARK: int(p["task_number"]),
        JOB_MARK: p["jti"],
        JOB_NAME_MARK: p["job"],
    }, None


def job_of(request: Any) -> Optional[dict]:
    """``{"jti", "job"}`` when this request is a job credential's, else None."""
    try:
        user = (getattr(request, "session", None) or {}).get("user") or {}
    except Exception:  # noqa: BLE001
        return None
    if isinstance(user, dict) and user.get(JOB_MARK):
        return {"jti": user.get(JOB_MARK), "job": user.get(JOB_NAME_MARK)}
    return None


async def _refuse_job_scope(scope: dict, send) -> None:
    log.warning("job token refused outside its scope: %s %s",
                scope.get("method"), scope.get("path"))
    try:
        from starlette.concurrency import run_in_threadpool
        store = _store(scope)
        if store is not None:
            await run_in_threadpool(
                store.log_turn_audit, JOB_REFUSED_EVENT, task_number=None, requester=None,
                detail=f"{scope.get('method')} {scope.get('path')}")
    except Exception:  # noqa: BLE001
        log.debug("job_api_refused audit failed", exc_info=True)
    body = json.dumps({
        "error": "job_token_scope",
        "detail": "A background job's credential reaches only its own task's "
                  "browser pane (incl. server-side vault fills), the tab list "
                  "and the redacted vault list.",
    }).encode()
    await send({"type": "http.response.start", "status": 403,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


def _audit(scope: dict, user: dict) -> None:
    job = user.get(JOB_MARK)
    key = (user.get(INJECTED_MARK), job, scope.get("method"), scope.get("path"))
    if key in _AUDITED:
        return
    if len(_AUDITED) >= _AUDITED_MAX:
        _AUDITED.clear()
    _AUDITED.add(key)
    try:
        store = _store(scope)
        if store is not None:
            store.log_turn_audit(JOB_AUDIT_EVENT if job else AUDIT_EVENT,
                                 task_number=user.get(INJECTED_MARK),
                                 requester=user.get("email"),
                                 detail=f"{scope.get('method') or 'WS'} {scope.get('path')}"
                                        + (f" job={user.get(JOB_NAME_MARK)} jti={job}"
                                           if job else ""))
    except Exception:  # noqa: BLE001 — an audit row never fails a request
        log.debug("turn_api_auth audit failed", exc_info=True)


async def _refuse_tap(scope: dict, send) -> None:
    """403 a turn token on a human-tap route, with a reason the agent can act
    on (emit the card and let the person tap it), and leave an audit row."""
    log.warning("turn token refused on human-tap route %s %s",
                scope.get("method"), scope.get("path"))
    try:
        from starlette.concurrency import run_in_threadpool
        store = _store(scope)
        if store is not None:
            await run_in_threadpool(
                store.log_turn_audit, REFUSED_EVENT, task_number=None, requester=None,
                detail=f"{scope.get('method')} {scope.get('path')}")
    except Exception:  # noqa: BLE001 — an audit row never changes the answer
        log.debug("turn_api_refused audit failed", exc_info=True)
    body = json.dumps({
        "error": "human_tap_only",
        "detail": "This is a button the person taps. Emit the card and let "
                  "them approve it; a turn token cannot press it.",
    }).encode()
    await send({"type": "http.response.start", "status": 403,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


#: Above this an answer is looked at a stretch at a time while it is passed on.
_LOOK_AT = 40 * 1024 * 1024
_STRETCH, _OVERLAP = 8 * 1024 * 1024, 1024 * 1024
#: Pictures, sound and film are not read. Anything else is, whatever it is called.
_MEDIA = ("image/", "audio/", "video/", "font/")


def _without_own_codes(raw: bytes, as_json: bool) -> bytes:
    """The answer without Neo's own sign-in mails; Refused when it is one."""
    from neo.domain import own_codes  # noqa: WPS433
    if as_json:
        try:
            whole = json.loads(raw)
        except ValueError:
            pass
        else:
            clean = own_codes.scrub(whole)
            return raw if clean == whole else json.dumps(clean).encode()
    if own_codes.holds(raw):
        raise own_codes.refused()
    return raw


def _is_media(ctype: str, raw: bytes) -> bool:
    """Called a picture, sound or film, and not text or a package inside."""
    head = raw[:512]
    if not ctype.startswith(_MEDIA) or head[:4] == b"PK\x03\x04" or b"%PDF-" in head:
        return False
    return any(c < 9 or 13 < c < 32 or c > 126 for c in head)


def _clean_event(raw: bytes) -> bytes:
    """One server-sent event, or a comment in its place."""
    from neo.core.service_send import Refused
    said = b"\n".join(ln[5:].strip() for ln in raw.splitlines() if ln.startswith(b"data:"))
    try:
        if _without_own_codes(said, True) == said and _without_own_codes(raw, False) == raw:
            return raw
    except Refused:
        pass
    return b": left out, it holds a sign-in code of Neo itself\n\n"


def _no_own_codes(scope: dict, send):
    """``send`` for a turn's request: what a route fetched from a mailbox for a
    card (its thread, live draft, attachment) goes by the same rule as a mail
    the turn reads itself (``own_codes``). The turn's request loses its Range:
    in pieces no piece would show what the whole is."""
    if isinstance(scope.get("headers"), (list, tuple)):
        scope["headers"] = [(k, v) for k, v in scope["headers"] if k.lower() not in (b"range", b"if-range")]
    st = {"start": None, "how": "", "ctype": "", "buf": bytearray(), "begun": False}

    async def begin(length=None) -> None:
        if not st["begun"]:
            st["begun"] = True
            start = st["start"]
            if length is not None:
                start = {**start, "headers": [(k, v) for k, v in start["headers"]
                                              if k.lower() != b"content-length"]
                         + [(b"content-length", str(length).encode())]}
            await send(start)

    async def give(raw: bytes, more: bool) -> None:
        await begin()
        await send({"type": "http.response.body", "body": raw, "more_body": more})

    async def refuse(e) -> None:
        if st["begun"]:                 # too late for a status: the answer breaks off
            raise ConnectionAbortedError(str(e))
        await _answer(send, e.status, {"ok": False, "error": e.code, "detail": str(e)})
        st["how"] = "refused"

    async def go(message):
        from starlette.concurrency import run_in_threadpool
        from neo.core.service_send import Refused
        from neo.domain import own_codes  # noqa: WPS433
        kind = message.get("type")
        if kind == "http.response.start":
            st["start"] = message
            st["ctype"] = next((v.decode("latin-1").lower() for k, v in message.get("headers") or []
                                if k.lower() == b"content-type"), "text/")
            if "event-stream" in st["ctype"]:
                st["how"] = "events"
                await begin()
            return
        if kind != "http.response.body" or st["start"] is None:
            await send(message)
            return
        buf, more = st["buf"], bool(message.get("more_body"))
        if st["how"] == "refused":
            return
        if st["how"] == "pass":
            await send(message)
            return
        if not st["how"] and message.get("body"):
            if _is_media(st["ctype"], message["body"]):
                st["how"] = "pass"
                await begin()
                await send(message)
                return
            st["how"] = "whole"
        buf += message.get("body") or b""
        if st["how"] == "events":
            cut = len(buf) if not more else max(
                (buf.rfind(e) + len(e) for e in (b"\n\n", b"\r\n\r\n") if e in buf), default=0)
            ready = bytes(buf[:cut])
            del buf[:cut]
            out = b""
            for one in re.split(rb"(?<=\n\n)|(?<=\r\n\r\n)", ready):
                if one:
                    out += await run_in_threadpool(_clean_event, one)
            if out or not more:
                await give(out, more)
            return
        if st["how"] != "stretches" and len(buf) > _LOOK_AT:
            st["how"] = "stretches"
        if st["how"] == "stretches":
            if more and len(buf) < _STRETCH + _OVERLAP:
                return
            for at in range(0, len(buf), _STRETCH):
                if await run_in_threadpool(own_codes.holds_in_part, bytes(buf[at:at + _STRETCH + _OVERLAP])):
                    await refuse(own_codes.refused())
                    return
            cut = len(buf) - _OVERLAP if more else len(buf)
            ready = bytes(buf[:cut])
            del buf[:cut]
            await give(ready, more)
            return
        if more:
            return
        raw = bytes(buf)
        try:
            out = await run_in_threadpool(_without_own_codes, raw, "json" in st["ctype"])
        except Refused as e:
            await refuse(e)
            return
        await begin(None if out is raw else len(out))
        await send({"type": "http.response.body", "body": out})
    return go


async def _answer(send, status: int, body: dict) -> None:
    raw = json.dumps(body).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(raw)).encode())]})
    await send({"type": "http.response.body", "body": raw})


def held_answer(view: dict) -> dict:
    return {"ok": False, "needs_yes": True, "id": view["id"], "status": view["status"],
            "detail": "This reaches someone else or the person's own computer, so the person was asked. "
                      + view["message"] + " Do not ask again; their yes runs it."}


class _Gone(Exception):
    """The turn hung up before its request was complete."""


async def _whole(receive, limit: int) -> bytes:
    from neo.core.service_send import Refused
    raw, more = bytearray(), True
    while more:
        m = await receive()
        if m["type"] != "http.request":
            raise _Gone
        raw += m.get("body") or b""
        more = bool(m.get("more_body"))
        if len(raw) > limit:
            raise Refused("too_big", "the request is too large", 413)
    return bytes(raw)


def _again(raw: bytes, receive):
    """``receive`` for the route, with the body that was already read."""
    given = False

    async def go():
        nonlocal given
        if given:
            return await receive()
        given = True
        return {"type": "http.request", "body": raw, "more_body": False}
    return go


async def _held(scope: dict, receive, send, user: dict):
    """A write that reaches other people: hold it for the person's yes and
    answer 202. When the turn may simply make the request: the ``receive`` to
    make it with, else None."""
    from starlette.concurrency import run_in_threadpool
    from neo.core import service_send as S  # noqa: WPS433
    from . import turn_routes as R  # noqa: WPS433
    method, path = str(scope.get("method") or ""), str(scope.get("path") or "")
    store, task = _store(scope), user[INJECTED_MARK]
    try:
        said = await run_in_threadpool(R.judge, store, user, task, method, path)
        raw = None
        if said == "free" and R.depends(method, path):
            # Who sees it can change while the body is still coming, and the
            # sender decides how long that takes. So: the body, then the answer.
            raw = await _whole(receive, R.MAX_FREE_BODY)
            said = await run_in_threadpool(R.judge, store, user, task, method, path)
        if said == "free":
            return receive if raw is None else _again(raw, receive)
        if said == "restore":
            raise S.Refused(*R.RESTORE)
        if said != "ask":
            await _answer(send, 403, {
                "error": "own_thread",
                "detail": "A post here would carry the person's name. Say it in your reply."})
            return None
        if raw is None:
            raw = await _whole(receive, R.MAX_BODY)
        elif len(raw) > R.MAX_BODY:
            raise S.Refused("too_big", "the request is too large", 413)
        try:
            body = R.body_of(method, path, raw)
        except (ValueError, RecursionError):
            raise S.Refused("bad_json", "this reaches other people, so it must be plain JSON, or "
                                        "plain text for an app's file: the person has to be able "
                                        "to read it before saying yes") from None
        view = await run_in_threadpool(
            S.hold, S.Caller(store=store, requester=user["email"], task_number=task),
            R.PATH.name, {"method": method, "path": path, "body": body})
    except _Gone:
        return None
    except S.Refused as e:
        await _answer(send, e.status, {"ok": False, "error": e.code, "detail": str(e)})
        return None
    except Exception as e:  # noqa: BLE001 — not judged means not done
        log.error("held route %s failed: %s", path, type(e).__name__)
        await _answer(send, 503, {"ok": False, "error": "could_not_ask"})
        return None
    if view["status"] == "sent":
        await _answer(send, 200, view["result"]["body"])
    else:
        await _answer(send, 202, held_answer(view))
    return None


class TurnTokenAuthMiddleware:
    """Must be added BEFORE ``SessionMiddleware`` (Starlette: earlier = inner),
    so ``scope["session"]`` already exists when this runs."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        kind = scope.get("type")
        if kind == "http":
            from .turn_routes import seen  # noqa: WPS433
            seen(scope.get("app"))
        session = scope.get("session") if kind in ("http", "websocket") else None
        if kind in ("http", "websocket") and (
                _header(scope, HEADER) or _header(scope, LEGACY_HEADER) or _header(scope, JOB_HEADER)):
            # Said once for everything below: what this request changes on an
            # app was changed by a turn (org_apps.unapproved).
            _tp.mark_turn_request()
        # A HUMAN-TAP route refuses ANY request that carries a turn or job
        # token, cookie or not. The check used
        # to sit below the "session already has a user" pass-through, so a
        # turn holding a cookie as well (one it signed, or a browser's own)
        # pressed the button. A person's tap never sends these headers.
        if kind in ("http", "websocket") and (
                _header(scope, HEADER) or _header(scope, LEGACY_HEADER)
                or _header(scope, JOB_HEADER)) and _refused(scope):
            await _refuse_tap(scope, send)
            return
        if kind == "http" and str(scope.get("path") or "").startswith((PREFIX, "/internal/")) and (
                _header(scope, HEADER) or _header(scope, LEGACY_HEADER) or _header(scope, JOB_HEADER)):
            send = _no_own_codes(scope, send)
        if not isinstance(session, dict) or session.get("user"):
            await self.app(scope, receive, send)
            return
        if kind == "websocket" and not (_header(scope, HEADER) or _header(scope, LEGACY_HEADER)):
            # A websocket with no turn token (every browser viewer, and any
            # job credential) passes through untouched: the route answers.
            await self.app(scope, receive, send)
            return
        # Only a request that carries a token can need the store; the rest
        # (every browser request) pass straight through without a thread hop.
        if not (_header(scope, HEADER) or _header(scope, LEGACY_HEADER)):
            if _header(scope, JOB_HEADER):
                await self._job(scope, receive, send, session)
                return
            await self.app(scope, receive, send)
            return
        # resolve() reads the users table and _audit() WRITES an audit row:
        # both are state.db, so both run in the threadpool. On the event loop
        # (until recently) the audit INSERT waited for the write lock while
        # every other request in the app waited behind it.
        from starlette.concurrency import run_in_threadpool
        try:
            user = await run_in_threadpool(resolve, scope)
        except Exception:  # noqa: BLE001 — auth helper failure = not signed in
            log.warning("turn token resolve failed", exc_info=True)
            user = None
        if not user:
            await self.app(scope, receive, send)
            return
        if kind == "http":
            receive = await _held(scope, receive, send, user)
            if receive is None:
                return
        await self._serve_as(scope, receive, send, session, user)

    async def _job(self, scope, receive, send, session) -> None:
        """A background job's credential (no turn token on the request)."""
        from starlette.concurrency import run_in_threadpool
        try:
            user, why = await run_in_threadpool(resolve_job, scope)
        except Exception:  # noqa: BLE001
            log.warning("job token resolve failed", exc_info=True)
            user, why = None, None
        if why == "scope":
            await _refuse_job_scope(scope, send)
            return
        if not user:
            await self.app(scope, receive, send)
            return
        await self._serve_as(scope, receive, send, session, user)

    async def _serve_as(self, scope, receive, send, session, user) -> None:
        from starlette.concurrency import run_in_threadpool
        session["user"] = user
        await run_in_threadpool(_audit, scope, user)

        async def _send(message):
            # Take the identity back out before SessionMiddleware serialises
            # the session: a turn never gets a cookie. A websocket never sets
            # a cookie at all (SessionMiddleware writes one only on
            # http.response.start), and its route reads the user for the
            # socket's whole life, so the identity stays put there.
            if message.get("type") == "http.response.start":
                cur = scope.get("session")
                if isinstance(cur, dict) and (cur.get("user") or {}).get(INJECTED_MARK) is not None:
                    cur.pop("user", None)
            await send(message)

        await self.app(scope, receive, _send)
