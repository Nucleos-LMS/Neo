"""The web app /integrations dashboard — one page to see/connect/refresh/disconnect
every Neo integration.

Backs onto ``neo.core.integrations_registry`` which owns the credential
filesystem layout. This module just maps HTTP requests to registry
actions and renders the result.

All routes require an authenticated session (the same allowlist gate
that protects ``/tasks``). POST endpoints CSRF-check by requiring the
session cookie to be present + verifying a per-form hidden token
generated on GET; the token lives in the session and is single-use per
request cycle.
"""
from __future__ import annotations

import html
import asyncio
import logging
import secrets
import sys
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import org_connection_gate


log = logging.getLogger("neo.web.integrations")
router = APIRouter()


def _registry_module():
    """Lazy-import the registry module so tests can monkeypatch it.

    Mirrors the lazy-import pattern in routes/clickup.py — keeps the
    the registry out of the web app's import-time graph so unit tests
    can stub it.
    """
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from neo.core import integrations_registry  # noqa: WPS433

    return integrations_registry


def _canonical_user(request: Request) -> str | None:
    """Connection-namespace key for the SIGNED-IN account.

    The dashboard + actions are strictly PER-LOGIN: you see/manage only what
    THIS account connected (primary owner@ → legacy flat files; other accounts
    → their own namespace). We deliberately do NOT alias-pool here — pooling a
    person's multiple accounts is a BRAIN concern (connections.resolve_connection),
    not a dashboard one. So signing in as admin@example.com shows that account's own
    connections, not owner@example.com's."""
    user = request.session.get("user") or {}
    email = user.get("email")
    return email.strip().lower() if email else None


# ---------------------------------------------------------------------------
# CSRF helpers — session-bound, single-use-per-form token.
# ---------------------------------------------------------------------------


def _get_csrf_token(request: Request) -> str:
    tok = request.session.get("integrations_csrf")
    if not tok:
        tok = secrets.token_urlsafe(24)
        request.session["integrations_csrf"] = tok
    return tok


def _csrf_ok(request: Request, posted: str | None) -> bool:
    expected = request.session.get("integrations_csrf")
    return bool(expected and posted and secrets.compare_digest(expected, posted))


# ---------------------------------------------------------------------------
# GET /integrations
# ---------------------------------------------------------------------------


@router.get("/integrations", response_class=HTMLResponse)
def integrations_view(request: Request):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login", status_code=302)

    registry = _registry_module()
    # Scope the dashboard to the logged-in user's connection namespace so
    # each person sees only their own connections (primary → legacy files).
    canon = _canonical_user(request)
    payload = registry.list_groups(canon)
    # Until per-user actions + OAuth callbacks land (P2b), only the primary
    # user may act on connections — otherwise a non-primary click would hit
    # the primary's tokens. Non-primary users see their status read-only.
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    try:
        from neo.core import connections  # noqa: WPS433
        viewer_is_primary = connections.is_primary(canon)
    except Exception:  # noqa: BLE001 - show no controls when unsure
        viewer_is_primary = False
    csrf = _get_csrf_token(request)

    # SUPER-ADMIN setup wizard: unconfigured integrations that have
    # a registry setup recipe render a guided section at the top of the page.
    # Role is DB-backed (same rule as /api/org); plain members/admins never
    # see the section, and the /api/setup endpoints re-check server-side.
    setup_rows = []
    viewer_is_super = False
    try:
        from .setup import _configured as _setup_configured  # noqa: WPS433
        email = (user.get("email") or "").strip().lower()
        role = (user.get("role") or "").lower()
        try:
            row = request.app.state.store.get_user(email)
            if row and row.get("role"):
                role = row["role"].lower()
            elif row is None:
                # The users row is gone (removed user). The
                # cookie outlives it by up to 14 days; its role must not.
                role = ""
        except Exception:
            pass
        viewer_is_super = role in ("super_admin", "owner")
        if viewer_is_super:
            # Same reason as neo/web/routes/setup.py: a runtime record was
            # invisible to the setup section on this page too.
            for integ in registry.all_integrations(viewer=canon):
                recipe = registry.setup_recipe(integ)
                if not recipe:
                    continue
                conf = _setup_configured(registry, integ)
                if conf["configured"]:
                    continue
                setup_rows.append({
                    "slug": integ.slug,
                    "display_name": integ.display_name,
                    "identity_mode": integ.identity_mode,
                    "kind": integ.kind,
                    "console_url": recipe.get("console_url"),
                    "steps": list(recipe.get("steps") or ()),
                    "credential_file": recipe.get("credential_file"),
                    "credential_keys": list(recipe.get("credential_keys") or ()),
                    "manifest": bool(recipe.get("manifest")),
                })
    except Exception:  # noqa: BLE001 — wizard is additive; page must render
        log.warning("integrations: setup wizard rows failed", exc_info=True)

    # PHASE G: "My devices" — desktop-bridge boxes the signed-in user owns
    # (with their per-person shares) or was granted. Default private.
    my_devices = []
    try:
        from neo.core import devices as _dev  # noqa: WPS433
        for d in _dev.visible_devices(canon):
            row = dict(d)
            row["shares"] = _dev.list_shares(d["device_id"]) if d["owned"] else []
            my_devices.append(row)
    except Exception:  # noqa: BLE001 — device layer is additive
        log.warning("integrations: device rows failed", exc_info=True)

    # If a previous POST left a flash message on the session, surface it.
    flash = request.session.pop("integrations_flash", None)

    templates = request.app.state.templates
    return templates.TemplateResponse(
        request,
        "integrations.html",
        {
            "user": user,
            # Back-compat: keep the flat ``rows`` for any consumer still
            # reading it (and so the existing test fixture's HTML scan
            # continues to find data-slug rows by their <li> wrapper).
            "rows": payload["rows"],
            "groups": payload["groups"],
            "summary": payload["summary"],
            "csrf": csrf,
            "flash": flash,
            "viewer_is_primary": viewer_is_primary,
            # Feed the "＋ Add integration" form's category <select>.
            "category_order": list(registry.CATEGORY_ORDER),
            "viewer_is_super": viewer_is_super,
            "setup_rows": setup_rows,
            "my_devices": my_devices,
        },
    )


