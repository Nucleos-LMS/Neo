"""Serving an app's own UI — from the app's own hostname, never from Neo's.

Phase 3 of making apps first-class. Phase 1 let you choose
a start page, Phase 2 put your apps beside your skills. This is the part that
makes an app something you can OPEN.

WHY A SEPARATE HOSTNAME, and not a sandboxed iframe on the main host
----------------------------------------------------------------------
the owner's call, and it is the right one. An app UI is code somebody in the org
wrote and nobody reviewed. Served same-origin with Neo it would sit inside
the origin that holds ``vulcan_session`` and every authenticated ``/api``
route: one ``fetch('/api/tasks')`` and an app has read the mailbox of whoever
opened it. A ``sandbox`` attribute would help, and it is one attribute away
from not helping.

So each app is served from ``{slug}.apps.<domain>``:

* Neo's session cookie is host-only, so the browser never sends it here. This
  middleware ALSO strips the Cookie header on this host, because "the cookie
  has no Domain attribute" is a property somebody could change later.
* ``{slug}`` is REQUIRED in the template, which makes apps isolated from EACH
  OTHER as well as from Neo. On one shared ``apps.`` host, ``allow-same-origin``
  would let app A read app B's storage — a worse bug than the one we're fixing.
* ``/t/…`` is refused on Neo's own host. That is the invariant: there is no
  configuration in which an app's HTML is same-origin with Neo.

WHY A CAPABILITY URL, and not a cookie
--------------------------------------
The app host has no session. Authorization arrives as a signed token in the
URL PREFIX — ``/t/<token>/index.html`` — so every relative link and fetch the
app makes carries it automatically, with no cookie at all. That matters: a
cookie here would be a third-party cookie inside an iframe, which Safari and
Firefox block outright, so the cookie design would have shipped broken for
half the people who tried it.

The token is visible to the app's own JavaScript. That is fine and deliberate:
it authorizes exactly what the app already has — its own files and its own
data, for the one person holding it — so leaking it grants nothing new. It is
the same reasoning as the signed attachment links.

Crucially, the token is NOT the authorization. It names (slug, viewer); the
answer to "may this viewer see this app?" is re-asked against the live record
on EVERY request (``org_apps.can_view``). Revoking a share stops the next
image load, not the next token expiry.

WHAT AN APP PAGE CANNOT DO
--------------------------
Its CSP allows no off-origin connect, script, or image beyond the domains the
RECORD already declares in ``egress_domains`` for its sandboxed script. So an
app page cannot phone home by default — not by fetch, not by an image beacon.
A UI's network reach is data on the record, like everything else about an app.
"""
from __future__ import annotations

from neo.core import turn_principal


def _neo_oc():
    """org_config, importable from both the repo root and neo/core on sys.path
    (deployment identity: owner, mailbox, domains, public URL)."""
    from neo.core import org_config
    return org_config

import json
import logging
import os
from neo.core.config import setting
import re
import sys
from datetime import datetime, timezone
from pathlib import Path as _P
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
import anyio
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware

from .auth import _user_from_session

_REPO_DIR = str(_P(__file__).resolve().parents[3])

log = logging.getLogger("neo.web.app_ui")
router = APIRouter()

# 12h: long enough that an app open all day doesn't blink, short enough that a
# token copied out of a URL bar isn't a lasting grant. Revocation doesn't wait
# for it either way — see can_view above, and org_apps.revoke_app_tokens for
# the logout-triggered cutoff (_authorized checks both on every request).
TOKEN_MAX_AGE = int(setting("APP_UI_TOKEN_MAX_AGE", str(12 * 3600)))
_TOKEN_PREFIX = "/t/"
_RESERVED = "_echo"


def _mods():
    # The CANONICAL modules, never the bare ``app_ui`` / ``org_apps`` shims:
    # a request racing another thread's first import of a shim was handed the
    # half-initialised stub and 500'd ("module 'app_ui' has no attribute
    # 'entry_for'") right after restarts.
    from neo.domain import app_ui, org_apps  # noqa: WPS433
    return org_apps, app_ui


# --- where apps live -------------------------------------------------------


def host_template() -> str | None:
    """The configured per-app hostname pattern, or None.

    Unset means the feature is OFF rather than degraded: ``/t/…`` is refused
    everywhere and the token endpoint says so in as many words. There is no
    "fall back to same-origin" mode, because that fallback is the exact
    exposure the subdomain exists to remove.
    """
    from neo.core import public_urls
    raw = public_urls.apps_host_template().strip().lower()
    if not raw:
        return None
    if "{slug}" not in raw:
        log.warning("NEO_APPS_HOST_TEMPLATE has no {slug} — app UIs stay off. "
                    "A single shared apps host would let one app read another's "
                    "storage; per-app origins are the isolation.")
        return None
    probe = raw.replace("{slug}", "a")
    if not re.fullmatch(r"([a-z0-9-]+\.)+[a-z]{2,}", probe):
        log.warning("NEO_APPS_HOST_TEMPLATE %r is not a hostname — app UIs stay off", raw)
        return None
    return raw


def host_label(slug: str) -> str:
    """The DNS label for a slug. Underscores become hyphens.

    Slugs are ``[a-z][a-z0-9_]*`` — an underscore is legal in a slug and not
    in a hostname label, and a wildcard certificate is under no obligation to
    match one. Since a slug can never CONTAIN a hyphen, the mapping is
    lossless in both directions, which is why the reverse below can be a
    plain substitution rather than a lookup.
    """
    return slug.replace("_", "-")


def app_host(slug: str) -> str | None:
    tpl = host_template()
    return tpl.replace("{slug}", host_label(slug)) if tpl else None


_HOST_RE_CACHE: dict[str, "re.Pattern"] = {}


def _host_re():
    tpl = host_template()
    if not tpl:
        return None
    rx = _HOST_RE_CACHE.get(tpl)
    if rx is None:
        rx = re.compile("^" + re.escape(tpl).replace(
            r"\{slug\}", r"(?P<slug>[a-z0-9-]+)") + "$")
        _HOST_RE_CACHE[tpl] = rx
    return rx


def slug_from_host(host: str) -> str | None:
    """The app this hostname belongs to, or None if it isn't an app host."""
    rx = _host_re()
    if not rx:
        return None
    # A trailing dot is the same host: unseen, the app's page would get Neo's.
    m = rx.match((host or "").strip().lower().rstrip("."))
    return m.group("slug").replace("-", "_") if m else None


def request_host(request: Request) -> str:
    """The host the BROWSER asked for, port stripped.

    The Host header, deliberately — not ``X-Forwarded-Host``. This decides a
    security boundary, and the Host header is the one value a client cannot
    use to talk itself onto the other side of it. Both nginx server blocks
    pass ``Host $host`` through unchanged.
    """
    h = (request.headers.get("host") or request.url.hostname or "").strip().lower()
    return h.split(":")[0]


_SELF = "'self'"  # CSP fallback while no public_base_url is configured


def main_origin() -> str:
    return _neo_oc().public_base_url().rstrip("/")


def main_origins() -> list[str]:
    """main_origin() plus every alias origin Neo is also served on (see
    org_config.public_origins). Framing and snapshot posts must accept all of
    them: a member on the alias host otherwise gets blank app cards."""
    oc = _neo_oc()
    try:
        out = list(oc.public_origins())
    except Exception:  # noqa: BLE001 — an older org_config without aliases
        out = []
    base = main_origin()
    if base and base not in out:
        out.insert(0, base)
    return out


