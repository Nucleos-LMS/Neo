"""Read.AI OAuth callback — exchanges authorization_code for access/refresh tokens.

Pattern matches the existing /auth/{google,microsoft}/callback shape but writes
the tokens to <creds dir>/readai_token.json instead of
the session cookie. This is a one-time setup flow — the owner visits /auth/readai/
start, consents at authn.read.ai, lands back here, and the tokens get persisted
for Neo to use via the flag-gated wrapper pattern.
"""
from __future__ import annotations

import html
import base64
import json
import logging
import os
from neo.core import net_reach
from neo.core.service_api import own_address
from neo.core.config import setting
import time
import shutil
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from neo.core import paths as _neo_paths  # instance layout (creds dir)
from neo.web import oauth_state, org_connection_gate
from neo.web.oauth_finish_page import render_finish_page

log = logging.getLogger("neo.web.readai")

router = APIRouter()

CLIENT_CONFIG_PATH = _neo_paths.creds_dir_at_import() / "readai_oauth_client.json"
TOKEN_OUT_PATH = _neo_paths.creds_dir_at_import() / "readai_token.json"
FLAG_PATH = _neo_paths.creds_dir_at_import() / "readai_enabled.flag"

# The user the Neo services run as. Every reader of this token — the session
# worker, the Slack channel, spawned agents — is that user, NOT root, and this
# callback runs inside neo-web AS root. A hardcoded account name here once
# named a user that did not exist on the box, so the grant was a silent no-op.
SERVICE_USER = setting("SERVICE_USER", "") or _neo_paths.service_user()


def _grant_service_read(*paths: Path) -> None:
    """Make a root-written credential file readable by the Neo service user.

    0640 is the load-bearing part, and the reason is non-obvious: the
    credentials dir carries a default ACL granting SERVICE_USER read, so every
    new file already has a `user:<svc>:r--` entry — but chmod 0600 sets the ACL
    mask to `---`, which renders that entry `#effective:---`. The token is then
    present, valid, freshly granted, and unreadable, and the wrapper reports the
    integration as disconnected (Read.AI reconnected fine and every
    lookup still failed). setfacl is belt-and-braces for a dir without the
    default ACL; the mode is what actually does the work.
    """
    for path in paths:
        try:
            os.chmod(path, 0o640)
        except OSError:
            log.warning("readai_oauth: chmod failed on %s", path, exc_info=True)
        if shutil.which("setfacl"):
            try:
                subprocess.run(
                    ["setfacl", "-m", f"u:{SERVICE_USER}:r", str(path)],
                    check=False, capture_output=True, timeout=10,
                )
            except (OSError, subprocess.SubprocessError):
                log.warning(
                    "readai_oauth: setfacl failed on %s", path, exc_info=True
                )


def _redirect_uri(request: Request) -> str:
    """The callback this app actually serves. Must match what we register.

    Resolved from the deployment's own origin (oauth_state.public_origin) —
    no hostname is hardcoded here, so another deployment of this codebase
    registers its OWN callback rather than ours."""
    return f"{oauth_state.public_origin(request)}/auth/readai/callback"


def _ensure_client(request: Request, force: bool = False) -> dict[str, Any] | None:
    """Return a usable client config, registering a new one when needed.

    WHY: Read.AI retired the dev.read.ai console — the hostname
    does not even resolve — and moved to OAuth 2.1 with dynamic client
    registration. The client hand-registered there stopped being
    honoured by api.read.ai/mcp, so every token minted from it came back
    ``invalid_token``. Pressing Reauthorize re-ran consent against that same
    dead client and could never succeed; meetings quietly stopped being
    captured and no notetakers could be dispatched.

    Registration is an unauthenticated POST, so Neo performs it itself and
    writes the minted secret straight to the credentials file — it never
    passes through a chat surface or a human's clipboard.

    Returns None when there is no usable client AND registration failed, so
    the caller can fall back to the manual setup wizard."""
    from . import client as readai_search

    if not force and not readai_search.needs_registration(CLIENT_CONFIG_PATH):
        return _load_client()
    try:
        cfg = readai_search.register_client(_redirect_uri(request))
        readai_search.write_client_config(cfg, CLIENT_CONFIG_PATH)
        # Belt and braces on the ACL: a client file nobody can read is a dead
        # integration that reports itself connected — exactly how the TOKEN
        # broke.
        _grant_service_read(CLIENT_CONFIG_PATH)
        log.info("readai_oauth: registered a fresh OAuth client (force=%s)", force)
        return cfg
    except Exception:  # noqa: BLE001 — registration is best-effort
        log.exception("readai_oauth: dynamic client registration failed")
        # A stale-but-present config is still better than nothing: let the
        # caller try it rather than dead-ending a user who just wants to
        # reconnect.
        if CLIENT_CONFIG_PATH.exists():
            try:
                return _load_client()
            except Exception:  # noqa: BLE001
                log.exception("readai_oauth: existing client config unreadable")
        return None

