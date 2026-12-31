"""``/auth/<slug>/start`` + ``/auth/<slug>/callback`` for every kind="oauth"
app record — the one connect flow behind every record-driven OAuth app.

The engine is ``neo.domain.app_auth``; this module is only HTTP.

Routing: ``start`` is registered AFTER every hand-written provider router
(``/auth/notion/start`` etc. are matched first, in registration order) and
after ``auth_router``, which has no ``/start`` route. The callback path is
OWNED by ``auth_router``'s ``/auth/{provider}/callback`` (Google/Microsoft
sign-in); that handler hands any other provider to :func:`callback` here, so
one URL shape serves both without either shadowing the other.
"""
from __future__ import annotations

import asyncio

import hashlib
import html
import logging
import sqlite3

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import oauth_state, org_connection_gate
from ..oauth_finish_page import render_finish_page
from neo.domain import app_auth, app_seed, org_apps

log = logging.getLogger("neo.web.app_auth")

router = APIRouter()


def _origin(request: Request) -> str:
    return str(request.base_url).rstrip("/")


def _email(user: dict) -> str:
    return (user.get("email") or "").strip().lower()


def _connecting_as(request: Request, slug: str, user: dict) -> str | None:
    """Whose namespace this sign-in is saved in. An app the organization shares
    saves the organization's copy, and only for an administrator."""
    from neo.core import integrations_registry  # noqa: WPS433
    row = integrations_registry.get_integration(slug, viewer=_email(user))
    if row is None:
        return _email(user)
    return org_connection_gate.acting_identity(request, row, user)


def _flow(slug: str, stamp: tuple[str, int] | None, spec: dict | None) -> str:
    """What a sign-in's state is kept under. One begun for an app that was since
    deleted is not one for the next app of that name, nor is one begun before
    the record changed who the connection is for or where it goes."""
    return slug if stamp is None else (
        f"{slug}@{hashlib.sha256((repr(stamp) + app_auth.consented(spec)).encode()).hexdigest()[:12]}")


@router.get("/auth/{slug}/start")
def start(request: Request, slug: str):
    user = request.session.get("user")
    if not user:
        return RedirectResponse(url="/login")
    app_seed.ensure_once()      # a shipped app's record exists before its stamp
    stamp = org_apps.record_stamp(slug)
    spec = app_auth.oauth_record(slug, viewer=_email(user))
    if spec is None:
        return HTMLResponse(f"Unknown app: {html.escape(slug)}", status_code=404)
    try:
        org_apps.require_approved(slug, "record")
    except org_apps.Unapproved as e:
        return _err("Not connected", f"{e}.", 409)
    try:
        _connecting_as(request, slug, user)
    except org_connection_gate.Refused as e:
        return org_connection_gate.refused_page(
            spec.get("display_name") or slug, str(e))
    # UNCONFIGURED -> the setup wizard, never a 500: creating the org's OAuth
    # client IS the wizard's job, so Connect and setup are one flow.
    try:
        client = app_auth.load_client(slug)
    except app_auth.ClientMissing:
        log.info("app_auth: %s not configured — routing to the setup wizard", slug)
        return RedirectResponse(
            url=f"/app/integrations?setup={slug}#setup-wizard", status_code=302)
    state = oauth_state.issue(request.session, _flow(slug, stamp, spec))
    url = app_auth.authorize_url(slug, spec["oauth"], client, state,
                                 _origin(request))
    log.info("app_auth: starting %s flow user=%s", slug, _email(user))
    return RedirectResponse(url=url)


def _err(title: str, detail: str, status: int) -> HTMLResponse:
    return render_finish_page(
        ok=False,
        title=f"{title} — Neo",
        heading=title,
        body_html=f"<pre>{html.escape(detail)}</pre>",
        back_href="/app",
        status_code=status,
    )


async def callback(request: Request, slug: str):
    """The provider's redirect after consent: exchange -> persist -> done.
    Reached through auth_router's /auth/{provider}/callback."""
    user = request.session.get("user")
    stamp = org_apps.record_stamp(slug)
    spec = app_auth.oauth_record(slug, viewer=_email(user) if user else None)
    if spec is None:
        return HTMLResponse(f"Unknown provider: {html.escape(slug)}",
                            status_code=404)
    if not user:
        raise HTTPException(401, "not signed in")
    name = spec.get("display_name") or slug
    try:
        saved_for = _connecting_as(request, slug, user)
    except org_connection_gate.Refused as e:
        return org_connection_gate.refused_page(name, str(e))
    block = spec["oauth"]
    error = request.query_params.get("error")
    if error:
        log.warning("app_auth: %s provider returned error=%s", slug, error)
        return _err(f"{name} auth error", error, 400)
    code = request.query_params.get("code")
    if not code:
        raise HTTPException(400, "missing code")
    if not oauth_state.consume(request.session, _flow(slug, stamp, spec),
                               request.query_params.get("state")):
        raise HTTPException(400, "state mismatch or already used")
    try:
        org_apps.require_approved(slug, "record")
    except org_apps.Unapproved as e:
        return _err("Not connected", f"{e}. Nothing was saved.", 409)
    try:
        client = app_auth.load_client(slug)
        resp = app_auth.exchange_code(slug, block, client, code, _origin(request))
    except Exception as e:  # noqa: BLE001
        log.exception("app_auth: %s token exchange failed", slug)
        return _err("Token exchange failed", str(e), 500)
    problem = app_auth.response_problem(block, resp)
    if problem:
        # The response may hold a partial token: show the error, never the body.
        log.warning("app_auth: %s refused: %s", slug, problem)
        return _err(f"{name} auth error", problem, 400)
    email = _email(user)
    blob = app_auth.token_blob(block, resp, email)
    try:
        await asyncio.to_thread(app_auth.persist_for, stamp, slug, blob,
                                saved_for or email, app_auth.consented(spec))
    except ValueError as e:
        return _err("Not connected", f"{e}. Nothing was saved.", 409)
    except sqlite3.Error:
        log.exception("app_auth: %s sign-in not saved", slug)
        return _err("Not connected", "Neo's database was busy, so nothing was saved. "
                    "Connect again in a minute.", 503)
    try:
        from .tasks import notify_connection_restored  # noqa: WPS433
        await asyncio.to_thread(notify_connection_restored, request.app, slug=slug, display_name=name,
                                   account=email or None)
    except Exception:  # noqa: BLE001
        log.warning("app_auth: %s reconnect-notify failed", slug, exc_info=True)
    acct_key = block.get("account_field")
    acct = blob.get(acct_key) if acct_key else None
    acct_html = (f"<p>Account: <code>{html.escape(str(acct))}</code></p>"
                 if acct else "")
    text = block.get("connected_text") or f"Neo can now use {name} for you."
    return render_finish_page(
        ok=True,
        title=f"{name} connected — Neo",
        heading=f"{name} connected ✓",
        body_html=f"{acct_html}<p>{html.escape(text)}</p>",
        slug=slug,
        back_href="/app",
    )


def register_router(app) -> None:
    """MUST register AFTER the hand-written provider routers (their fixed
    /auth/<name>/start paths win by registration order)."""
    app.include_router(router)