# --- the capability token --------------------------------------------------


def _serializer():
    from itsdangerous import URLSafeTimedSerializer
    from neo.core.config import signing_secret as _signing_secret
    secret = _signing_secret()
    return URLSafeTimedSerializer(secret, salt="echo-app-ui")


def mint_token(slug: str, viewer: str) -> str:
    """A token that a turn asked for says so: it opens the app to look at, but
    it is nobody's tap (``_minted_by_turn``)."""
    data = [str(slug), str(viewer or "").strip().lower()]
    return _serializer().dumps(data + ["turn"] if turn_principal.by_turn() else data)


def _minted_by_turn(token: str) -> bool:
    try:
        return "turn" in _serializer().loads(token, max_age=TOKEN_MAX_AGE)[2:]
    except Exception:  # noqa: BLE001 - unreadable is refused elsewhere
        return True


def _read_token_full(token: str) -> tuple[str, str, float] | None:
    """(slug, viewer, minted-at epoch seconds), or None if the signature is
    bad or the token is past its own ``TOKEN_MAX_AGE``. The timestamp is
    itsdangerous's own signing time, not ours — it is what lets a logout cut
    off a token that has not reached that max age yet (``_authorized``)."""
    try:
        data, ts = _serializer().loads(token, max_age=TOKEN_MAX_AGE, return_timestamp=True)
        return (str(data[0]), str(data[1]), ts.timestamp())
    except Exception:  # noqa: BLE001
        return None


def read_token(token: str) -> tuple[str, str] | None:
    got = _read_token_full(token)
    return (got[0], got[1]) if got else None


def app_url(slug: str, viewer: str, path: str = "",
            token: str | None = None) -> str | None:
    host = app_host(slug)
    if not host:
        return None
    tail = ("/" + path.lstrip("/")) if path else "/"
    return f"https://{host}{_TOKEN_PREFIX}{token or mint_token(slug, viewer)}{tail}"


# --- the policy an app page runs under -------------------------------------


def app_csp(spec: dict) -> str:
    """The app page's CSP. Closed by default, widened only by the record.

    ``'unsafe-inline'``/``'unsafe-eval'`` are allowed because the origin is
    the boundary, not the policy: an app injecting script into its own page
    has gained nothing it didn't already have. What is NOT allowed is reaching
    off-origin — that is what would turn a page someone opened into an
    exfiltration channel, and it stays limited to the domains the record
    already declares for the app's sandboxed script.
    """
    extra: list[str] = []
    for d in (spec.get("egress_domains") or []):
        d = str(d).strip().lower()
        if not re.fullmatch(r"([a-z0-9-]+\.)+[a-z]{2,}", d):
            continue
        # The domain then its subdomains, in the order the record declares
        # them — a policy a human can read against the record line by line.
        for src in (f"https://{d}", f"https://*.{d}"):
            if src not in extra:
                extra.append(src)
    off = (" " + " ".join(extra)) if extra else ""
    return (
        "default-src 'self'; "
        f"script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:{off}; "
        f"style-src 'self' 'unsafe-inline'{off}; "
        f"img-src 'self' data: blob:{off}; "
        f"media-src 'self' data: blob:{off}; "
        f"font-src 'self' data:{off}; "
        f"connect-src 'self'{off}; "
        # Only Neo may frame an app, and an app may frame nothing.
        f"frame-ancestors {' '.join(main_origins()) or _SELF}; "
        "frame-src 'none'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'"
    )


_REFUSAL_HEADERS = {"X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                    "Cache-Control": "no-store",
                    "Content-Security-Policy": "default-src 'none'"}


def _nf():
    """404, never 403 — on this host, whether an app exists is not public."""
    return PlainTextResponse("not found\n", status_code=404,
                             headers=dict(_REFUSAL_HEADERS))


def _page_request(request: Request) -> bool:
    """A person navigating, as opposed to a page's own subresource or fetch.

    Sec-Fetch-Dest is the reliable signal on current browsers; the Accept
    sniff covers older ones. A <script>/<img>/fetch() must keep the bare 404 —
    redirecting a subresource to a login page just feeds HTML to a parser
    that wanted JS.
    """
    dest = (request.headers.get("sec-fetch-dest") or "").strip().lower()
    if dest:
        return dest == "document"
    return "text/html" in (request.headers.get("accept") or "")


def _refused(request: Request):
    """What a request with no (valid) capability gets on an app host.

    A page navigation is a human — a person whose 12h token expired, or who
    typed the hostname with no token at all. A bare 404 strands them,
    so send them to sign in on the main origin, with ?next= pointing
    at the SPA's launcher for this app: after login it mints a fresh token
    and opens the app. The redirect is issued for EVERY slug-shaped hostname,
    valid app or not, so it still reveals nothing about which apps exist —
    the existence answer moves behind the login. Everything that isn't a
    navigation keeps the 404.
    """
    if request.method in ("GET", "HEAD") and _page_request(request):
        slug = slug_from_host(request_host(request)) or ""
        nxt = quote(f"/app/apps/{slug}", safe="/")
        return RedirectResponse(f"{main_origin()}/login?next={nxt}",
                                status_code=302, headers=dict(_REFUSAL_HEADERS))
    return _nf()


