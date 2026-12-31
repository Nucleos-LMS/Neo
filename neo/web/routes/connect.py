"""``/api/connect/*`` — the Connect wizard's backend.

Connect used to be ``<a href={row.start_route}>``. A navigation has no state,
which is why nothing could ever come back to the user for a 2FA code, and why
a method that turned out to be blocked was a dead end rather than a fork.
Here it is a SESSION (``neo.web.connect_session``) driven over a ranked ladder
of methods (``neo.web.connect_flow``):

    GET  /api/connect/{app_id}                 the ladder + what Neo will do
    POST /api/connect/{app_id}/session         start an attempt
    GET  /api/connect/sessions/{sid}           poll the state machine
    POST /api/connect/sessions/{sid}/advance   commit to the chosen method
    POST /api/connect/sessions/{sid}/fallback  try the next rung
    POST /api/connect/sessions/{sid}/verify    probe, then connect | fall back
    POST /api/connect/sessions/{sid}/cancel    abandon
    POST /api/connect/{app_id}/request-access  ask whoever can unblock it

No credential is read or written here. The actual capture stays where it
already works — the streamed browser's Save, the OAuth callback, the API-key
POST — so there is still exactly one write path per method.
"""
from __future__ import annotations

import logging
import time
import uuid
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .auth import _user_from_session

router = APIRouter(prefix="/api")
log = logging.getLogger("neo.web.connect")


def _unauth() -> JSONResponse:
    return JSONResponse({"error": "unauthenticated"}, status_code=401)


def _email(user: dict[str, Any] | None) -> str:
    return ((user or {}).get("email") or "").strip().lower()


# ---------------------------------------------------------------------------
# What Neo will be able to do — the plain-language promise on screen 2.
# ---------------------------------------------------------------------------
#
# Deliberately generic per CATEGORY rather than per app: a capability line is
# a claim about what Neo does, and an unverified per-app claim is exactly the
# thing that must never get typed (see the never-assert-capabilities rule).
# Anything app-specific belongs on the catalog App's own description.

_CAPABILITIES: dict[str, tuple[str, ...]] = {
    # Keyed on the REGISTRY's own category strings — keep these in step with
    # integrations_registry.CATEGORY_ORDER.
    "Sales & CRM": (
        "Look up accounts, contacts and opportunities",
        "Pull a record's history into a draft or a recap",
        "Answer pipeline questions in chat",
    ),
    "Microsoft 365": (
        "Read the mail, meetings and files you ask about",
        "Draft replies and invites for you to send",
    ),
    "Identity & login": (
        "Read the mail, calendar and files you ask about",
        "Draft replies and invites for you to send",
    ),
    "Meetings": (
        "Pull up a call's transcript, summary and action items",
        "Turn a meeting into a follow-up you can send",
    ),
    "Productivity": (
        "Find and read the pages, docs and tasks you ask about",
        "Create and update items you ask for",
    ),
    "Finance": (
        "Look up spend, cards and transactions you ask about",
        "Pull the numbers into an answer or a draft",
    ),
    "Operations": (
        "Read the records you ask about",
        "Create and update items you ask for",
    ),
    "Security & Compliance": (
        "Read control and evidence status you ask about",
    ),
    "Developer tools": (
        "Read repositories, pull requests and issues you ask about",
    ),
    "Marketing & Social": (
        "Read the posts and pages you ask about",
        "Draft posts for you to approve before anything publishes",
    ),
    "Commerce": (
        "Look up orders, carts and listings you ask about",
    ),
    "Travel": (
        "Read your trips and reservations",
    ),
    "Default": (
        "Read the records you ask about",
        "Use them to answer questions and draft work",
    ),
}

_NEVER_WRITES = "Nothing is written back without your approval"