def _client_is_stale() -> bool:
    """Has the provider stopped honouring the client we hold?

    The failure mode this exists for (it once cost seven days of
    uncaptured meetings): their AUTHORIZATION server kept issuing us perfectly
    good tokens while their RESOURCE server rejected every one with
    ``invalid_token``. Because the OAuth dance itself still succeeded end to
    end, reconnecting looked like the fix and was not: the owner consented twice in
    one morning and the next API call still 401'd. No amount of re-consent
    helps when the CLIENT is what the far side dropped.

    A stamped ``last_refresh_error`` is the durable "this connection is broken"
    signal, and someone pressing Connect on an already-broken connection is
    exactly when re-registering is free. A healthy reconnect never re-registers
    (needs_registration() alone would not fire: the client is DCR-minted and
    well-formed, it is just no longer recognised).
    """
    try:
        return bool(json.loads(TOKEN_OUT_PATH.read_text()).get("last_refresh_error"))
    except Exception:  # noqa: BLE001 - unreadable/missing token: don't re-register
        return False



def _load_client() -> dict[str, Any]:
    if not CLIENT_CONFIG_PATH.exists():
        raise RuntimeError(
            f"Read.AI OAuth client config missing at {CLIENT_CONFIG_PATH}. "
            "Register a client first via api.read.ai/oauth/register."
        )
    return json.loads(CLIENT_CONFIG_PATH.read_text())


@router.get("/auth/readai/start")
def start(request: Request):
    """Kick off the Read.AI OAuth flow. Generates state, builds authorize URL,
    redirects the user to authn.read.ai for consent. Requires the user to be
    signed into the web app first (so only the allowlisted the web app user can mint a
    Read.AI token through this flow)."""
    user = request.session.get("user")
    if not user:
        return RedirectResponse(url="/login")
    # One Read.AI account serves the whole organization, and starting here can
    # also replace the organization's sign-in client. Administrators only.
    if not org_connection_gate.is_administrator(request, user.get("email")):
        log.warning("readai_oauth: refused start for %s (not an administrator)",
                    user.get("email"))
        return org_connection_gate.refused_page("Read.AI")
    # UNCONFIGURED → the SETUP WIZARD, never a 500 (
    # tapping Reconnect on staging returned Internal Server Error).
    # The wizard lives in the app now, not on the retired Jinja page —
    # sending people there is what made Connect "kill all the css".
    # There's nothing to authorize against until the org's OAuth client
    # exists, and creating it IS the wizard's job — so Connect and
    # Workspace setup are one flow.
    # Self-register first: a missing config, or a legacy console-issued one,
    # gets replaced by a freshly minted DCR client before we build the
    # authorize URL. `?reregister=1` forces it for a deliberate retry.
    # A broken connection gets a FRESH CLIENT before the consent screen, so
    # the one tap the user makes actually fixes it. Three ways to get there:
    # no usable client at all, a legacy console-issued one (needs_registration
    # inside _ensure_client), or a DCR client the provider has since dropped
    # (_client_is_stale). `?reregister=1` forces it for a deliberate retry.
    force = (
        request.query_params.get("reregister") in ("1", "true", "yes")
        or _client_is_stale()
    )
    cfg = _ensure_client(request, force=force)
    if not cfg:
        log.info("readai_oauth: not configured — routing to the setup wizard")
        return RedirectResponse(
            url="/app/integrations?setup=readai#setup-wizard", status_code=302,
        )
    state = oauth_state.issue(request.session, "readai")
    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": cfg["redirect_uri"],
        "response_type": "code",
        "scope": cfg["scope"],
        "state": state,
        "audience": cfg["audience"],
        # The MCP sign-in rules require it, and Read.AI's server supports S256.
        **oauth_state.pkce_begin(request, "readai", state),
    }
    url = f"{cfg['authorization_endpoint']}?{urllib.parse.urlencode(params)}"
    log.info("readai_oauth: starting flow user=%s", user.get("email"))
    return RedirectResponse(url=url)