class AppHostMiddleware(BaseHTTPMiddleware):
    """Keeps the two hostnames from becoming one.

    Outermost middleware on purpose: it runs before SessionMiddleware, which
    is the only place the Cookie header can be taken away before a session is
    built from it.
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        on_app_host = slug_from_host(request_host(request)) is not None
        if on_app_host:
            if not (path == "/t" or path.startswith(_TOKEN_PREFIX) or path == "/healthz"):
                # An app the org has PUBLISHED (org key apps_public) answers
                # plain file GETs here with no token and no cookie. Anything
                # else gets the usual refusal, so this can only ever ADD a
                # public answer for an app that was explicitly listed.
                from . import legacy_static
                try:
                    pub = legacy_static.public_response(
                        request, slug_from_host(request_host(request)) or "")
                except Exception:  # noqa: BLE001 — fail closed, never 500
                    log.warning("public app response failed", exc_info=True)
                    pub = None
                if pub is not None:
                    return pub
                # No SPA, no /api, no /login, no OAuth callback on this host.
                # A person navigating here (bare hostname, bookmark) is sent
                # to sign in on the main origin; everything else 404s.
                return _refused(request)
            request.scope["headers"] = [
                (k, v) for (k, v) in request.scope["headers"] if k.lower() != b"cookie"
            ]
        elif path == "/t" or path.startswith(_TOKEN_PREFIX):
            # THE invariant: an app's HTML is never same-origin with Neo.
            return PlainTextResponse("not found\n", status_code=404,
                                     headers=dict(_REFUSAL_HEADERS))
        return await call_next(request)


# --- apps-host routes (token only — there is no session here) --------------


def _retired(org_apps, slug: str) -> bool:
    """Is this app archived, and therefore retired rather than merely hidden?

    Archiving used to drop the record off the Apps gallery and do nothing
    else, so an archived app kept serving its own UI at its own hostname and
    kept rendering wherever anyone had pinned its card.
    Three dashboard-app records were archived and the two that shipped a UI were
    still live on their subdomains, each presenting its own deprecated
    6-digit login, while the replacement served fine beside them. Hiding a
    record is not retiring a surface.

    Asked of ``is_archived`` and NOT of the spec, which is the reason this
    never got gated by accident somewhere: ``get_spec`` does not carry the
    flag at all - archived lives on its own column, and a ``spec.get(
    "_archived")`` check (the shape ``list_specs`` rows use) is silently
    False for every app on every one of these paths.

    Unarchiving brings it straight back; nothing here deletes anything.
    """
    try:
        return bool(org_apps.is_archived(slug))
    except Exception:          # a store that cannot answer must not 500 a
        return False           # live app - the gallery still hides it


def _authorized(request: Request, token: str):
    """(slug, viewer, spec) for a token that is still good, else None.

    Five questions, all of them every time: is the signature valid and
    unexpired, is this token for the app whose hostname we're on, does the app
    still exist, may this viewer still see it, and has this viewer signed out
    since this particular token was minted.

    That last one is why the timestamp comes from ``_read_token_full``
    instead of trusting the token's own 12h max-age alone: logout
    (``org_apps.revoke_app_tokens``) sets a per-person cutoff, so a tab that
    already had an app open stops working on its very next request rather
    than staying good for however much of the 12h window was left (a
    signed-out tab that still loads an app looks like a public-access bug;
    it is a capability token outliving the session that minted it).
    """
    got = _read_token_full(token)
    if not got:
        return None
    slug, viewer, issued_at = got
    if slug_from_host(request_host(request)) != slug:
        return None
    org_apps, _ = _mods()
    # ONE connection for all of it (org_apps.authz_facts): this
    # runs on every request to an app host and on every nginx auth_request
    # for a service app, and asking helper-by-helper was 11-13 SQLite
    # connections a request. Still the live rows, every time — no cache.
    facts = org_apps.authz_facts(slug, viewer)
    if facts is None or not org_apps.facts_can_view(facts, viewer):
        return None
    # Archived = retired (see _retired): the same column is_archived reads.
    if facts["archived"]:
        return None
    # <=, not <: both timestamps are whole seconds (itsdangerous's own
    # resolution), so a token minted in the SAME second as a revocation is
    # indistinguishable from one minted a moment before it. Treat the tie as
    # revoked — a real re-mint after a real sign-in is never that fast.
    if issued_at <= facts["revoked_at"]:
        return None
    # Callers that also need can_manage (whoami, authz) read it from here
    # instead of opening more connections for it.
    try:
        request.state.app_authz_facts = facts
    except Exception:  # noqa: BLE001 — a stub request without .state
        pass
    return slug, viewer, facts["spec"]


def _can_manage(request: Request, slug: str, viewer: str) -> bool:
    """can_manage from the facts ``_authorized`` already read on this request;
    the old per-helper call only if they are absent (a stubbed _authorized)."""
    org_apps, _ = _mods()
    facts = getattr(getattr(request, "state", None), "app_authz_facts", None)
    if facts is not None:
        return org_apps.facts_can_manage(facts, viewer)
    return org_apps.can_manage(slug, viewer)


def _pinned(slug: str, viewer: str, spec: dict, request: Request | None = None):
    """(record, pin) that ``viewer`` gets: their pinned release, or the app as
    it is with pin None. Raises app_pins.PinBroken. With the ``request`` that
    ``_authorized`` just answered, an app nobody pinned costs nothing more."""
    facts = getattr(getattr(request, "state", None), "app_authz_facts", None)
    if facts is not None and not facts["pins"]:
        return spec, None
    from neo.domain import app_pins  # noqa: WPS433
    pin = app_pins.resolve(slug, viewer)
    return (pin.spec, pin) if pin else (spec, None)


def _pin_refused(e: Exception, spec: dict, *, as_json: bool = False) -> Response:
    """A pinned version that cannot be used: said in plain words, in the frame
    the app would have filled. Never the newer version in its place."""
    if as_json:
        return JSONResponse({"ok": False, "error": "pinned_version", "detail": str(e)},
                            status_code=409, headers=_app_headers(spec))
    return Response(str(e), status_code=409, media_type="text/plain; charset=utf-8",
                    headers=_app_headers(spec))


def _app_headers(spec: dict) -> dict:
    return {
        "Content-Security-Policy": app_csp(spec),
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        # An app surface is live — its owner edits it in place and expects the
        # next reload to show the edit (the lesson the attachment route already
        # learned for html/css/js). ETag still makes an unchanged file cheap.
        "Cache-Control": "private, no-cache",
    }


@router.get(_TOKEN_PREFIX + "{token}/" + _RESERVED + "/me")
def app_whoami(token: str, request: Request):
    ok = _authorized(request, token)
    if not ok:
        return _nf()
    slug, viewer, spec = ok
    return JSONResponse(
        {"slug": slug, "viewer": viewer, "display_name": spec.get("display_name") or slug,
         "can_manage": _can_manage(request, slug, viewer)},
        headers=_app_headers(spec),
    )


_HDR_SAFE = re.compile(r"^[A-Za-z0-9._%+@-]{1,254}$")


# The authz subrequest's OWN thread budget. As a sync ``def`` it
# ran in AnyIO's shared 40-slot pool, so a burst of service-app requests (305
# in a minute from one trackpad scroll) held every slot and
# /healthz, notifications and messages queued 3-6s behind it. A storm now
# queues against these 8 slots and nothing else.
_AUTHZ_LIMITER = anyio.CapacityLimiter(8)


@router.api_route(_TOKEN_PREFIX + "{token}/" + _RESERVED + "/authz",
                  methods=["GET", "HEAD"])
async def app_authz(token: str, request: Request):
    """The nginx ``auth_request`` subrequest, for an app that is a SERVICE.

    A static app is served by the web app, so ``_authorized`` runs inline on the way
    to the bytes. A service app is a process on loopback that nginx proxies to,
    and the browser is the one link in that chain we cannot trust: it holds the
    token and it can send any header it likes. So nginx asks THIS endpoint on
    every request and injects the answer, overwriting whatever the client sent.
    The service then reads ``X-Echo-Viewer`` and nothing else.

    Asking every time, rather than once at page load, is the whole point:
    ``_authorized`` re-checks can_view and the logout cutoff, so unsharing an
    app or signing out lands on the very next request. A session minted once
    and trusted afterwards would re-create the bug the cutoff was added to fix.

    WHY 401 AND NOT ``_refused()``: nginx's auth_request accepts 2xx, passes
    401 and 403 through, and turns anything else — a 302 included — into a 500.
    A human whose 12h token expired must not meet a 500, so the redirect to
    sign-in belongs in nginx (``error_page 401``), not in this answer. This
    endpoint only ever says yes or no.
    """
    ok = await anyio.to_thread.run_sync(_authorized, request, token,
                                        limiter=_AUTHZ_LIMITER)
    if not ok:
        return Response(status_code=401, headers=dict(_REFUSAL_HEADERS))
    slug, viewer, spec = ok
    # One service for everyone, in its owner's version: somebody fixed to
    # another version is not handed this one. 403 is all nginx can pass on.
    def _wrong_version() -> bool:
        from neo.domain import app_pins  # noqa: WPS433
        try:
            _s, pin = _pinned(slug, viewer, spec, request)
            return pin is not None and not app_pins.service_runs(pin)
        except app_pins.PinBroken:
            return True
    if await anyio.to_thread.run_sync(_wrong_version, limiter=_AUTHZ_LIMITER):
        return Response(status_code=403, headers=dict(_REFUSAL_HEADERS))
    # A service app with a key acts on whatever reaches it, and this question
    # does not carry the method: so not on a token that a turn asked for.
    if _minted_by_turn(token):
        from neo.domain import app_service  # noqa: WPS433
        from ..turn_routes import app_readers  # noqa: WPS433
        if (await anyio.to_thread.run_sync(app_service.credential_path, slug)
                or await anyio.to_thread.run_sync(app_readers, slug, viewer)):
            return Response(status_code=403, headers=dict(_REFUSAL_HEADERS))
    # The viewer came out of a signature we minted, so it cannot have been
    # tampered with — but a header is a place where a stray newline becomes a
    # second header, so the shape is checked rather than assumed.
    if not _HDR_SAFE.match(viewer or "") or not _HDR_SAFE.match(slug or ""):
        log.warning("app_authz refusing unsafe identity for slug=%r", slug)
        return Response(status_code=401, headers=dict(_REFUSAL_HEADERS))
    headers = dict(_REFUSAL_HEADERS)
    headers.update({
        "X-Echo-Viewer": viewer,
        "X-Echo-Can-Manage": "1" if _can_manage(request, slug, viewer) else "0",
        "X-Echo-Slug": slug,
    })
    return Response(status_code=200, headers=headers)


def _manager_check(org_apps, slug: str, viewer: str):
    """A memoised can_manage, asked only when a data_acl rule needs it."""
    memo: dict = {}

    def check() -> bool:
        if "v" not in memo:
            memo["v"] = bool(org_apps.can_manage(slug, viewer))
        return memo["v"]
    return check


@router.api_route(_TOKEN_PREFIX + "{token}/" + _RESERVED + "/data/{key}",
                  methods=["GET", "PUT", "DELETE"])
async def app_data(token: str, key: str, request: Request):
    """The app's memory. ``?scope=user`` (default) is the viewer's own.

    'user' is keyed by the person holding the token, so what you did in an app
    is yours and no other viewer's request can reach it. 'shared' is keyed to
    the app, for a surface two people work through together — anybody who can
    see the app can read and write it, which is what sharing an app means.

    Only the body read is async. Authorization and the data itself are
    SQLite (and a PUT is a write that waits for the state.db write lock), so
    both run in the threadpool: on the event loop they held every other
    request for as long as the lock was held (21s reads).
    """
    ok = await run_in_threadpool(_authorized, request, token)
    if not ok:
        return _nf()
    oversize = _too_big(request)
    if oversize is not None:
        return oversize
    body = None
    if request.method == "PUT":
        body = (await request.body()).decode("utf-8", "replace")
    return await run_in_threadpool(_app_data_sync, request, token, key, body)


def _app_data_sync(request: Request, token: str, key: str, body: str | None):
    org_apps, app_ui = _mods()
    # Asked again: the sender decides how long the body takes, and the app can
    # be someone else's by then. The stamp holds the answer until the write.
    got = _read_token_full(token)
    stamp = org_apps.record_stamp(got[0]) if got else None
    ok = _authorized(request, token)
    if not ok:
        return _nf()
    slug, viewer, spec = ok
    scope = (request.query_params.get("scope") or "user").strip().lower()
    hdrs = _app_headers(spec)
    # The record's data_acl may narrow a SHARED key to the app's managers.
    # A read the viewer may not make looks exactly like a missing key, so the
    # 404 discloses nothing about what exists.
    _mgr = _manager_check(org_apps, slug, viewer)
    op = "read" if request.method == "GET" else "write"
    if not app_ui.data_allowed(spec, key, op, scope=scope, is_manager=_mgr):
        if op == "read":
            return JSONResponse({"error": "no_value", "key": key}, status_code=404,
                                headers=hdrs)
        return JSONResponse({"error": "forbidden", "key": key,
                             "detail": "only this app's managers may change this key"},
                            status_code=403, headers=hdrs)
    if op == "write" and scope == "shared" and (_minted_by_turn(token) or turn_principal.by_turn()):
        from ..turn_routes import app_readers  # noqa: WPS433
        if app_readers(slug, viewer):
            return JSONResponse({"error": "refused", "detail":
                                 "Other people see what this app stores for everyone, so a turn "
                                 "cannot change it. The person changes it in the app."},
                                status_code=403, headers=hdrs)
    try:
        if request.method == "GET":
            val = app_ui.data_get(slug, key, scope=scope, viewer=viewer)
            if val is None:
                return JSONResponse({"error": "no_value", "key": key}, status_code=404,
                                    headers=hdrs)
            return JSONResponse({"key": key, "scope": scope, "value": val}, headers=hdrs)
        if request.method == "DELETE":
            return JSONResponse(
                {"ok": app_ui.data_delete(slug, key, scope=scope, viewer=viewer)},
                headers=hdrs)
        return JSONResponse(app_ui.data_put(slug, key, body or "", scope=scope,
                                            viewer=viewer, stamp=stamp),
                            headers=hdrs)
    except ValueError as e:
        return JSONResponse({"error": "refused", "detail": str(e)}, status_code=400,
                            headers=hdrs)


@router.get(_TOKEN_PREFIX + "{token}/" + _RESERVED + "/data")
def app_data_keys(token: str, request: Request):
    ok = _authorized(request, token)
    if not ok:
        return _nf()
    slug, viewer, spec = ok
    org_apps, app_ui = _mods()
    scope = (request.query_params.get("scope") or "user").strip().lower()
    _mgr = _manager_check(org_apps, slug, viewer)
    try:
        keys = [k for k in app_ui.data_keys(slug, scope=scope, viewer=viewer)
                if app_ui.data_allowed(spec, k, "read", scope=scope, is_manager=_mgr)]
        return JSONResponse({"scope": scope, "keys": keys},
                            headers=_app_headers(spec))
    except ValueError as e:
        return JSONResponse({"error": "refused", "detail": str(e)}, status_code=400,
                            headers=_app_headers(spec))


# --- app ACTIONS: changes made AS THE VIEWER (neo/domain/app_actions.py) ----


def _act_mod():
    _mods()
    from neo.domain import app_actions  # noqa: WPS433
    return app_actions


@router.get(_TOKEN_PREFIX + "{token}/" + _RESERVED + "/act")
def app_actions_list(token: str, request: Request):
    """The actions this app declares, and whether THIS viewer can run each
    one right now (connected with their own account, allowed by 'who')."""
    ok = _authorized(request, token)
    if not ok:
        return _nf()
    slug, viewer, spec = ok
    acts = _act_mod()
    try:
        spec, _pin = _pinned(slug, viewer, spec, request)
    except ValueError as e:
        return _pin_refused(e, spec, as_json=True)
    return JSONResponse(
        {"viewer": viewer,
         "actions": acts.list_for(slug, spec, viewer,
                                  can_manage=_mods()[0].can_manage(slug, viewer))},
        headers=_app_headers(spec))


@router.get(_TOKEN_PREFIX + "{token}/" + _RESERVED + "/act/_log")
def app_actions_log(token: str, request: Request):
    """Audit rows: a manager sees every viewer's, anyone else only their own."""
    ok = _authorized(request, token)
    if not ok:
        return _nf()
    slug, viewer, spec = ok
    acts = _act_mod()
    mine_only = not _mods()[0].can_manage(slug, viewer)
    try:
        limit = int(request.query_params.get("limit") or 50)
    except ValueError:
        limit = 50
    return JSONResponse(
        {"rows": acts.audit_rows(slug, viewer=viewer if mine_only else None, limit=limit),
         "scope": "mine" if mine_only else "all"},
        headers=_app_headers(spec))