def _capabilities(app_id: str, rows: list[dict[str, Any]],
                  viewer: str | None = None) -> list[str]:
    """Category comes off the REGISTRY row, not the status payload.

    ``status_for`` deliberately returns no category (it describes a
    credential, not a shelf), so reading one off these dicts silently
    produced the generic copy for every app (caught in the first render).
    """
    cat = next((r.get("category") for r in rows if r.get("category")), None)
    if not cat:
        try:
            from neo.core import integrations_registry  # noqa: WPS433
            for row in rows:
                integ = integrations_registry.get_integration(
                    str(row.get("slug") or ""), viewer=viewer)
                if integ is not None and integ.category:
                    cat = integ.category
                    break
        except Exception:  # noqa: BLE001 — generic copy is a fine fallback
            pass
    base = _CAPABILITIES.get(str(cat or ""), _CAPABILITIES["Default"])
    return [*base, _NEVER_WRITES]


# ---------------------------------------------------------------------------
# Ladder lookup
# ---------------------------------------------------------------------------


def _rows_for(user_email: str) -> dict[str, list[dict[str, Any]]]:
    """``app_id -> status rows``, scoped to this viewer's own namespace."""
    from neo.core import integrations_registry  # noqa: WPS433

    from .. import app_catalog  # noqa: WPS433

    payload = integrations_registry.list_groups(user_email or None)
    out: dict[str, list[dict[str, Any]]] = {}
    for row in payload.get("rows") or []:
        slug = str(row.get("slug") or "")
        app_id = app_catalog.SLUG_TO_APP.get(slug, slug)
        out.setdefault(app_id, []).append(row)
    return out


