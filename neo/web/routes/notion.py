"""Notion OAuth callback — exchanges authorization_code for an access token.

One-time setup flow:
the owner hits /auth/notion/start while signed into the web app, consents at
api.notion.com, lands back on /auth/notion/callback, and the access token
is persisted to <creds dir>/notion_token.json for
Neo to consume via the flag-gated neo.domain.notion wrapper.

Notion specifics:
  - token endpoint expects JSON (not form-urlencoded)
  - Basic auth with client_id:client_secret on the token endpoint
  - public-integration tokens do NOT expire (no expires_in / refresh_token
    in the typical response); we persist expires_at only if the provider
    actually returns one, so the registry's "not expired" branch stays clean
"""
from __future__ import annotations

import html
import base64
import json
import logging
import os
import shutil
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import oauth_state
from ..oauth_finish_page import provider_error
from neo.core import paths as _neo_paths  # instance layout (creds dir)
from neo.core.service_api import own_address

log = logging.getLogger("neo.web.notion")

router = APIRouter()

CLIENT_CONFIG_PATH = _neo_paths.creds_dir_at_import() / "notion_oauth_client.json"
# Renamed from notion_token.json to make space distinct
# from the legacy Internal-Integration-Token filename neo.domain.notion
# treats as a defensive fallback. integrations_registry.py's Notion
# entry references this same path for token_present detection.
TOKEN_OUT_PATH = _neo_paths.creds_dir_at_import() / "notion_oauth_token.json"
FLAG_PATH = _neo_paths.creds_dir_at_import() / "notion_enabled.flag"

DEFAULT_AUTHORIZE_URL = "https://api.notion.com/v1/oauth/authorize"
DEFAULT_TOKEN_URL = "https://api.notion.com/v1/oauth/token"
from neo.core.vault_acl import TURN_ACCOUNT as ACL_READ_USER  # the turn account that reads tokens


def _client_config_path() -> Path:
    return Path(
        os.environ.get("NOTION_OAUTH_CLIENT_PATH", str(CLIENT_CONFIG_PATH))
    )


def _token_out_path(user: str | None = None) -> Path:
    """WHERE a completed Notion handshake lands.

    INDIVIDUALIZED: each token is stored in the namespace of the person who
    connected it. One fixed file for the whole deployment would let one
    person's grant replace the org's -- their workspace, everyone else's
    queries.

    For the PRIMARY user that namespace IS the legacy flat file (notion is
    not per_user_only), so the owner's connect keeps populating the shared token
    and the org leg that everybody else falls back to is unchanged.

    The env override still wins outright, for tests and pinned callers.
    """
    pinned = os.environ.get("NOTION_TOKEN_PATH")
    if pinned:
        return Path(pinned)
    # A resolver error stops the sign-in. Falling back to the shared file here
    # would hand one person's grant to everybody.
    return _connections().token_path(user, "notion")


def _flag_out_path(user: str | None = None) -> Path:
    pinned = os.environ.get("NOTION_FLAG_PATH")
    if pinned:
        return Path(pinned)
    fp = _connections().flag_path(user, "notion")
    return fp if fp is not None else _token_out_path(user).with_name(FLAG_PATH.name)


def _connections():
    """neo.core.connections, importable from either process layout."""
    from neo.core import connections  # noqa: WPS433
    return connections


def _load_client() -> dict[str, Any]:
    path = _client_config_path()
    if not path.exists():
        raise RuntimeError(
            f"Notion OAuth client config missing at {path}. Create one with "
            f"the public-integration client_id / client_secret from "
            f"Notion's integrations settings page (my-integrations)."
        )
    return json.loads(path.read_text())