@router.post(_TOKEN_PREFIX + "{token}/" + _RESERVED + "/act/{name}")
async def app_action_run(token: str, name: str, request: Request):
    """Run one declared action as the viewer. Body: {"params": {...},
    "dry_run": true|false}. dry_run DEFAULTS TO TRUE — applying a change is
    always an explicit ``"dry_run": false``."""
    ok = await run_in_threadpool(_authorized, request, token)
    if not ok:
        return _nf()
    slug, viewer, spec = ok
    try:
        spec, _pin = await run_in_threadpool(_pinned, slug, viewer, spec, request)
    except ValueError as e:
        return _pin_refused(e, spec, as_json=True)
    hdrs = _app_headers(spec)
    oversize = _too_big(request)
    if oversize is not None:
        return oversize
    try:
        raw = await request.body()
        body = json.loads(raw.decode("utf-8") or "{}") if raw else {}
    except (ValueError, UnicodeDecodeError):
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400, headers=hdrs)
    if not isinstance(body, dict):
        return JSONResponse({"ok": False, "error": "bad_json"}, status_code=400, headers=hdrs)
    dry = body.get("dry_run", True)
    if not isinstance(dry, bool):
        return JSONResponse({"ok": False, "error": "dry_run must be true or false"},
                            status_code=400, headers=hdrs)
    # A script is only TOLD that a run is dry, so for one a turn may not even ask.
    entry = (_act_mod().declared(spec).get(name) or {}).get("entry")
    if (entry or not dry) and (_minted_by_turn(token) or turn_principal.by_turn()):
        return JSONResponse({"ok": False, "error": "human_tap_only",
                             "detail": "Applying an app's action is the person's own tap"},
                            status_code=403, headers=hdrs)
    acts = _act_mod()

    def _perform():
        return acts.perform(slug, spec, name, viewer=viewer,
                            can_manage=_mods()[0].can_manage(slug, viewer),
                            params=body.get("params"), dry_run=dry)

    out = await run_in_threadpool(_perform)
    return JSONResponse(dict(out), status_code=out.status, headers=hdrs)


