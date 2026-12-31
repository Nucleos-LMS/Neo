"""New-org setup wizard API (``/api/setup``) — super-admin only.

Drives standing up a FRESH org's integrations from the registry's setup
recipes (neo/core/integrations_registry.py):

  * ``GET  /api/setup/status`` — per-integration: configured? identity_mode?
    recipe (steps / credential shape / manifest availability).
  * ``POST /api/setup/{slug}/manifest`` — the rendered provider app manifest
    for THIS org's domain, from the app's shipped template
    (neo/domain/app_records/manifests/<slug>.json; YAML or JSON).
  * ``POST /api/setup/{slug}/credentials`` — accept pasted client id/secret,
    VALIDATE (shape + a live no-side-effect ping where one exists), then
    write the oauth-client file the integration's connect flow reads, 0600.

Fences: super_admin/owner only (same DB-backed role check as /api/org);
NEVER writes .env (env-based integrations get terminal steps only); never
returns secret bytes back; writes go through an atomic temp+rename.
"""
from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, PlainTextResponse

from .auth import _user_from_session
from .. import org_settings as _org_settings

router = APIRouter(prefix="/api/setup")
log = logging.getLogger("neo.web.setup")

_SUPER_ROLES = ("super_admin", "owner")


def _registry():
    repo_root = Path(__file__).resolve().parents[3]
    if str(repo_root) not in sys.path:
        sys.path.insert(0, str(repo_root))
    from neo.core import integrations_registry  # noqa: WPS433
    return integrations_registry


def _require_super(request: Request):
    """(user, None) for super_admin/owner, else (None, JSONResponse).
    Role resolved from the DB (authoritative), session as fallback —
    mirrors routes/org.py's _require_admin, but STRICTER (no plain admin):
    the wizard writes org-level credentials."""
    user = _user_from_session(request)
    if not user:
        return None, JSONResponse({"error": "unauthenticated"}, status_code=401)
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
    except Exception:  # noqa: BLE001 — fall back to the session role
        pass
    if role not in _SUPER_ROLES:
        return None, JSONResponse({"error": "super_admin_only"}, status_code=403)
    return user, None


def _origin(request: Request, body: dict | None = None) -> str:
    """The org's public origin for templated redirect URLs: explicit body
    override → VULCAN_PUBLIC_URL → the request's own base URL."""
    if body and (body.get("origin") or "").strip():
        return str(body["origin"]).strip().rstrip("/")
    env = (os.environ.get("VULCAN_PUBLIC_URL") or "").strip().rstrip("/")
    if env:
        return env
    return str(request.base_url).rstrip("/")


def _configured(reg, integ) -> dict:
    """What 'set up' means per row: the ORG-level piece (oauth client file)
    for oauth rows; the token itself for api_key/browser/service rows."""
    client_ok = None
    if integ.oauth_client_file:
        client_ok = (reg.creds_dir() / integ.oauth_client_file).exists()
    token_ok = bool(integ.token_file) and (
        reg.creds_dir() / integ.token_file
    ).exists()
    if getattr(integ, "per_user_only", False):
        # per_user_only: the flat token is read-never; org-configured means
        # the OAuth client exists (each person then connects their own).
        token_ok = False
    configured = client_ok if client_ok is not None else token_ok
    return {"configured": bool(configured), "client_present": client_ok,
            "token_present": token_ok}