# ---------------------------------------------------------------------------
# POST /integrations/{slug}/refresh
# ---------------------------------------------------------------------------


@router.post("/integrations/{slug}/refresh", response_class=HTMLResponse)
async def integrations_refresh(
    request: Request,
    slug: str,
    csrf_token: str = Form(...),
):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not _csrf_ok(request, csrf_token):
        return HTMLResponse("CSRF token mismatch", status_code=400)

    registry = _registry_module()
    integration = registry.get_integration(slug)
    if integration is None:
        return HTMLResponse(f"Unknown integration: {html.escape(slug)}", status_code=404)
    try:
        acting = org_connection_gate.acting_identity(request, integration, user)
    except org_connection_gate.Refused as e:
        return HTMLResponse(html.escape(str(e)), status_code=403)

    # Blocking urllib token POST — offload off the event loop (bounded).
    try:
        await asyncio.wait_for(
            asyncio.to_thread(
                registry.refresh_oauth_token, integration, acting,
            ),
            timeout=25,
        )
        request.session["integrations_flash"] = {
            "level": "ok",
            "slug": slug,
            "message": f"{integration.display_name}: refreshed",
        }
    except asyncio.TimeoutError:
        request.session["integrations_flash"] = {
            "level": "err",
            "slug": slug,
            "message": f"{integration.display_name}: refresh failed — timed out",
        }
    except registry.RefreshError as e:
        # Per the ticket: surface the provider error inline so the owner doesn't
        # have to read logs.
        request.session["integrations_flash"] = {
            "level": "err",
            "slug": slug,
            "message": f"{integration.display_name}: refresh failed — {e}",
        }
    return RedirectResponse("/integrations", status_code=303)


# ---------------------------------------------------------------------------
# POST /integrations/{slug}/disconnect
# ---------------------------------------------------------------------------


@router.post("/integrations/{slug}/disconnect", response_class=HTMLResponse)
def integrations_disconnect(
    request: Request,
    slug: str,
    csrf_token: str = Form(...),
):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not _csrf_ok(request, csrf_token):
        return HTMLResponse("CSRF token mismatch", status_code=400)

    registry = _registry_module()
    integration = registry.get_integration(slug)
    if integration is None:
        return HTMLResponse(f"Unknown integration: {html.escape(slug)}", status_code=404)
    try:
        acting = org_connection_gate.acting_identity(request, integration, user)
    except org_connection_gate.Refused as e:
        return HTMLResponse(html.escape(str(e)), status_code=403)

    result = registry.disconnect(integration, user=acting)
    request.session["integrations_flash"] = {
        "slug": slug, **registry.disconnect_answer(integration, result)}
    return RedirectResponse("/integrations", status_code=303)