@router.api_route(_TOKEN_PREFIX + "{token}", methods=["GET", "HEAD"])
@router.api_route(_TOKEN_PREFIX + "{token}/", methods=["GET", "HEAD"])
def app_root(token: str, request: Request):
    ok = _authorized(request, token)
    if not ok:
        return _refused(request)
    slug, viewer, spec = ok
    _, app_ui = _mods()
    try:
        spec, pin = _pinned(slug, viewer, spec, request)
    except ValueError as e:
        return _pin_refused(e, spec)
    entry = pin.entry if pin else app_ui.entry_for(slug)
    if not entry:
        return _nf()
    # Relative, so it stays inside this token's prefix. The redirect must
    # carry the app's own headers: browsers enforce frame-ancestors on 3xx
    # responses too, and a bare RedirectResponse would get the global
    # frame-ancestors 'none' from CSPMiddleware's setdefault — which is
    # exactly how the SPA's iframe came to show "This content is blocked"
    # while a direct fetch of index.html worked.
    return RedirectResponse(f"{_TOKEN_PREFIX}{token}/{entry}", status_code=302,
                            headers=_app_headers(spec))


# --- the card snapshot: Home paints an app card from its last loaded view ---
#
# A widget card is the app's page on its OWN origin, so Neo can neither read
# its DOM nor cache what it showed: every return to Home re-ran it from blank
# -> "Loading -" -> data (~10 s for a spend card). This
# script rides along in every HTML page we serve. Only when the page is FRAMED
# does it do anything: once the page goes quiet (no fetch/XHR in flight and no
# DOM change for 1 s, or 20 s at most) it posts a script-free copy of what it
# shows to Neo's origin and nowhere else. Home stores it per account and
# paints it, inert (sandbox="", no scripts), over the live frame until the live
# frame posts its own. The app can always read its own page, so handing its
# viewer's Neo a copy of what that viewer is looking at grants nothing new.
#
# The same script also reports the page's CONTENT HEIGHT, so
# Home's app cards size to fit what they hold. A cross-origin frame can't be
# measured from outside, so the page says how tall it is and Home sizes the
# card to it (lib/cardHeight.ts checks the frame window AND origin, clamps,
# and refuses a viewport-tied height that would grow forever). A number is
# all it sends: how tall the app's own page is tells Neo nothing private.
# Measured from the body's children, not documentElement.scrollHeight alone,
# which never reports less than the frame and so could only ever grow.

SNAPSHOT_VERSION = "2"
SNAPSHOT_MAX_CHARS = 400_000