@router.get("/status")
def setup_status(request: Request):
    user, err = _require_super(request)
    if err:
        return err
    reg = _registry()
    from neo.domain import org_setup  # noqa: WPS433
    rows = []
    # all_integrations(viewer), not raw REGISTRY: a runtime app record never
    # appeared in this wizard, so the org-level half of its connection (an
    # OAuth client, a service-account JSON) could not be set up here at all
    # — the one screen built for exactly that job.
    for integ in reg.all_integrations(viewer=(user.get("email") or "").lower()):
        recipe = reg.setup_recipe(integ)
        row = {
            "slug": integ.slug,
            "display_name": integ.display_name,
            "kind": integ.kind,
            "identity_mode": integ.identity_mode,
            "category": integ.category,
            "has_recipe": recipe is not None,
            **_configured(reg, integ),
        }
        if recipe:
            row["recipe"] = {
                "steps": list(recipe.get("steps") or ()),
                "console_url": recipe.get("console_url"),
                "credential_file": recipe.get("credential_file"),
                "credential_keys": list(recipe.get("credential_keys") or ()),
                "manifest": bool(recipe.get("manifest")),
            }
            form = org_setup.fields(integ.slug)
            if form:      # the app runs on org keys of its own: one form for all
                row["recipe"]["fields"] = form
                row["missing"] = [f["label"] for f in form if not f["is_set"]]
                row["ready"] = not row["missing"]
        rows.append(row)
    return {"origin": _origin(request), "rows": rows}