@router.get("/auth/readai/callback", response_class=HTMLResponse)
def callback(request: Request):
    """Read.AI's redirect after consent. Exchange the code for tokens,
    persist to credentials dir, render a tiny success page."""
    user = request.session.get("user")
    if not user:
        raise HTTPException(401, "not signed in")
    # Checked again: this is the step that writes the organization's file.
    if not org_connection_gate.is_administrator(request, user.get("email")):
        log.warning("readai_oauth: refused callback for %s (not an administrator)",
                    user.get("email"))
        return org_connection_gate.refused_page("Read.AI")

    code = request.query_params.get("code")
    state = request.query_params.get("state")
    error = request.query_params.get("error")

    if error:
        log.warning("readai_oauth: provider returned error=%s", error)
        return HTMLResponse(
            f"<h1>Read.AI auth error</h1><p>{html.escape(error)}: "
            f"{html.escape(request.query_params.get('error_description', ''))}</p>",
            status_code=400,
        )

    if not code:
        raise HTTPException(400, "missing code")
    # ONE-SHOT state: consume() burns the match. A duplicate hit of this
    # callback (double-click, refresh, prefetch) would otherwise re-exchange
    # the same authorization code — and Ory answers code reuse by revoking
    # every token already issued from it, killing the connection that was
    # just saved (observed: each reconnect died minutes later
    # this way).
    if not oauth_state.consume(request.session, "readai", state):
        raise HTTPException(400, "state mismatch or already used")
    verifier = oauth_state.pkce_take(request, "readai", state)
    if not verifier:
        raise HTTPException(400, "this sign-in is no longer open: connect again")

    cfg = _load_client()
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": cfg["redirect_uri"],
    }).encode()
    auth = base64.b64encode(
        f"{cfg['client_id']}:{cfg['client_secret']}".encode()
    ).decode()
    try:
        req = urllib.request.Request(
            own_address(cfg.get("token_endpoint"), "https://authn.read.ai/oauth2/token",
                            "read.ai", RuntimeError),
            data=body,
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {auth}",
            },
            method="POST",
        )
        with net_reach.urlopen(req, timeout=20) as resp:
            tokens = json.loads(resp.read().decode())
    except Exception as e:
        log.exception("readai_oauth: token exchange failed")
        return HTMLResponse(
            f"<h1>Token exchange failed</h1><pre>{html.escape(str(e))}</pre>",
            status_code=500,
        )

    # Persist tokens with expires_at absolute timestamp + the client refs we
    # need for refresh later.
    expires_in = tokens.get("expires_in", 3600)
    persist = {
        "access_token": tokens["access_token"],
        "refresh_token": tokens.get("refresh_token"),
        "expires_at": int(time.time()) + int(expires_in),
        "scope": tokens.get("scope", cfg["scope"]),
        "token_type": tokens.get("token_type", "Bearer"),
        "id_token": tokens.get("id_token"),
        "issued_at": int(time.time()),
        "client_id": cfg["client_id"],
    }
    # The organization's own slot: the only one the Read.AI wrapper reads. Only
    # an administrator gets this far (above), and never a nameless session.
    from neo.core import connections
    connections.require_person((user or {}).get("email"))
    token_out, flag_out = TOKEN_OUT_PATH, FLAG_PATH
    token_out.parent.mkdir(parents=True, exist_ok=True)
    tmp = token_out.with_name(token_out.name + ".tmp")
    tmp.write_text(json.dumps(persist, indent=2))
    os.replace(tmp, token_out)
    # Recreate the flag to mark the token as live + readable
    flag_out.touch()
    # NOT 0600: see _grant_service_read — the services that read this token do
    # not run as root, and a 0600 token reads as "Read.AI not connected".
    _grant_service_read(token_out, flag_out)
    log.info(
        "readai_oauth: saved tokens for %s at %s, expires_in=%ds, refresh_token=%s",
        user.get("email"), token_out, expires_in,
        "present" if persist["refresh_token"] else "ABSENT",
    )
    # Connect-card auto-resume: the consent just completed, so ping any task
    # whose recent connect card asked for Read.AI — Neo continues on its own
    # instead of waiting for the user to type "connected" (same principle as
    # the google-connect and secret-card resumes).
    try:
        from neo.web.routes.tasks import notify_connection_restored  # noqa: WPS433
        notify_connection_restored(
            request.app, slug="readai", display_name="Read.AI",
            account=(user.get("email") or None),
            user_email=(user.get("email") or None),
        )
    except Exception:  # noqa: BLE001
        log.warning("readai reconnect-notify failed", exc_info=True)
    renews = ("yes" if persist["refresh_token"]
              else "no, someone has to connect again when it runs out")
    return render_finish_page(
        ok=True,
        title="Read.AI connected — Neo",
        heading="Read.AI connected ✓",
        body_html=("<p>Neo can now search your organization's Read.AI meetings.</p>"
                   f"<p>Renews by itself: {renews}.</p>"),
        slug="readai",
        back_href="/app",
    )