_SNAPSHOT_JS = r"""(function(){try{
if(window.parent===window)return;
var T=__TARGET__,MAX=__MAX__,t0=Date.now(),busy=0,last=Date.now(),sent=0,prev='';
function post(m){for(var i=0;i<T.length;i++){try{window.parent.postMessage(m,T[i]);}catch(e){}}}
function done(){busy=Math.max(0,busy-1);last=Date.now();}
var f=window.fetch;if(f){window.fetch=function(){busy++;var p;try{p=f.apply(this,arguments);}catch(e){done();throw e;}p.then(done,done);return p;};}
var X=window.XMLHttpRequest&&XMLHttpRequest.prototype,xs=X&&X.send;
if(xs){X.send=function(){busy++;this.addEventListener('loadend',done);return xs.apply(this,arguments);};}
function dataUrl(el,w,h){var c=document.createElement('canvas');c.width=w;c.height=h;c.getContext('2d').drawImage(el,0,0);return c.toDataURL('image/png');}
function shot(){
 var src=document.documentElement,cl=src.cloneNode(true);
 var a=src.querySelectorAll('canvas'),b=cl.querySelectorAll('canvas');
 for(var i=0;i<a.length&&i<b.length;i++){var im=document.createElement('img');try{im.src=a[i].toDataURL('image/png');}catch(e){}
  im.setAttribute('style',a[i].getAttribute('style')||'');im.className=a[i].className;
  im.style.width=a[i].clientWidth+'px';im.style.height=a[i].clientHeight+'px';b[i].replaceWith(im);}
 a=src.querySelectorAll('img');b=cl.querySelectorAll('img');
 for(i=0;i<a.length&&i<b.length;i++){var s=b[i].getAttribute('src')||'';if(/^data:/.test(s))continue;
  try{if(!a[i].complete||!a[i].naturalWidth)throw 0;b[i].setAttribute('src',dataUrl(a[i],a[i].naturalWidth,a[i].naturalHeight));}catch(e){b[i].removeAttribute('src');}
  b[i].removeAttribute('srcset');}
 a=src.querySelectorAll('input,textarea,select');b=cl.querySelectorAll('input,textarea,select');
 for(i=0;i<a.length&&i<b.length;i++){if(a[i].type==='checkbox'||a[i].type==='radio'){if(a[i].checked)b[i].setAttribute('checked','');}else if(a[i].tagName==='TEXTAREA'){b[i].textContent=a[i].value;}else if(a[i].tagName!=='SELECT'){b[i].setAttribute('value',a[i].value);}}
 var css='';for(i=0;i<document.styleSheets.length;i++){try{var r=document.styleSheets[i].cssRules;for(var j=0;j<r.length;j++)css+=r[j].cssText+'\n';}catch(e){}}
 var kill=cl.querySelectorAll('script,noscript,iframe,object,embed,link,style,base,meta[http-equiv]');for(i=0;i<kill.length;i++)kill[i].remove();
 var all=cl.querySelectorAll('*');for(i=0;i<all.length;i++){var at=all[i].attributes;for(j=at.length-1;j>=0;j--){if(/^on/i.test(at[j].name))all[i].removeAttribute(at[j].name);}}
 var head=cl.querySelector('head')||cl.insertBefore(document.createElement('head'),cl.firstChild);
 var st=document.createElement('style');st.textContent=css+'\nhtml,body{overflow:hidden!important}';head.appendChild(st);
 var mc=document.createElement('meta');mc.setAttribute('charset','utf-8');head.insertBefore(mc,head.firstChild);
 var sy=src.scrollTop||document.body&&document.body.scrollTop||0;
 return '<!doctype html>'+cl.outerHTML.replace('<body','<body data-neo-snapshot="1" data-scroll="'+sy+'"');}
function tick(){
 var now=Date.now(),quiet=busy===0&&now-last>=1000,first=!sent;
 if(!(first?(quiet||now-t0>20000):(quiet&&now-sent>=30000)))return;
 var h;try{h=shot();}catch(e){return;}
 if(h===prev){sent=now;return;}
 if(h.length>MAX){sent=now;return;}
 prev=h;sent=now;post({type:'neo:card-snapshot',v:__V__,html:h});}
var lastH=-1;
function tall(){var d=document.documentElement,b=document.body;if(!b)return 0;
 var vh=window.innerHeight||d.clientHeight,bot=0,k=b.children,cs;
 for(var i=0;i<k.length;i++){cs=getComputedStyle(k[i]);if(cs.position==='fixed'||cs.display==='none')continue;
  var r=k[i].getBoundingClientRect();if(r.height===0&&r.width===0)continue;bot=Math.max(bot,r.bottom+(window.scrollY||0)+(parseFloat(cs.marginBottom)||0));}
 cs=getComputedStyle(b);var h=Math.ceil(bot+(parseFloat(cs.paddingBottom)||0)+(parseFloat(cs.borderBottomWidth)||0)+(parseFloat(cs.marginBottom)||0));
 var sh=Math.max(d.scrollHeight,b.scrollHeight);if(sh>vh+1)h=Math.max(h,sh);return h>0?h:0;}
function size(){var h;try{h=tall();}catch(e){return;}if(!h||Math.abs(h-lastH)<1)return;lastH=h;
 post({type:'neo:card-height',v:__V__,h:h,vh:window.innerHeight||0});}
function arm(){try{new MutationObserver(function(){last=Date.now();}).observe(document.documentElement,{subtree:true,childList:true,attributes:true,characterData:true});}catch(e){}
 try{var ro=new ResizeObserver(function(){size();});ro.observe(document.documentElement);if(document.body)ro.observe(document.body);}catch(e){}
 window.addEventListener('load',size);size();
 setInterval(function(){tick();size();},500);}
if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',arm);else arm();
}catch(e){}})();"""


def snapshot_script() -> str:
    """The inline <script> injected into an app's HTML pages. Posts only to
    Neo's own origin; refuses to exist when that origin isn't configured
    (``"*"`` would hand the view to whoever framed it)."""
    origins = main_origins()
    if not origins:
        return ""
    js = (_SNAPSHOT_JS.replace("__TARGET__", json.dumps(origins))
          .replace("__MAX__", str(SNAPSHOT_MAX_CHARS))
          .replace("__V__", SNAPSHOT_VERSION))
    return '<script data-neo-snapshot="' + SNAPSHOT_VERSION + '">' + js + "</script>"


def with_snapshot(content: bytes) -> bytes:
    """``content`` with the snapshot script as the first thing in <head>
    (before the app's own scripts, so its fetch wrapper sees their loads)."""
    tag = snapshot_script()
    if not tag:
        return content
    raw = tag.encode()
    m = re.search(rb"<head[^>]*>", content, re.I)
    if m:
        return content[:m.end()] + raw + content[m.end():]
    m = re.search(rb"<html[^>]*>", content, re.I)
    if m:
        return content[:m.end()] + raw + content[m.end():]
    return raw + content


@router.api_route(_TOKEN_PREFIX + "{token}/{path:path}", methods=["GET", "HEAD"])
def app_file(token: str, path: str, request: Request):
    ok = _authorized(request, token)
    if not ok:
        return _refused(request)
    slug, viewer, spec = ok
    _, app_ui = _mods()
    try:
        spec, pin = _pinned(slug, viewer, spec, request)
        row = pin.read(path) if pin else None
    except ValueError as e:
        return _pin_refused(e, spec)
    # A site split across overflow records (org key apps_public) is one
    # origin for a signed-in viewer too, or the launcher shows it half-broken.
    from . import legacy_static
    for store in () if pin else legacy_static.file_stores(slug):
        row = app_ui.get_file(store, path)
        if row:
            break
    if not row:
        return _nf()
    if not app_ui.servable_over_http(row["path"]):
        # A service app may ship a native addon so its own process can load
        # it; the web never hands one out. 404, like anything else that is
        # not there as far as this origin is concerned.
        return _nf()
    headers = _app_headers(spec)
    html = str(row["content_type"] or "").lower().startswith("text/html")
    # The injected snapshot script is part of what an HTML page IS, so its
    # version is part of the tag: a new script must not 304 to an old copy.
    tag = str(row["sha256"])[:32] + (("-s" + SNAPSHOT_VERSION) if html else "")
    headers["ETag"] = '"' + tag + '"'
    if request.headers.get("if-none-match") == headers["ETag"]:
        return Response(status_code=304, headers=headers)
    body = b"" if request.method == "HEAD" else bytes(row["content"])
    if html and body:
        body = with_snapshot(body)
    return Response(content=body, media_type=row["content_type"], headers=headers)


# --- Echo-host routes: the manifest, the writes, and the launch URL --------


MAX_BODY_BYTES = 5 * 1024 * 1024


def _too_big(request: Request) -> JSONResponse | None:
    """Refuse an oversized write from the Content-Length, before reading it.

    The storage layer caps what it will STORE; this caps what we will hold in
    memory to find that out. Without it, "the file is too big" costs a full
    upload of whatever someone felt like sending.
    """
    try:
        n = int(request.headers.get("content-length") or 0)
    except ValueError:
        return JSONResponse({"error": "refused", "detail": "bad content-length"},
                            status_code=400)
    if n > MAX_BODY_BYTES:
        return JSONResponse(
            {"error": "refused",
             "detail": f"body is over the {MAX_BODY_BYTES // 1024 // 1024} MB limit"},
            status_code=413)
    return None