@router.post("/{slug}/manifest")
async def setup_manifest(slug: str, request: Request):
    user, err = _require_super(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    reg = _registry()
    integ = reg.get_integration(slug)
    if integ is None:
        return JSONResponse({"error": "unknown_integration"}, status_code=404)
    recipe = reg.setup_recipe(integ)
    if not recipe or not recipe.get("manifest"):
        return JSONResponse(
            {"error": "no_manifest_for_integration"}, status_code=404
        )
    origin = _origin(request, body)
    fmt = "json" if (body or {}).get("format") == "json" else "yaml"
    from neo.domain import app_setup  # noqa: WPS433
    try:
        rendered = app_setup.render_manifest(
            slug, origin, org_name=(body or {}).get("org_name") or None,
            fmt=fmt,
        )
    except LookupError:
        return JSONResponse(
            {"error": "no_manifest_for_integration"}, status_code=404
        )
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    media = "application/json" if fmt == "json" else "text/yaml"
    return PlainTextResponse(rendered, media_type=media)


# --- credential validation ----------------------------------------------------

def _validate_google(fields: dict, origin: str) -> tuple[dict | None, list[str], list[str]]:
    errors: list[str] = []
    notes: list[str] = []
    client_id = str(fields.get("client_id") or "").strip()
    client_secret = str(fields.get("client_secret") or "").strip()
    if not client_id.endswith(".apps.googleusercontent.com"):
        errors.append(
            "client_id must end with .apps.googleusercontent.com "
            "(Google Cloud Console → Credentials → OAuth 2.0 Client IDs)."
        )
    if len(client_secret) < 10:
        errors.append("client_secret looks too short.")
    if errors:
        return None, errors, notes
    try:  # live no-side-effect ping: the OIDC discovery document
        with urllib.request.urlopen(
            "https://accounts.google.com/.well-known/openid-configuration",
            timeout=10,
        ) as resp:
            disco = json.loads(resp.read().decode())
        notes.append(
            f"Google discovery doc fetched (token endpoint {disco.get('token_endpoint')})."
        )
    except Exception as e:  # noqa: BLE001
        notes.append(f"discovery doc unreachable ({e}) — saved without live check.")
    blob = {
        "installed": {
            "client_id": client_id,
            "client_secret": client_secret,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "redirect_uris": [f"{origin}/auth/google/callback"],
        }
    }
    return blob, errors, notes


def _validate_generic_oauth_client(fields: dict, origin: str, slug: str) -> tuple[dict | None, list[str], list[str]]:
    errors: list[str] = []
    client_id = str(fields.get("client_id") or "").strip()
    client_secret = str(fields.get("client_secret") or "").strip()
    redirect_uri = str(fields.get("redirect_uri") or "").strip() or (
        f"{origin}/auth/{slug}/callback"
    )
    if len(client_id) < 8:
        errors.append("client_id looks too short.")
    if len(client_secret) < 10:
        errors.append("client_secret looks too short.")
    if not redirect_uri.startswith("https://"):
        errors.append("redirect_uri must be https.")
    blob = {
        "client_id": client_id,
        "client_secret": client_secret,
        "redirect_uri": redirect_uri,
    }
    return (None if errors else blob), errors, []


# Code validators for rows that still live in the committed registry (an app
# with a plugin brings its own: ``check_sign_in_client(fields, origin)``). An
# oauth RECORD declares its own checks in ``oauth.setup`` (field_checks,
# strict_redirect, live_check) and is validated by neo/domain/app_setup.py —
# that is how slack's moved out of this file (S2).
_VALIDATORS = {
    # google_* rows share oauth_client.json ({"installed": {...}} shape).
    "google_primary": _validate_google,
    "google_gmail_compose": _validate_google,
    "google_youtube": _validate_google,
}


def _atomic_write_0600(path: Path, blob: dict | bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(blob.decode() if isinstance(blob, bytes) else json.dumps(blob, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    os.chmod(path, 0o600)


def _client_writer(request: Request, slug: str, target: Path, blob: dict, by: str):
    """Saves a checked sign-in client where the connect flow reads it, and
    returns the undo. The org setting + system secret of a connection provider
    win over the file (app_auth.load_client), so where they are in use they
    get the new pair too."""
    from neo.core import app_secrets, org_config  # noqa: WPS433
    from neo.core import conn_providers as cp  # noqa: WPS433

    def write():
        old_file = target.read_bytes() if target.exists() else None
        p = cp.for_slug(slug)
        key = f"oauth_{p.id}_client_id" if p is not None else ""
        old_id = (org_config.get(key) if key and org_config.is_set(key) else "") or ""
        old_secret = (app_secrets.get(p.secret_name) or "") if old_id and p.secret_name else ""

        def undo() -> None:
            if old_file is None:
                target.unlink(missing_ok=True)
            else:
                _atomic_write_0600(target, old_file)
            if old_id:
                org_config.set(key, old_id, by=by)
                if old_secret:
                    app_secrets.upsert(p.secret_name, old_secret, owner="")
                elif p.secret_name:
                    app_secrets.remove(p.secret_name, owner="")

        try:
            _atomic_write_0600(target, blob)
            if old_id:
                if p.secret_name:
                    app_secrets.upsert(p.secret_name, blob["client_secret"], owner="")
                org_config.set(key, blob["client_id"], by=by)
        except Exception:
            undo()
            raise
        return undo
    return write


def _save_org_keys(request: Request, slug: str, integ, body: dict, origin: str,
                   target: Path, by: str):
    """Set up / Replace key for an app that runs on org keys: ask the provider
    about everything first; save all of it or nothing. The keys in use stay in
    use until then. No key is ever sent back or logged."""
    from neo.domain import app_setup, org_setup  # noqa: WPS433

    def refuse(errors, status=422, **more):
        return JSONResponse({"ok": False, "errors": errors, "notes": [], **more},
                            status_code=status)

    new, client, errors = org_setup.read_fields(slug, body)
    blob = None
    if client and not errors and not str(body.get("redirect_uri") or origin).startswith("https://"):
        name = integ.display_name.split(" (")[0]
        return refuse([f"{name} only signs people in to a Neo that has an https address. "
                       f"This one runs at {origin}. Give it an https address first, then "
                       "save the keys here."])
    if client and not errors:
        blob, errors, _notes = app_setup.validate_credentials(
            slug, {**client, "redirect_uri": body.get("redirect_uri")}, origin)
    if errors:
        return refuse(errors)
    with org_setup.one_at_a_time(slug):
        checked = org_setup.check(slug, new, client,
                                  allow_other_workspace=body.get("allow_other_workspace") is True)
        if checked.errors:
            return refuse(checked.errors, other_workspace=checked.other_workspace)
        try:
            org_setup.save(slug, new, by=by, save_client=(
                _client_writer(request, slug, target, blob, by) if blob else None))
        except org_setup.SaveFailed as e:
            return refuse(["The keys are fine, but Neo could not save them on this server. "
                           + ("The keys you had before are still in use." if e.undone else
                              "Neo could not put all the old keys back either: check the free "
                              "disk space of this server, then fill in every key here again.")],
                          status=500)
    if blob:
        try:   # sign-in clients are built once at boot: use the new one now
            from ..auth import build_oauth  # noqa: WPS433
            request.app.state.oauth = build_oauth()
        except Exception:  # noqa: BLE001 -- saved; applies on the next restart
            log.warning("setup_wizard: oauth rebuild failed", exc_info=True)
    log.info("setup_wizard: %s saved org keys of %s: %s", by, slug,
             sorted([*new, *client]))
    after = org_setup.saved(slug, checked, by=by)
    still = org_setup.missing(slug)
    ws, bot = checked.facts.get("workspace"), checked.facts.get("bot")
    notes = list(checked.notes)
    if ws:
        notes.insert(0, f"{integ.display_name.split(' (')[0]} accepted the keys: workspace {ws}"
                        + (f", bot {bot}." if bot else "."))
    return {"ok": True, "written": target.name if blob else "", "notes": notes,
            "workspace": ws or "", "bot": bot or "", "missing": still,
            "ready": not still, "next": after}


@router.post("/{slug}/restore")
def setup_restore(slug: str, request: Request):
    """Add a removed shipped app back, as a fresh install would have it."""
    user, err = _require_super(request)
    if err:
        return err
    from neo.domain import app_seed  # noqa: WPS433
    try:
        state = app_seed.restore(slug)
    except LookupError:
        return JSONResponse({"error": "not_a_shipped_app"}, status_code=404)
    except Exception:  # noqa: BLE001
        log.exception("setup_wizard: restore of %s failed", slug)
        return JSONResponse({"error": "restore_failed"}, status_code=500)
    log.info("setup_wizard: %s added %s back (%s)", user.get("email") or "?", slug, state)
    return {"ok": True, "state": state}


@router.post("/{slug}/credentials")
async def setup_credentials(slug: str, request: Request):
    user, err = _require_super(request)
    if err:
        return err
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        return JSONResponse({"error": "invalid_json"}, status_code=400)
    reg = _registry()
    integ = reg.get_integration(slug)
    if integ is None:
        return JSONResponse({"error": "unknown_integration"}, status_code=404)
    recipe = reg.setup_recipe(integ)
    cred_file = (recipe or {}).get("credential_file")
    if not cred_file:
        return JSONResponse(
            {"error": "paste_not_supported",
             "detail": "This integration is configured via its console/env "
                       "steps (the wizard never writes .env). Follow the "
                       "numbered steps instead."},
            status_code=400,
        )
    origin = _origin(request, body)
    from neo.domain import app_setup, org_setup  # noqa: WPS433
    if org_setup.declared(slug):
        # Key checks wait on the provider's site: never on the event loop.
        from starlette.concurrency import run_in_threadpool  # noqa: WPS433
        return await run_in_threadpool(
            _save_org_keys, request, slug, integ, body, origin,
            reg.creds_dir() / cred_file, (user.get("email") or "").lower())
    if _org_settings.is_secondary_google_slug(slug):
        validator = _validate_google
    else:
        validator = _VALIDATORS.get(slug)
    if validator is None:
        from neo.core import app_plugins  # noqa: WPS433
        validator = app_plugins.hook(slug, "check_sign_in_client")
    if validator is None and app_setup.has_record_validator(slug):
        validator = (lambda fields, org:
                     app_setup.validate_credentials(slug, fields, org))
    validator = validator or (
        lambda fields, org: _validate_generic_oauth_client(fields, org, slug)
    )
    blob, errors, notes = validator(body, origin)
    if errors or blob is None:
        return JSONResponse(
            {"ok": False, "errors": errors, "notes": notes}, status_code=422
        )
    target = reg.creds_dir() / cred_file
    _atomic_write_0600(target, blob)
    log.info(
        "setup_wizard: %s wrote %s for org origin %s",
        (user.get("email") or "?"), cred_file, origin,
    )
    return {
        "ok": True,
        "written": cred_file,  # bare filename only — never the full blob back
        "notes": notes,
        "next": (f"Press Connect on the {integ.display_name} card to run the "
                 f"OAuth flow at {integ.start_route}." if integ.start_route
                 else "Done."),
    }


def register_router(app) -> None:
    app.include_router(router)