# ---------------------------------------------------------------------------
# POST /integrations/{slug}/key  (rotate api key)
# ---------------------------------------------------------------------------


@router.post("/integrations/{slug}/key", response_class=HTMLResponse)
async def integrations_rotate_key(
    request: Request,
    slug: str,
    csrf_token: str = Form(...),
    api_key: str = Form(...),
    address: str = Form(""),
    key_for: str = Form(""),
):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not _csrf_ok(request, csrf_token):
        return HTMLResponse("CSRF token mismatch", status_code=400)

    registry = _registry_module()
    integration = registry.get_integration(slug)
    if integration is None:
        return HTMLResponse(f"Unknown integration: {html.escape(slug)}", status_code=404)
    try:
        acting = org_connection_gate.acting_identity(request, integration, user)
    except org_connection_gate.Refused as e:
        return HTMLResponse(html.escape(str(e)), status_code=403)

    # Blocking urllib validation call (validate_fn) — offload, bounded.
    try:
        await asyncio.wait_for(
            asyncio.to_thread(
                registry.rotate_api_key, integration, api_key, acting, address or None,
                key_for=key_for or None,
            ),
            timeout=25,
        )
        request.session["integrations_flash"] = {
            "level": "ok",
            "slug": slug,
            "message": f"{integration.display_name}: key rotated",
        }
    except asyncio.TimeoutError:
        request.session["integrations_flash"] = {
            "level": "err",
            "slug": slug,
            "message": f"{integration.display_name}: rotate rejected — timed out",
        }
    except registry.KeyRotationError as e:
        request.session["integrations_flash"] = {
            "level": "err",
            "slug": slug,
            "message": f"{integration.display_name}: rotate rejected — {e}",
        }
    return RedirectResponse("/integrations", status_code=303)


# ---------------------------------------------------------------------------
# POST /integrations/{slug}/pause  +  /enable  (flag toggle only)
# ---------------------------------------------------------------------------


@router.post("/integrations/{slug}/pause", response_class=HTMLResponse)
def integrations_pause(
    request: Request,
    slug: str,
    csrf_token: str = Form(...),
):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not _csrf_ok(request, csrf_token):
        return HTMLResponse("CSRF token mismatch", status_code=400)
    registry = _registry_module()
    integration = registry.get_integration(slug)
    if integration is None:
        return HTMLResponse(f"Unknown integration: {html.escape(slug)}", status_code=404)
    try:
        acting = org_connection_gate.acting_identity(request, integration, user)
    except org_connection_gate.Refused as e:
        return HTMLResponse(html.escape(str(e)), status_code=403)
    result = registry.pause(integration, acting)
    request.session["integrations_flash"] = {
        "level": "ok",
        "slug": slug,
        "message": f"{integration.display_name}: paused (flag removed)"
                   + registry.still_running_note(result),
    }
    return RedirectResponse("/integrations", status_code=303)


@router.post("/integrations/{slug}/enable", response_class=HTMLResponse)
def integrations_enable(
    request: Request,
    slug: str,
    csrf_token: str = Form(...),
):
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not _csrf_ok(request, csrf_token):
        return HTMLResponse("CSRF token mismatch", status_code=400)
    registry = _registry_module()
    integration = registry.get_integration(slug)
    if integration is None:
        return HTMLResponse(f"Unknown integration: {html.escape(slug)}", status_code=404)
    try:
        acting = org_connection_gate.acting_identity(request, integration, user)
    except org_connection_gate.Refused as e:
        return HTMLResponse(html.escape(str(e)), status_code=403)
    try:
        registry.enable(integration, acting)
    except ValueError as e:     # the app was deleted meanwhile
        return HTMLResponse(html.escape(str(e)), status_code=409)
    request.session["integrations_flash"] = {
        "level": "ok",
        "slug": slug,
        "message": f"{integration.display_name}: enabled",
    }
    return RedirectResponse("/integrations", status_code=303)