def _signed_in(request: Request):
    user = _user_from_session(request)
    if not user:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
    return (user.get("email") or "").strip().lower(), None


@router.get("/api/apps/{slug}/ui")
def api_ui_manifest(slug: str, request: Request):
    """What this app ships, and whether you may change it."""
    me, err = _signed_in(request)
    if err:
        return err
    org_apps, app_ui = _mods()
    if not org_apps.can_view(slug, me):
        return JSONResponse({"error": "not_found"}, status_code=404)
    summary = app_ui.ui_summary(slug)
    # Spelled out rather than spread: ui_summary's "files" is a COUNT, and
    # merging it in silently replaced the actual file list with an integer.
    return JSONResponse({
        "slug": slug,
        "files": app_ui.list_files(slug),
        "versions": app_ui.list_versions(slug),
        "can_manage": org_apps.can_manage(slug, me),
        "host": app_host(slug),
        "configured": host_template() is not None,
        "file_count": summary["files"],
        "bytes": summary["bytes"],
        "entry": summary["entry"],
        "version": summary["version"],
    })


# --- the NATIVE stat card --------------------------------------------------
#
# A dashboard card whose whole job is a number should not be a cross-origin
# iframe of someone's HTML. `dashboard.mode = "stat"` renders in Neo's own
# page, from the app's own data store, so it needs no app host, no frame-src,
# and no app code on the page at all.
#
# The payload a script writes is DATA — someone's return value, not reviewed
# code — so it is normalised HERE, once, into a closed render-ready shape.
# The browser never sees a field this function did not put there.
#
#   {"value": 1234.50,            # optional; else the sum of the sources
#    "currency": "USD",           # optional
#    "label": "October 2026",     # optional (or period.label)
#    "note": "...",               # optional one-liner
#    "sources": {                 # optional; one entry per contributing feed
#       "org_api": {"label": "Org API", "detail": "47 line items",
#                   "amount": 1234.50, "as_of": "2026-10-13T19:57:54Z"}}}
#
# A source whose amount is null renders as "Not pulled yet" rather than a
# zero: a missing figure and a figure of zero are different facts, and a card
# that quietly shows $0 for an unread feed is lying.

_STAT_MAX_ROWS = 8
_STAT_MAX_TEXT = 120


def _clip(v, limit: int = _STAT_MAX_TEXT) -> str | None:
    if v is None or isinstance(v, (dict, list, bool)):
        return None
    s = str(v).strip()
    return s[:limit] or None


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(str(v).replace(",", "").replace("$", "").strip())
    except (TypeError, ValueError):
        return None


def _epoch(v):
    """ISO-8601 (with or without Z) or epoch seconds -> epoch seconds."""
    n = _num(v)
    # A bare number here is epoch seconds; an ISO string parses below. The
    # guard keeps "2026" from being read as 2026 seconds past 1970.
    if n is not None and not isinstance(v, str):
        return n
    if isinstance(v, str) and v.strip():
        s = v.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return None


def _money(amount: float | None, currency: str | None) -> str | None:
    if amount is None:
        return None
    body = f"{amount:,.2f}"
    if not currency:
        # No currency declared: it is a count, not money. Drop a trailing .00
        # so "18 sites" does not render as "18.00".
        return body[:-3] if body.endswith(".00") else body
    if currency.upper() == "USD":
        return f"${body}"
    return f"{body} {currency.upper()}"


_CHART_MAX_POINTS = 62   # two months of daily buckets
_CHART_MAX_SERIES = 5   # exactly the categorical slots the UI defines


def _chart(raw: dict) -> dict | None:
    """A stacked daily series, sanitised to a closed shape or dropped.

    Same boundary rule as the rest of the card: what an app stored is script
    output, so nothing passes through unchecked. Values are clamped to >= 0 —
    a stacked area cannot carry a negative band, and one junk value must not
    invert the whole stack. Series lengths are forced to the day count.
    """
    ch = raw.get("chart")
    if not isinstance(ch, dict):
        return None
    days, series = ch.get("days"), ch.get("series")
    if not isinstance(days, list) or not isinstance(series, list):
        return None
    days = [_clip(str(d), 10) for d in days[:_CHART_MAX_POINTS] if d]
    if len(days) < 2:
        return None
    out = []
    for s in series[:_CHART_MAX_SERIES]:
        if not isinstance(s, dict) or not isinstance(s.get("values"), list):
            continue
        vals = [max(_num(v) or 0.0, 0.0) for v in s["values"][:len(days)]]
        vals += [0.0] * (len(days) - len(vals))
        out.append({"name": _clip(s.get("name"), 40) or "Series",
                    "values": [round(v, 2) for v in vals]})
    if not out or not any(v for s in out for v in s["values"]):
        return None
    # Trim TRAILING empty days. A provider that bills in daily chunks returns
    # no bucket at all for the day in progress, so the newest column would be
    # padded to zero and the stack would dive to the floor at the right edge —
    # reading as "spend stopped" when it means "not reported yet". Interior
    # zeros are left alone: a genuine $0 day is data.
    last = max((i for s in out for i, v in enumerate(s["values"]) if v), default=-1)
    if last + 1 < len(days):
        days = days[: last + 1]
        for s in out:
            s["values"] = s["values"][: last + 1]
    if len(days) < 2:
        return None
    return {"unit": _clip(ch.get("unit"), 8), "days": days, "series": out}


def normalise_stat(raw) -> dict:
    """Turn whatever an app stored into the closed shape Home renders."""
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = None
    if not isinstance(raw, dict):
        return {"value": None, "label": None, "rows": [], "as_of": None,
                "note": None, "chart": None, "empty": True}

    currency = _clip(raw.get("currency"), 8)
    srcs = raw.get("sources")
    rows, stamps, total, counted = [], [], 0.0, 0
    if isinstance(srcs, dict):
        for sid, src in list(srcs.items())[:_STAT_MAX_ROWS]:
            if not isinstance(src, dict):
                continue
            amount = _num(src.get("amount", src.get("value")))
            when = _epoch(src.get("as_of"))
            if amount is not None:
                total += amount
                counted += 1
            if when is not None:
                stamps.append(when)
            rows.append({
                "id": _clip(sid, 64),
                "label": _clip(src.get("label")) or _clip(sid, 64),
                "detail": _clip(src.get("detail")),
                "value": _money(amount, currency),
                "as_of": when,
                "pending": amount is None,
            })

    value = _num(raw.get("value"))
    if value is None and counted:
        value = total
    top_as_of = _epoch(raw.get("as_of"))
    if top_as_of is not None:
        stamps.append(top_as_of)
    period = raw.get("period") if isinstance(raw.get("period"), dict) else {}
    return {
        "value": _money(value, currency),
        "label": _clip(raw.get("label")) or _clip(period.get("label")),
        "rows": rows,
        "as_of": max(stamps) if stamps else None,
        "note": _clip(raw.get("note"), 240),
        "chart": _chart(raw),
        # Nothing to show at all is a state the card must RENDER ("waiting for
        # its first run"), not a blank tile that looks broken.
        "empty": value is None and not rows,
    }