def _persist_token(token: dict[str, Any], user: str | None = None) -> Path:
    """Atomic write of the OAuth token plus the turn-account read ACL.

    Notion's public-integration tokens are typically long-lived (no
    ``expires_in`` returned). We persist ``expires_at`` only when the
    provider supplied it so the integrations dashboard's expiry classifier
    doesn't mis-flag a non-expiring token as expired.
    """
    user = _connections().require_person(user)   # never the primary's slot for a blank user
    out = _token_out_path(user)
    out.parent.mkdir(parents=True, exist_ok=True)

    now = int(time.time())
    persist: dict[str, Any] = {
        "access_token": token["access_token"],
        "token_type": token.get("token_type", "bearer"),
        "issued_at": now,
        "scope": token.get("scope", ""),
        "workspace_id": token.get("workspace_id"),
        "workspace_name": token.get("workspace_name"),
        "workspace_icon": token.get("workspace_icon"),
        "bot_id": token.get("bot_id"),
        "owner": token.get("owner"),
        "duplicated_template_id": token.get("duplicated_template_id"),
    }
    if token.get("refresh_token"):
        persist["refresh_token"] = token["refresh_token"]
    if token.get("expires_in"):
        try:
            persist["expires_at"] = now + int(token["expires_in"])
        except (TypeError, ValueError):
            pass

    fd, tmp = tempfile.mkstemp(
        dir=str(out.parent), prefix=f".{out.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(persist, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, out)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    try:
        os.chmod(out, 0o640)
    except OSError:
        log.warning("notion_persist: chmod failed on %s", out, exc_info=True)

    flag = _flag_out_path(user)
    try:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
        os.chmod(flag, 0o640)
    except OSError:
        log.warning("notion_persist: flag touch failed on %s", flag, exc_info=True)

    if shutil.which("setfacl"):
        try:
            subprocess.run(
                ["setfacl", "-m", f"u:{ACL_READ_USER}:r", str(out), str(flag)],
                check=False, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            log.warning("notion_persist: setfacl failed", exc_info=True)

    log.info(
        "notion_oauth: saved token workspace=%s bot=%s refresh_token=%s",
        persist.get("workspace_name"),
        persist.get("bot_id"),
        "present" if persist.get("refresh_token") else "absent",
    )
    return out


def _exchange_code(cfg: dict[str, Any], code: str) -> dict[str, Any]:
    """POST to Notion's token endpoint with Basic auth + JSON body."""
    auth = base64.b64encode(
        f"{cfg['client_id']}:{cfg['client_secret']}".encode()
    ).decode()
    body = json.dumps({
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": cfg["redirect_uri"],
    }).encode()
    endpoint = own_address(cfg.get("token_endpoint"), DEFAULT_TOKEN_URL, "notion.com", RuntimeError)
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Authorization": f"Basic {auth}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


@router.get("/auth/notion/start")
def start(request: Request):
    """Kick off the Notion OAuth flow.

    Requires the web app login so only allowlisted users can mint a workspace
    token through this endpoint. Stores a CSRF ``state`` on the session and
    bounces the user to Notion's consent page.
    """
    user = request.session.get("user")
    if not user:
        return RedirectResponse(url="/login")
    # UNCONFIGURED → the SETUP WIZARD, never a 500 (
    # tapping Reconnect on staging returned Internal Server Error).
    # The wizard lives in the app now, not on the retired Jinja page —
    # sending people there is what made Connect "kill all the css".
    # There's nothing to authorize against until the org's OAuth client
    # exists, and creating it IS the wizard's job — so Connect and
    # Workspace setup are one flow.
    try:
        cfg = _load_client()
    except Exception:  # noqa: BLE001 — missing/unreadable client config
        log.info("notion_oauth: not configured — routing to the setup wizard")
        return RedirectResponse(
            url="/app/integrations?setup=notion#setup-wizard", status_code=302,
        )
    state = oauth_state.issue(request.session, "notion")
    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": cfg["redirect_uri"],
        "response_type": "code",
        "owner": cfg.get("owner", "user"),
        "state": state,
    }
    authorize_url = cfg.get("authorization_endpoint") or DEFAULT_AUTHORIZE_URL
    url = f"{authorize_url}?{urllib.parse.urlencode(params)}"
    log.info("notion_oauth: starting flow user=%s", user.get("email"))
    return RedirectResponse(url=url)


@router.get("/auth/notion/callback", response_class=HTMLResponse)
def callback(request: Request):
    """Notion's redirect after consent. Exchange code → persist → success page."""
    user = request.session.get("user")
    if not user:
        raise HTTPException(401, "not signed in")

    code = request.query_params.get("code")
    state = request.query_params.get("state")
    error = request.query_params.get("error")

    if error:
        log.warning("notion_oauth: provider returned error=%s", error)
        return HTMLResponse(
            f"<h1>Notion auth error</h1><p>{html.escape(error)}: "
            f"{html.escape(request.query_params.get('error_description', ''))}</p>",
            status_code=400,
        )

    if not code:
        raise HTTPException(400, "missing code")
    if not oauth_state.consume(request.session, "notion", state):
        raise HTTPException(400, "state mismatch or already used")

    cfg = _load_client()
    try:
        token = _exchange_code(cfg, code)
    except Exception as e:
        log.exception("notion_oauth: token exchange failed")
        return HTMLResponse(
            f"<h1>Token exchange failed</h1><pre>{html.escape(str(e))}</pre>",
            status_code=500,
        )

    if not token.get("access_token"):
        return HTMLResponse(
            f"<h1>Notion auth error</h1><pre>{html.escape(provider_error(token))}</pre>",
            status_code=400,
        )

    # The SIGNED-IN account's email is the namespace key — `user` here is
    # the session dict, not a string (passing it whole silently fell back to
    # the shared path).
    out = _persist_token(token, (user or {}).get("email"))
    workspace_name = token.get("workspace_name") or "(unnamed workspace)"
    has_refresh = "yes" if token.get("refresh_token") else "no (token is long-lived)"
    return HTMLResponse(
        f"""<!doctype html>
<html><head><title>Notion connected — Neo</title>
<style>body{{font-family:system-ui;max-width:680px;margin:4rem auto;padding:0 1rem;line-height:1.5}}
.ok{{color:#15803d}}pre{{background:#f3f4f6;padding:1rem;border-radius:8px;overflow-x:auto}}</style>
</head><body>
<h1 class="ok">Notion connected ✓</h1>
<p>Workspace: <code>{html.escape(str(workspace_name))}</code></p>
<p>Tokens persisted to <code>{html.escape(str(out))}</code>.</p>
<p>Refresh token: {has_refresh}.</p>
<p>You can close this tab. Neo will now use the Notion HTTP API via the
flag-gated wrapper at <code>neo.domain.notion</code>.</p>
</body></html>"""
    )


def register_router(app) -> None:
    """Include this module's router on the FastAPI app.

    Exposed as a callable (rather than the bare ``router`` symbol) so the
    test_wiring.py parametrized harness can pin the create_app -> module
    edge with its standard spy mechanism. See ticket notion-oauth-wire-up.
    """
    app.include_router(router)