# ---------------------------------------------------------------------------
# POST /integrations/scaffold  (＋ Add integration — generate the 3 pieces)
# ---------------------------------------------------------------------------


@router.post("/integrations/scaffold", response_class=HTMLResponse)
def integrations_scaffold(
    request: Request,
    csrf_token: str = Form(...),
    display_name: str = Form(...),
    slug: str = Form(""),
    kind: str = Form("api_key"),
    category: str = Form("Other"),
    icon: str = Form(""),
    api_base_url: str = Form(""),
    token_endpoint: str = Form(""),
    refresh_endpoint: str = Form(""),
    validate_endpoint: str = Form(""),
    auth_header_style: str = Form("Bearer {key}"),
    key_help: str = Form(""),
    key_url: str = Form(""),
):
    """Generate a wrapper + registry row + test stub from the form spec.

    Only the primary user may scaffold (it writes CODE into the repo). The
    generator NEVER touches the credentials dir — provisioning stays on the
    normal connect / rotate-key flow. After scaffolding the process must be
    restarted so the new wrapper + Integration row load.
    """
    user = request.session.get("user")
    if not user:
        return RedirectResponse("/login", status_code=302)
    if not _csrf_ok(request, csrf_token):
        return HTMLResponse("CSRF token mismatch", status_code=400)

    # Gate to the primary user — scaffolding writes repo code, not per-user
    # credentials, so it must not be reachable by a non-primary login.
    canon = _canonical_user(request)
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    try:
        from neo.core import connections  # noqa: WPS433
        allowed = connections.is_primary(canon)
    except Exception:  # noqa: BLE001 — a broken lookup must not open the gate
        log.exception("scaffold: could not tell who is asking")
        allowed = False
    if not allowed:
        request.session["integrations_flash"] = {
            "level": "err",
            "slug": "scaffold",
            "message": "Only the primary user can add integrations.",
        }
        return RedirectResponse("/integrations", status_code=303)

    try:
        from neo.core import scaffold_integration  # noqa: WPS433
        spec = scaffold_integration.IntegrationSpec(
            slug=slug or scaffold_integration.slug_from_display_name(display_name),
            display_name=display_name.strip(),
            kind=kind,
            category=category,
            icon=icon.strip(),
            api_base_url=api_base_url.strip(),
            token_endpoint=token_endpoint.strip(),
            refresh_endpoint=refresh_endpoint.strip(),
            validate_endpoint=validate_endpoint.strip(),
            auth_header_style=auth_header_style.strip() or "Bearer {key}",
            key_help=key_help.strip(),
            key_url=key_url.strip(),
        )
        result = scaffold_integration.scaffold(spec)
    except scaffold_integration.ScaffoldError as e:
        request.session["integrations_flash"] = {
            "level": "err",
            "slug": "scaffold",
            "message": f"Add integration failed — {e}",
        }
        return RedirectResponse("/integrations", status_code=303)
    except Exception as e:  # noqa: BLE001 — surface any codegen error inline
        log.exception("scaffold failed")
        request.session["integrations_flash"] = {
            "level": "err",
            "slug": "scaffold",
            "message": f"Add integration failed — {type(e).__name__}: {e}",
        }
        return RedirectResponse("/integrations", status_code=303)

    written = [Path(w).name if "/" in w else w for w in result.get("written", [])]
    steps = " ".join(f"{i}) {s}" for i, s in enumerate(result.get("next_steps", []), 1))
    request.session["integrations_flash"] = {
        "level": "ok",
        "slug": result["slug"],
        "message": (
            f"Scaffolded '{result['slug']}' ({result['kind']}). "
            f"Wrote: {', '.join(written) or '(nothing new)'}. "
            f"RESTART the process to load it. Next: {steps}"
        ),
    }
    return RedirectResponse("/integrations", status_code=303)


# ---------------------------------------------------------------------------
# Wiring helper — invoked from neo.web.app.create_app()
# ---------------------------------------------------------------------------


def register_router(app) -> None:
    """Include this module's router on the FastAPI app.

    Exposed as a callable (rather than the bare ``router`` symbol) so the
    test_wiring.py parametrized harness can pin the create_app -> module
    edge with its standard spy mechanism. See ticket
    vulcan-integrations-dashboard.
    """
    app.include_router(router)