@router.get("/api/apps/{slug}/card")
def api_stat_card(slug: str, request: Request):
    """The data behind a natively-rendered dashboard card."""
    me, err = _signed_in(request)
    if err:
        return err
    org_apps, app_ui = _mods()
    if not org_apps.can_view(slug, me):
        return JSONResponse({"error": "not_found"}, status_code=404)
    spec = org_apps.get_spec(slug) or {}
    if _retired(org_apps, slug):
        return JSONResponse({"error": "not_found"}, status_code=404)
    dash = spec.get("dashboard") if isinstance(spec.get("dashboard"), dict) else {}
    key = (dash.get("data_key") or "card").strip()
    # READ IN THE SCOPE ITS PRODUCER WRITES. Hardcoding "user" here made every
    # card per-person, so a card over a number the whole org shares (a
    # usage total) was permanently empty for everyone except the one viewer
    # the producer was pinned to — sharing the record could not fix it, and
    # neither could Refresh. The viewer stays the SIGNED-IN person, never the
    # producer's declared one: a 'user'-scoped card must keep showing you your
    # own row, not somebody else's.
    feed = org_apps.card_feed(slug) or {}
    scope = feed.get("scope") if feed.get("scope") in app_ui.DATA_SCOPES else "user"
    try:
        # The card is just another reader: a managers-only key stays empty for
        # everyone else rather than leaking through the Home grid.
        if app_ui.data_allowed(spec, key, "read", scope=scope,
                               is_manager=_manager_check(org_apps, slug, me)):
            raw = app_ui.data_get(slug, key, scope=scope, viewer=me)
        else:
            raw = None
    except Exception as e:  # noqa: BLE001 — a bad record must not 500 the Home grid
        log.warning("stat card %s/%s unreadable: %s", slug, key, e)
        raw = None
    card = normalise_stat(raw)
    card["slug"] = slug
    card["key"] = key
    card["scope"] = scope
    return JSONResponse(card)


@router.get("/api/apps/{slug}/summary")
def api_app_summary(slug: str, request: Request):
    """What the thread's app card shows: which app, what version, when it last
    changed — read LIVE, never copied into the card's meta.

    An app is edited in place, so a version number written into a chat message
    is wrong the next time anyone pushes to it. The card therefore carries only
    the slug and re-reads this on render, the same way the progress card
    re-reads its feed.

    404 (not 403) for an app this person may not see: a card someone pasted
    into a thread must not become a way to learn that an app exists.
    """
    me, err = _signed_in(request)
    if err:
        return err
    org_apps, app_ui = _mods()
    if not org_apps.can_view(slug, me):
        return JSONResponse({"error": "not_found"}, status_code=404)
    spec = org_apps.get_spec(slug) or {}
    summary = app_ui.ui_summary(slug)
    newest = max(
        (int(f["updated_at"] or 0) for f in app_ui.list_files(slug)), default=0
    )
    return JSONResponse({
        "slug": slug,
        "display_name": spec.get("display_name") or slug,
        "icon": spec.get("icon"),
        "category": spec.get("category"),
        "kind": spec.get("kind"),
        "archived": _retired(org_apps, slug),
        "version": summary["version"],
        "files": summary["files"],
        "bytes": summary["bytes"],
        "entry": summary["entry"],
        "updated_at": newest or None,
        "can_open": bool(summary["entry"]) and host_template() is not None,
        "can_manage": org_apps.can_manage(slug, me),
        "host": app_host(slug),
    })


@router.post("/api/apps/{slug}/ui/token")
def api_ui_token(slug: str, request: Request):
    """Mint the capability URL this person's browser should open.

    404, not 403, when they may not see it: whether an app they have no access
    to EXISTS is not a thing this endpoint should tell them.
    """
    me, err = _signed_in(request)
    if err:
        return err
    org_apps, app_ui = _mods()
    if not org_apps.can_view(slug, me) or _retired(org_apps, slug):
        return JSONResponse({"error": "not_found"}, status_code=404)
    if host_template() is None:
        return JSONResponse({
            "error": "apps_host_not_configured",
            "detail": "App UIs are served from their own hostname. Set "
                      "the org setting apps_base_domain (or NEO_APPS_HOST_TEMPLATE, e.g. '{slug}.apps.neo.example.org') "
                      "and point DNS + nginx at it — see the apps-host server block in tools/nginx/.",
        }, status_code=503)
    try:
        spec, pin = _pinned(slug, me, org_apps.get_spec(slug) or {})
    except ValueError as e:
        return JSONResponse({"error": "pinned_version", "detail": str(e)}, status_code=409)
    if not (pin.entry if pin else app_ui.entry_for(slug)):
        return JSONResponse({"error": "no_ui",
                             "detail": f"{slug} has no index.html yet"}, status_code=404)
    token = mint_token(slug, me)
    out = {"url": app_url(slug, me, token=token), "host": app_host(slug),
           "expires_in": TOKEN_MAX_AGE}
    # The compact page the Home widget frames instead of the whole app
    # (dashboard.path, validated on the record). Same token, same origin —
    # only the path differs, so the widget needs no second mint. A second
    # mint on the next clock second would hand url and card_url DIFFERENT
    # tokens, so the one minted above is passed to both.
    card_path = _card_path(spec)
    if card_path:
        out["card_url"] = app_url(slug, me, card_path, token=token)
    return JSONResponse(out)


def _card_path(spec: dict) -> str | None:
    dash = spec.get("dashboard") if isinstance(spec.get("dashboard"), dict) else {}
    path = dash.get("path")
    try:
        from neo.domain import org_apps as _oa  # noqa: WPS433

        ok = _oa.valid_card_path(path)
    except Exception:  # noqa: BLE001 — never 500 a launch over a card hint
        ok = False
    return str(path) if ok else None


@router.api_route("/api/apps/{slug}/ui/files/{path:path}", methods=["PUT", "DELETE"])
async def api_ui_write(slug: str, path: str, request: Request):
    """Update an app in place. Owner or super admin, same gate as its script."""
    me, err = _signed_in(request)
    if err:
        return err
    oversize = _too_big(request)
    if oversize is not None:
        return oversize
    _, app_ui = _mods()
    try:
        if request.method == "DELETE":
            return JSONResponse({"ok": app_ui.delete_file(slug, path, actor=me),
                                 "files": app_ui.list_files(slug)})
        out = app_ui.put_file(slug, path, await request.body(), actor=me)
        return JSONResponse({"ok": True, **out, "files": app_ui.list_files(slug)})
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    except ValueError as e:
        return JSONResponse({"error": "refused", "detail": str(e)}, status_code=400)


@router.post("/api/apps/{slug}/ui/restore")
async def api_ui_restore(slug: str, request: Request):
    me, err = _signed_in(request)
    if err:
        return err
    _, app_ui = _mods()
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    try:
        out = app_ui.restore_version(slug, int((body or {}).get("version") or 0), actor=me)
    except PermissionError:
        return JSONResponse({"error": "owner_only"}, status_code=403)
    except ValueError as e:
        return JSONResponse({"error": "refused", "detail": str(e)}, status_code=400)
    return JSONResponse({"ok": True, **out, "files": app_ui.list_files(slug)})


def register_router(app) -> None:
    app.include_router(router)
    app.add_middleware(AppHostMiddleware)