def _app_meta(app_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    from .. import app_catalog  # noqa: WPS433

    app = app_catalog.APPS.get(app_id)
    if app:
        return {"id": app.id, "name": app.name, "description": app.description,
                "icon": app.icon, "multi_account": app.multi_account}
    first = rows[0] if rows else {}
    return {
        "id": app_id,
        "name": str(first.get("display_name") or app_id),
        "description": str(first.get("note") or ""),
        "icon": str(first.get("icon") or app_id),
        "multi_account": False,
    }


def _ladder(app_id: str, user_email: str) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    from .. import connect_flow  # noqa: WPS433

    rows = _rows_for(user_email).get(app_id, [])
    meta = _app_meta(app_id, rows)
    return connect_flow.ladder_for(app_id, rows), rows, meta


# ---------------------------------------------------------------------------
# Plain-language access (slice 3)
# ---------------------------------------------------------------------------
#
# For apps a connection PROVIDER owns (Microsoft 365, Google, Slack), the
# sheet shows what THIS connect actually asks for, one sentence per
# permission, from ``conn_providers``. Other apps keep the category copy in
# ``capabilities``. Unknown permissions are shown, never dropped.


def _requested_for(provider_id: str, slug: str) -> list[str]:
    from neo.core import conn_providers as cp  # noqa: WPS433

    live: list[str] = []
    try:
        if provider_id == "microsoft":
            from ..auth import microsoft_signin_scopes  # noqa: WPS433
            live = microsoft_signin_scopes().split()
        elif provider_id == "google":
            from .auth import GOOGLE_CONNECT_TARGETS  # noqa: WPS433
            live = list((GOOGLE_CONNECT_TARGETS.get(slug) or {}).get("scopes") or [])
    except Exception:  # noqa: BLE001 -- provider defaults are a fine fallback
        log.warning("connect: live scope list unreadable for %s", slug, exc_info=True)
    return cp.requested_scopes(provider_id, live)


def _access(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """``{"provider", "provider_ready", "access"}`` for the sheet.

    ``provider`` is None (and ``access`` empty) for apps no provider owns.
    ``provider_ready`` False means the org admin has not set the provider up,
    so the sheet offers "Ask my admin" instead of a sign-in button.
    """
    from neo.core import conn_providers as cp  # noqa: WPS433

    for row in rows:
        slug = str(row.get("slug") or "")
        p = cp.for_slug(slug)
        if p is None:
            continue
        return {
            "provider": p.id,
            "provider_ready": cp.signin_ready(p.id),
            "access": p.describe_access(_requested_for(p.id, slug)),
        }
    return {"provider": None, "provider_ready": True, "access": []}


# ---------------------------------------------------------------------------
# Set up once for everyone (an app that ships with Neo)
# ---------------------------------------------------------------------------

_SUPER_ROLES = ("super_admin", "owner")


def _super_admins(request: Request) -> list[dict[str, str]]:
    """The people who can set an app up, as {email, name}. Not a row that was
    only ever a test's: a stray test start once seeded a reserved address
    (alex@example.com) as owner in a live database, and this screen then
    promised people that "alex" had been asked."""
    from neo.core.storage import _is_reserved_email  # noqa: WPS433
    store = request.app.state.store
    out: list[dict[str, str]] = []
    for u in getattr(store, "_base", store).list_users() or []:
        email = (u.get("email") or "").strip().lower()
        if not email or (u.get("role") or "").strip().lower() not in _SUPER_ROLES:
            continue
        never_used = (u.get("name") is None and u.get("provider") is None
                      and u.get("last_seen_at") == u.get("created_at"))
        if never_used and _is_reserved_email(email):
            continue
        out.append({"email": email, "name": u.get("name") or email})
    return out


def _org_setup(request: Request, app_id: str, email: str,
               rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The org half of a shipped app, or None when it has none.

    ``state``: "removed" (somebody took it out of this Neo; a super admin can
    add it back), "needs_setup" (its keys are not all saved) or "ready"."""
    from neo.domain import app_auth, app_seed, org_setup  # noqa: WPS433
    from .. import app_catalog  # noqa: WPS433

    here = {str(r.get("slug") or "") for r in rows}
    mine = [s for s in app_seed.seeds()
            if app_catalog.SLUG_TO_APP.get(s, s) == app_id]
    supers = _super_admins(request)
    base = {"can_manage": email in {u["email"] for u in supers},
            "can_set_up": [u["name"] for u in supers]}
    for slug in mine:
        if slug in here:
            oauth = app_seed.seeds()[slug]["spec"].get("oauth") or {}
            missing = org_setup.missing(slug)
            if not org_setup.declared(slug):
                if not isinstance(oauth.get("setup"), dict):
                    continue           # each person signs in or adds a key
                missing = [] if app_auth.has_client(slug) else ["Client ID", "Client Secret"]
            # A member needs only the sign-in client; the bot's keys are extra.
            return {**base, "slug": slug, "missing": missing,
                    "state": "needs_setup" if missing else "ready"}
    if not rows:
        for slug in mine:
            if app_seed.was_removed(slug):
                return {**base, "slug": slug, "missing": [], "state": "removed"}
    return _built_in_setup(rows, base)


def _built_in_setup(rows: list[dict[str, Any]], base: dict[str, Any]) -> dict[str, Any] | None:
    """The same for an app built into Neo: a sign-in client saved on the setup
    screen, or a provider the admin registers once under
    Settings, Sign-in apps: ``settings`` is that page."""
    from neo.core import conn_providers as cp  # noqa: WPS433
    from neo.core import integrations_registry as reg  # noqa: WPS433

    for row in rows:
        slug = str(row.get("slug") or "")
        if (p := cp.for_slug(slug)) is not None:
            if cp.signin_ready(p.id):
                return None
            return {**base, "slug": slug, "state": "needs_setup",
                    "missing": [f"{p.display} sign-in"], "settings": "/settings/sign-in-apps"}
        integ = reg.get_integration(slug)
        recipe = reg.setup_recipe(integ) if integ else None
        if recipe and recipe.get("credential_file"):
            there = (reg.creds_dir() / recipe["credential_file"]).exists()
            return {**base, "slug": slug, "state": "ready" if there else "needs_setup",
                    "missing": [] if there else ["Client ID", "Client Secret"]}
    return None


# NO tile cap. An 80-tile slice here silently hid every app past
# #80 -- the sheet fetches once and searches client-side, so a hidden tile
# could not be found even by typing its name (a new member's freshly added
# app was #81+). ~100 tiles is ~10 KB; return them all.


def _account_labels(viewer: str | None, rows: list[dict[str, Any]]) -> list[str]:
    """WHICH account each connected row is (the sheet said a bare
    "Connected" while the token behind it was a different Google address).

    ``connections.list_accounts`` reads the provider-reported address the
    OAuth callback stamps into each token blob; the registry row's
    ``identity`` is the fallback for kinds with no labelled file (a captured
    browser session). Only CONNECTED rows count, and slot placeholders
    ("default", "(api key)") are not addresses, so they are dropped."""
    from neo.core import connections  # noqa: WPS433

    out: list[str] = []
    for row in rows:
        if row.get("status") != "connected":
            continue
        slug = str(row.get("slug") or "")
        found: list[str] = []
        try:
            found = [str(x.get("label") or "") for x in connections.list_accounts(viewer, slug)]
        except Exception:  # noqa: BLE001 -- a label is a nicety, never a 503
            log.debug("connect catalog: list_accounts failed for %s", slug, exc_info=True)
        if not [f for f in found if f and f != "default"]:
            found = [str(row.get("identity") or "")]
        for label in found:
            label = label.strip()
            if label and label != "default" and not label.startswith("(") and label not in out:
                out.append(label)
    return out


@router.get("/connect/catalog")
def connect_catalog(request: Request, q: str = ""):
    """Tiles for the sheet's Pick screen: every app this viewer can connect,
    already-connected first, filtered by ``q`` on name/description/id.

    Declared BEFORE ``/connect/{app_id}`` on purpose: Starlette matches in
    order, so after it "catalog" would be read as an app id."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        from neo.core import integrations_registry  # noqa: WPS433

        from .. import app_catalog  # noqa: WPS433
        payload = app_catalog.catalog_payload(
            integrations_registry.list_groups(_email(user) or None))
    except Exception as exc:  # noqa: BLE001
        log.warning("connect catalog failed: %s", exc)
        return JSONResponse({"error": "catalog_unavailable"}, status_code=503)
    needle = " ".join(str(q or "").lower().split())[:80]
    tiles: list[dict[str, Any]] = []
    viewer = _email(user) or None
    for a in payload.get("apps") or []:
        tiles.append({"id": a["id"], "name": a["name"], "description": a["description"],
                      "icon": a["icon"], "connected": int(a.get("connected") or 0) > 0,
                      "not_yet_tested": bool(a.get("not_yet_tested")),
                      "accounts": int(a.get("connected") or 0),
                      "account_labels": _account_labels(viewer, a.get("connections") or [])})
    for a in sorted(payload.get("available") or [], key=lambda x: str(x["name"]).lower()):
        tiles.append({"id": a["id"], "name": a["name"], "description": a["description"],
                      "icon": a["icon"], "connected": False, "accounts": 0,
                      "not_yet_tested": bool(a.get("not_yet_tested")),
                      "account_labels": []})
    tiles.sort(key=lambda t: not t["connected"])  # stable: connected first
    if needle:
        tiles = [t for t in tiles
                 if needle in f"{t['name']} {t['description']} {t['id']}".lower()]
    return JSONResponse({"apps": tiles, "total": len(tiles)})


@router.get("/connect/{app_id}")
def connect_describe(app_id: str, request: Request):
    """Everything the wizard's first two screens need, in one call."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    try:
        ladder, rows, meta = _ladder(app_id, _email(user))
    except Exception as exc:  # noqa: BLE001
        log.warning("connect ladder failed app=%s: %s", app_id, exc)
        return JSONResponse({"error": "ladder_unavailable"}, status_code=503)
    try:
        access = _access(rows)
    except Exception:  # noqa: BLE001 -- the sheet still works on capabilities
        log.warning("connect access lines failed app=%s", app_id, exc_info=True)
        access = {"provider": None, "provider_ready": True, "access": []}
    try:
        setup = _org_setup(request, app_id, _email(user), rows)
    except Exception:  # noqa: BLE001 -- the sheet still works without it
        log.warning("connect org setup failed app=%s", app_id, exc_info=True)
        setup = None
    return JSONResponse({
        "app": meta,
        "capabilities": _capabilities(app_id, rows, _email(user)),
        "org_setup": setup,
        **access,
        **ladder,
    })


# ---------------------------------------------------------------------------
# Sessions
# ---------------------------------------------------------------------------


@router.post("/connect/{app_id}/session")
async def connect_start(app_id: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    body: dict[str, Any] = {}
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001 — an empty body is the common case
        body = {}
    email = _email(user)
    try:
        ladder, _rows, meta = _ladder(app_id, email)
    except Exception as exc:  # noqa: BLE001
        log.warning("connect start failed app=%s: %s", app_id, exc)
        return JSONResponse({"error": "ladder_unavailable"}, status_code=503)

    from .. import connect_session  # noqa: WPS433

    # "Choose how Neo connects" is a quiet escape hatch, not the default
    # path: a named method is honoured, otherwise Neo picks.
    want = str(body.get("method") or "").strip()
    chosen = ladder.get("chosen")
    if want:
        chosen = next((m for m in ladder["methods"] if m.get("type") == want),
                      chosen)
    sess = connect_session.start(
        app_id=app_id, app_name=str(meta.get("name") or app_id), user=email,
        ladder=ladder["methods"], method=chosen,
        runtime=str(body.get("runtime") or "auto")[:80],
    )
    if chosen is None:
        connect_session.note(
            sess.id, "failed", reason="no_method",
            message=(f"There is no way into {meta.get('name')} open to you "
                     "yet. Neo can ask whoever can change that."),
        )
    return JSONResponse(sess.as_dict())


@router.get("/connect/sessions/{sid}")
def connect_poll(sid: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    from .. import connect_session  # noqa: WPS433

    sess = connect_session.get(sid, user=_email(user))
    if sess is None:
        return JSONResponse({"error": "no_session"}, status_code=404)
    return JSONResponse(sess.as_dict())


@router.post("/connect/sessions/{sid}/advance")
async def connect_advance(sid: str, request: Request):
    """Commit to the current method and hand back where the user goes next."""
    user = _user_from_session(request)
    if not user:
        return _unauth()
    from .. import connect_session  # noqa: WPS433

    sess = connect_session.get(sid, user=_email(user))
    if sess is None:
        return JSONResponse({"error": "no_session"}, status_code=404)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    runtime = str(body.get("runtime") or sess.runtime or "auto")[:80]
    method = sess.method or {}
    mtype = str(method.get("type") or "")
    route = str(method.get("start_route") or "")

    if mtype == "browser":
        platform = route.rsplit("/", 1)[-1] if route else ""
        if not platform:
            connect_session.note(sid, "failed", reason="no_route",
                                 message="Neo has no sign-in page for this app.")
            return JSONResponse(connect_session.get(sid).as_dict())
        stream = f"/browser-session/{platform}?cs={sid}&runtime={runtime}"
        connect_session.note(
            sid, "launching", stream_url=stream, runtime=runtime,
            message=f"Opening {sess.app_name} sign-in…",
        )
    elif mtype in ("oauth", "service_account"):
        if not route:
            connect_session.note(sid, "failed", reason="no_route",
                                 message="This connection has no sign-in route.")
        else:
            # The start route is handed over UNCHANGED. An OAuth round-trip
            # comes back through the provider's own callback, so the wizard
            # learns the outcome by PROBING (/verify re-reads the connection)
            # rather than by threading a session id through every provider's
            # state parameter. Probing is also the honest answer: a closed
            # popup is not evidence that a token landed.
            connect_session.note(
                sid, "launching", redirect_url=route,
                message=f"Sending you to {sess.app_name} to approve access…",
            )
    elif mtype == "api_key":
        connect_session.note(
            sid, "gathering", reason="api_key",
            message=f"Paste your {sess.app_name} API key. Neo never shows it back.",
        )
    else:
        connect_session.note(sid, "failed", reason="unknown_method",
                             message="Neo doesn't know how to run this method.")
    return JSONResponse(connect_session.get(sid).as_dict())


@router.post("/connect/sessions/{sid}/fallback")
def connect_fallback(sid: str, request: Request):
    """The current rung didn't work — drop to the next one.

    Automatic fallback is the point: the user asked to connect an app, not to
    pick an auth strategy, so a failure moves the ladder rather than dumping
    them back on the page to guess at a different tile.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    from .. import connect_session  # noqa: WPS433

    if connect_session.get(sid, user=_email(user)) is None:
        return JSONResponse({"error": "no_session"}, status_code=404)
    return JSONResponse(connect_session.fall_back(sid).as_dict())


@router.post("/connect/sessions/{sid}/verify")
def connect_verify(sid: str, request: Request):
    """Did it actually land? Re-read the connection, don't assume.

    Reporting success because a window closed is how a user ends up with a
    connection that isn't one. This re-reads the registry status for the
    method's own slug and only then says connected; otherwise the session
    falls to the next rung.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    from .. import connect_session  # noqa: WPS433

    email = _email(user)
    sess = connect_session.get(sid, user=email)
    if sess is None:
        return JSONResponse({"error": "no_session"}, status_code=404)
    connect_session.note(sid, "verifying",
                         message=f"Checking the {sess.app_name} connection…")
    slug = str((sess.method or {}).get("slug") or "")
    status = "disconnected"
    identity = None
    try:
        from neo.core import integrations_registry  # noqa: WPS433
        integ = integrations_registry.get_integration(slug, viewer=email)
        if integ is not None:
            st = integrations_registry.status_for(integ, email or None)
            status = str(st.get("status") or "disconnected")
            identity = st.get("identity")
    except Exception as exc:  # noqa: BLE001
        log.warning("connect verify failed sid=%s slug=%s: %s", sid, slug, exc)

    if status == "connected":
        connect_session.note(
            sid, "connected", account=identity,
            message=f"{sess.app_name} is connected.",
        )
    else:
        connect_session.note(
            sid, "failed", reason="not_connected",
            message=(f"Neo couldn't confirm the {sess.app_name} connection. "
                     "Nothing was saved."),
        )
    return JSONResponse(connect_session.get(sid).as_dict())


@router.post("/connect/sessions/{sid}/cancel")
def connect_cancel(sid: str, request: Request):
    user = _user_from_session(request)
    if not user:
        return _unauth()
    from .. import connect_session  # noqa: WPS433

    if connect_session.get(sid, user=_email(user)) is None:
        return JSONResponse({"error": "no_session"}, status_code=404)
    connect_session.drop(sid)
    return JSONResponse({"ok": True})


# ---------------------------------------------------------------------------
# The honest worst case: nothing is open to this person
# ---------------------------------------------------------------------------


@router.post("/connect/{app_id}/request-access")
def connect_request_access(app_id: str, request: Request):
    """File the ask with whoever can actually unblock it.

    Screen 10 of the agreed flow: when every method is blocked, the user gets
    a named person and one tap, not a dead button. The request is recorded
    (change_requests) rather than mailed from here, which keeps it inside the
    requester-centric governance model — it is logged for the person who can
    approve it, and nothing is sent on anyone else's behalf.
    """
    user = _user_from_session(request)
    if not user:
        return _unauth()
    email = _email(user)
    try:
        ladder, rows, meta = _ladder(app_id, email)
    except Exception:  # noqa: BLE001
        ladder, rows, meta = {"methods": []}, [], {"name": app_id}
    blocked = [m for m in ladder.get("methods") or []
               if m.get("status") == "unavailable"]
    reason = next((m.get("reason") for m in blocked if m.get("reason")), None)

    store = request.app.state.store
    base = getattr(store, "_base", store)
    rid = f"connect-{app_id}-{uuid.uuid4().hex[:8]}"
    summary = f"{meta.get('name')} connection needs workspace setup"
    details = (
        f"{email} tried to connect {meta.get('name')} and every method is "
        f"blocked.\n\nReason: {reason or 'no method available'}\n"
        f"Blocked methods: {', '.join(m.get('label') or '' for m in blocked) or 'none'}"
    )
    try:
        base.create_change_request(
            request_id=rid, requester_id=email, channel_id=None,
            thread_ts=None, summary=summary, details=details,
            now=int(time.time()),
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("connect access request not recorded: %s", exc)
        return JSONResponse({"error": "not_recorded"}, status_code=500)
    # Name only the people who really heard about it.
    approvers: list[dict[str, str]] = []
    try:
        from neo.core import notify_user, org_config  # noqa: WPS433
        for u in _super_admins(request):
            if u["email"] == email:
                continue
            if notify_user.persist_inapp(
                    base, to_email=u["email"], kind="request",
                    title=f"{email} asked for {meta.get('name')}",
                    body=f"{meta.get('name')} needs an admin to set it up for everyone.",
                    url=f"/app/integrations?app={app_id}", ref=f"connect-{app_id}-{email}",
            ) or notify_user.notify_change_request_filed(
                    base, to_email=u["email"], requester=email, summary=summary,
                    request_id=rid, base_url=org_config.public_url("")):
                approvers.append(u)
    except Exception as exc:  # noqa: BLE001
        log.warning("connect access request: telling the admins failed: %s", exc)
    return JSONResponse({"ok": True, "request_id": rid,
                         "approvers": approvers, "summary": summary})


def register_router(app) -> None:
    app.include_router(router)


# ---------------------------------------------------------------------------
# Org admin: set up a provider's OAuth app once (slice 3)
# ---------------------------------------------------------------------------
#
#   GET /api/org/connect-providers          every provider + whether it is set up
#   GET /api/org/connect-providers/{id}     setup screen: steps, fields, redirect URI
#   PUT /api/org/connect-providers/{id}     save {values: {...}, secret: "..."}
#
# SUPER ADMIN only: the OAuth app decides who can sign in to Neo at all. The
# secret is WRITE-ONLY: it goes to the vault (app_secrets) and no response
# ever carries it, only ``has_secret``.

import re as _re  # noqa: E402

_CLIENT_ID_RE = _re.compile(r"^[A-Za-z0-9._-]{1,300}$")
_TENANT_RE = _re.compile(r"^[A-Za-z0-9.-]{1,100}$")
_SCOPE_RE = _re.compile(r"^[A-Za-z0-9._:/\-]{1,200}$")
_SECRET_MAX = 1000


def _require_super(request: Request):
    from .org import _require_super as _gate  # noqa: WPS433 -- one role gate
    return _gate(request)


def _redirect_uri(request: Request, provider_id: str) -> str:
    try:
        return str(request.url_for("provider_callback", provider=provider_id))
    except Exception:  # noqa: BLE001 -- route absent in a stripped app
        return ""


def _admin_view(request: Request, p) -> dict[str, Any]:
    from neo.core import conn_providers as cp  # noqa: WPS433
    from neo.core.conn_providers import setting  # noqa: WPS433

    app = cp.org_app(p.id)
    redirect = _redirect_uri(request, p.id)
    fields = []
    for f in p.config_fields:
        fields.append({
            "key": f.key, "label": f.label, "secret": f.secret,
            "required": f.required, "default": f.default, "help": f.help,
            # A secret field never carries a value, only whether one is set.
            "value": "" if f.secret else setting(f.key),
            "is_set": app.has_secret if f.secret else bool(setting(f.key)),
        })
    return {
        "id": p.id, "display": p.display, "auth_kind": p.auth_kind,
        "configured": app.configured, "ready": cp.signin_ready(p.id),
        "source": app.source, "client_id": app.client_id, "tenant": app.tenant,
        "has_secret": app.has_secret, "redirect_uri": redirect,
        "console_url": p.console_url,
        "setup_steps": [s.replace("{redirect_uri}", redirect or "(this site)/auth/"
                                  f"{p.id}/callback") for s in p.setup_steps],
        "fields": fields,
        "permissions": [{"id": s, "sentence": (p.scope(s).sentence if p.scope(s)
                                               else f"Other access: {s}")}
                        for s in _requested_for(p.id, "google_personal" if p.id == "google" else "")],
    }


def _clean(key: str, raw: Any) -> str:
    v = str(raw if raw is not None else "").strip()
    if not v:
        return ""  # empty = fall back to what the install used before
    if key.endswith("_client_id"):
        ok = bool(_CLIENT_ID_RE.match(v))
    elif key.endswith("_tenant"):
        ok = bool(_TENANT_RE.match(v))
    elif key.endswith("_scopes"):
        parts = v.split()
        ok = len(parts) <= 100 and all(_SCOPE_RE.match(x) for x in parts)
        v = " ".join(parts)
    else:
        ok = False
    if not ok:
        raise ValueError(key)
    return v


@router.get("/org/connect-providers")
def connect_providers_list(request: Request):
    _user, err = _require_super(request)
    if err:
        return err
    from neo.core import conn_providers as cp  # noqa: WPS433
    out = []
    for p in cp.all_providers():
        app = cp.org_app(p.id)
        out.append({"id": p.id, "display": p.display, "auth_kind": p.auth_kind,
                    "configured": app.configured, "ready": cp.signin_ready(p.id),
                    "source": app.source})
    return JSONResponse({"providers": out})


@router.get("/org/connect-providers/{provider_id}")
def connect_provider_get(provider_id: str, request: Request):
    _user, err = _require_super(request)
    if err:
        return err
    from neo.core import conn_providers as cp  # noqa: WPS433
    p = cp.get(provider_id)
    if p is None:
        return JSONResponse({"error": "unknown_provider"}, status_code=404)
    return JSONResponse(_admin_view(request, p))


@router.put("/org/connect-providers/{provider_id}")
async def connect_provider_put(provider_id: str, request: Request):
    user, err = _require_super(request)
    if err:
        return err
    from neo.core import conn_providers as cp  # noqa: WPS433
    p = cp.get(provider_id)
    if p is None:
        return JSONResponse({"error": "unknown_provider"}, status_code=404)
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = None
    if not isinstance(body, dict):
        return JSONResponse({"error": "bad_body"}, status_code=400)
    raw_values = body.get("values")
    if raw_values is None:
        raw_values = {}
    if not isinstance(raw_values, dict):
        return JSONResponse({"error": "bad_body"}, status_code=400)
    allowed = {f.key for f in p.config_fields if not f.secret}
    unknown = sorted(k for k in raw_values if k not in allowed)
    if unknown:
        return JSONResponse({"error": "unknown_field", "fields": unknown}, status_code=400)
    try:
        values = {k: _clean(k, v) for k, v in raw_values.items()}
    except ValueError as exc:
        return JSONResponse({"error": "invalid_value", "field": str(exc)}, status_code=400)
    secret = body.get("secret")
    secret = str(secret).strip() if isinstance(secret, str) else ""
    if len(secret) > _SECRET_MAX or any(c.isspace() for c in secret):
        return JSONResponse({"error": "invalid_value", "field": "secret"}, status_code=400)
    email = _email(user)

    from neo.core import org_config  # noqa: WPS433
    if values:
        org_config.set_many(values, by=email)
    if secret:
        if not p.secret_name:
            return JSONResponse({"error": "no_secret_slot"}, status_code=400)
        from neo.core import app_secrets  # noqa: WPS433
        try:
            app_secrets.upsert(p.secret_name, secret, owner=email)
        except PermissionError:
            return JSONResponse({"error": "super_admin_required"}, status_code=403)
    # Sign-in clients are built once at boot (app.py app.state.oauth); rebuild
    # so a saved setup applies now, not after the next restart.
    try:
        from ..auth import build_oauth  # noqa: WPS433
        request.app.state.oauth = build_oauth()
    except Exception:  # noqa: BLE001 -- saved; applies on next restart
        log.warning("connect-providers: oauth rebuild failed", exc_info=True)
    log.info("connect-providers: %s updated %s keys=%s secret=%s", email, p.id,
             sorted(values), bool(secret))
    return JSONResponse(_admin_view(request, p))
