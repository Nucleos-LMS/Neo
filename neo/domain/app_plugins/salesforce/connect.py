"""Salesforce OAuth callback — exchanges authorization_code for an access +
refresh token so Neo can read the org's CRM through the owned wrapper at
neo.domain.salesforce.

One-time setup flow: the owner hits /auth/salesforce/start while signed into
The web app, consents at login.salesforce.com, lands back on
/auth/salesforce/callback, and the token is persisted to
<creds dir>/salesforce_token.json (gated by
salesforce_enabled.flag).

Salesforce specifics that differ from Notion/Slack:
  - token endpoint is form-urlencoded with client_id + client_secret in the
    BODY (no Basic auth)
  - the response carries ``instance_url`` (the per-org API host) which the
    wrapper MUST persist — API calls go to {instance_url}/services/data/...
  - access tokens (session ids) have no ``expires_in``; longevity is the
    ``refresh_token`` (requested via the ``refresh_token`` scope). We persist
    the refresh_token so the wrapper can re-mint sessions reactively on 401.

The plugin hands :data:`router` to the web app (``web_router``), which registers
it before auth_router: that one owns the parameterized
/auth/{provider}/callback that would otherwise shadow /auth/salesforce/callback.
"""
from __future__ import annotations

import html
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

from neo.core import paths as _neo_paths  # instance layout (creds dir)
from neo.core import net_reach
from neo.web import oauth_state
from neo.web.oauth_finish_page import render_finish_page
from neo.domain import app_auth

log = logging.getLogger("neo.web.salesforce")

router = APIRouter()

CLIENT_CONFIG_PATH = _neo_paths.creds_dir_at_import() / "salesforce_oauth_client.json"
TOKEN_OUT_PATH = _neo_paths.creds_dir_at_import() / "salesforce_token.json"
FLAG_PATH = _neo_paths.creds_dir_at_import() / "salesforce_enabled.flag"

# Salesforce production login host. Sandbox orgs use test.salesforce.com —
# override via the "login_base" key in the client config if needed.
DEFAULT_LOGIN_BASE = "https://login.salesforce.com"
from neo.core.vault_acl import TURN_ACCOUNT as ACL_READ_USER  # the turn account that reads tokens

# api scope → REST/SOQL access; refresh_token → offline re-mint; the id/
# profile scopes let the callback show which user connected.
DEFAULT_SCOPES = ("api", "refresh_token", "id")


def _client_config_path() -> Path:
    return Path(
        os.environ.get("SALESFORCE_OAUTH_CLIENT_PATH", str(CLIENT_CONFIG_PATH))
    )


def _connections():
    """neo.core.connections, importable from either process layout."""
    from neo.core import connections  # noqa: WPS433
    return connections


def _token_out_path(user: str | None = None) -> Path:
    """WHERE a completed Salesforce handshake lands.

    INDIVIDUALIZED (the owner: Salesforce is "totally individualized").
    A CRM seat is a person's own login and a record touched as the wrong user
    is wrong data -- so the token lands in the connecting person's namespace
    instead of one shared file every teammate's connect overwrote.

    For the PRIMARY user that namespace IS the legacy flat file, so the org
    leg other people fall back to is unchanged. The env override wins
    outright, for tests and pinned callers.
    """
    pinned = os.environ.get("SALESFORCE_TOKEN_PATH")
    if pinned:
        return Path(pinned)
    # A resolver error stops the sign-in. Falling back to the shared file here
    # would hand one person's grant to everybody.
    return _connections().token_path(user, "salesforce")


def _flag_out_path(user: str | None = None) -> Path:
    pinned = os.environ.get("SALESFORCE_FLAG_PATH")
    if pinned:
        return Path(pinned)
    fp = _connections().flag_path(user, "salesforce")
    return fp if fp is not None else _token_out_path(user).with_name(FLAG_PATH.name)


def _load_client() -> dict[str, Any]:
    path = _client_config_path()
    if not path.exists():
        raise RuntimeError(
            f"Salesforce OAuth client config missing at {path}. Create it "
            f"from a terminal with the connected app's client_id (consumer "
            f"key) / client_secret (consumer secret) from Setup → App "
            f"Manager → your connected app, and a redirect_uri of "
            f'"<vulcan-origin>/auth/salesforce/callback".'
        )
    return json.loads(path.read_text())


def _scopes(cfg: dict[str, Any]) -> str:
    """Space-joined scopes — from config if present, else the default set."""
    scopes = cfg.get("scopes")
    if isinstance(scopes, (list, tuple)) and scopes:
        return " ".join(scopes)
    if isinstance(scopes, str) and scopes.strip():
        return scopes.strip()
    return " ".join(DEFAULT_SCOPES)


def _authorize_url(cfg: dict[str, Any]) -> str:
    base = (cfg.get("login_base") or DEFAULT_LOGIN_BASE).rstrip("/")
    return cfg.get("authorization_endpoint") or f"{base}/services/oauth2/authorize"


def _token_url(cfg: dict[str, Any]) -> str:
    base = (cfg.get("login_base") or DEFAULT_LOGIN_BASE).rstrip("/")
    return cfg.get("token_endpoint") or f"{base}/services/oauth2/token"


def _persist_token(token: dict[str, Any], user: str | None = None) -> Path:
    """Atomic write of the Salesforce token + turn-account read ACL + enable flag.

    We persist ``instance_url`` (the API host) alongside the access/refresh
    tokens because the wrapper builds every request URL from it. Salesforce
    doesn't return ``expires_in`` for the access token, so no ``expires_at``
    is stamped — the wrapper refreshes reactively on 401 using refresh_token.
    """
    user = _connections().require_person(user)   # never the primary's slot for a blank user
    out = _token_out_path(user)
    out.parent.mkdir(parents=True, exist_ok=True)

    now = int(time.time())
    persist: dict[str, Any] = {
        "access_token": token["access_token"],
        "instance_url": (token.get("instance_url") or "").rstrip("/"),
        "token_type": token.get("token_type", "Bearer"),
        "issued_at": now,
        "scope": token.get("scope", ""),
        "id": token.get("id"),
        "api_version": token.get("api_version", "v60.0"),
    }
    if token.get("refresh_token"):
        persist["refresh_token"] = token["refresh_token"]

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
        log.warning("salesforce_persist: chmod failed on %s", out, exc_info=True)

    flag = _flag_out_path(user)
    flag.parent.mkdir(parents=True, exist_ok=True)
    flag.touch()        # without it Salesforce is off, so a failure is not "connected"
    try:
        os.chmod(flag, 0o640)
    except OSError:
        log.warning("salesforce_persist: chmod failed on %s", flag, exc_info=True)

    if shutil.which("setfacl"):
        try:
            subprocess.run(
                ["setfacl", "-m", f"u:{ACL_READ_USER}:r", str(out), str(flag)],
                check=False, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            log.warning("salesforce_persist: setfacl failed", exc_info=True)

    log.info(
        "salesforce_oauth: saved token instance=%s refresh_token=%s",
        persist.get("instance_url"),
        "present" if persist.get("refresh_token") else "absent",
    )
    return out


def _what_came_back(token: dict[str, Any]) -> str:
    """The provider's refusal without its values: the answer may hold a token."""
    said = ": ".join(str(token[k])[:300] for k in ("error", "error_description")
                     if token.get(k))
    return said or f"Fields received: {', '.join(sorted(map(str, token))) or 'none'}"


def _exchange_code(cfg: dict[str, Any], code: str, verifier: str) -> dict[str, Any]:
    """POST to Salesforce's token endpoint with a form-urlencoded body."""
    body = urllib.parse.urlencode({
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "client_id": cfg["client_id"],
        "client_secret": cfg["client_secret"],
        "redirect_uri": cfg["redirect_uri"],
    }).encode()
    req = urllib.request.Request(
        _token_url(cfg),
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    with net_reach.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


@router.get("/auth/salesforce/start")
def start(request: Request):
    """Kick off the Salesforce OAuth flow.

    Requires the web app login so only allowlisted users can mint a token
    through this endpoint. Stores a CSRF ``state`` on the session and
    bounces the user to Salesforce's consent page.
    """
    user = request.session.get("user")
    if not user:
        return RedirectResponse(url="/login")
    try:
        cfg = _load_client()
    except RuntimeError:
        log.warning("salesforce_oauth: start blocked — client config missing")
        return render_finish_page(
            ok=False,
            title="Salesforce not configured — Neo",
            heading="Salesforce isn't set up yet",
            body_html=(
                "<p>Neo doesn't have a Salesforce connected app configured, so "
                "there's nothing to sign in to yet.</p>"
                "<p>To finish setup: create a Connected App in Salesforce "
                "(Setup &rarr; App Manager &rarr; New Connected App, enable "
                "OAuth), then give Neo its Consumer Key &amp; Secret &mdash; "
                "ask Neo in the thread and it will hand you a secure card to "
                "drop them into. Once saved, tap Connect again.</p>"
            ),
            back_href="/app",
            status_code=503,
        )
    state = oauth_state.issue(request.session, "salesforce")
    params = {
        "client_id": cfg["client_id"],
        "redirect_uri": cfg["redirect_uri"],
        "response_type": "code",
        "scope": _scopes(cfg),
        "state": state,
        # New Salesforce apps refuse a sign-in without it.
        **oauth_state.pkce_begin(request, "salesforce", state),
    }
    url = f"{_authorize_url(cfg)}?{urllib.parse.urlencode(params)}"
    log.info("salesforce_oauth: starting flow user=%s", user.get("email"))
    return RedirectResponse(url=url)


@router.get("/auth/salesforce/callback", response_class=HTMLResponse)
def callback(request: Request):
    """Salesforce's redirect after consent. Exchange code → persist → success."""
    user = request.session.get("user")
    if not user:
        raise HTTPException(401, "not signed in")

    code = request.query_params.get("code")
    state = request.query_params.get("state")
    error = request.query_params.get("error")

    if error:
        log.warning("salesforce_oauth: provider returned error=%s", error)
        return render_finish_page(
            ok=False,
            title="Salesforce auth error — Neo",
            heading="Salesforce auth error",
            body_html=(
                f"<p>{html.escape(error)}: "
                f"{html.escape(request.query_params.get('error_description', ''))}</p>"
            ),
            back_href="/app",
            status_code=400,
        )

    if not code:
        raise HTTPException(400, "missing code")
    if not oauth_state.consume(request.session, "salesforce", state):
        raise HTTPException(400, "state mismatch or already used")
    verifier = oauth_state.pkce_take(request, "salesforce", state)
    if not verifier:
        return render_finish_page(
            ok=False,
            title="Salesforce sign-in ended — Neo",
            heading="This sign-in is no longer open",
            body_html="<p>It was already used, took too long, or was begun by "
                      "someone else. Connect again to start a new one.</p>",
            back_href="/app",
            status_code=400,
        )

    cfg = _load_client()
    try:
        token = _exchange_code(cfg, code, verifier)
    except Exception as e:  # noqa: BLE001
        log.exception("salesforce_oauth: token exchange failed")
        return render_finish_page(
            ok=False,
            title="Token exchange failed — Neo",
            heading="Token exchange failed",
            body_html=f"<pre>{html.escape(str(e))}</pre>",
            back_href="/app",
            status_code=500,
        )

    if not token.get("access_token"):
        return render_finish_page(
            ok=False,
            title="Salesforce auth error — Neo",
            heading="Salesforce auth error",
            body_html=f"<p>{html.escape(_what_came_back(token))}</p>",
            back_href="/app",
            status_code=400,
        )
    if not token.get("instance_url"):
        return render_finish_page(
            ok=False,
            title="Salesforce auth error — Neo",
            heading="Salesforce auth error",
            body_html=(
                "<p>No instance_url returned — the wrapper needs it to reach "
                "the org's API.</p>"
                f"<p>{html.escape(_what_came_back(token))}</p>"
            ),
            back_href="/app",
            status_code=400,
        )

    # `user` is the session dict, not a string — the namespace key is the
    # signed-in account's email.
    email = (user or {}).get("email")
    try:
        # A renewal under way began with the old sign-in: let it finish first.
        with app_auth._SingleFlight(_token_out_path(email), app_auth.RENEW_WAIT_S) as lock:
            if not lock.acquired:
                raise OSError("a renewal did not finish")
            _persist_token(token, email)
    except OSError:
        log.exception("salesforce_oauth: sign-in not saved")
        return render_finish_page(
            ok=False,
            title="Salesforce not connected — Neo",
            heading="Salesforce is not connected",
            body_html="<p>Salesforce said yes, but the sign-in was not saved on "
                      "Neo's server. Connect again in a minute; if it happens "
                      "again, the server's disk may be full.</p>",
            back_href="/app",
            status_code=500,
        )
    instance = (token.get("instance_url") or "").rstrip("/")
    has_refresh = "yes" if token.get("refresh_token") else (
        "no — add the refresh_token scope to the connected app so sessions "
        "can auto-renew"
    )
    # Connect-card auto-resume (same principle as the google-connect resume).
    try:
        from neo.web.routes.tasks import notify_connection_restored  # noqa: WPS433
        notify_connection_restored(
            request.app, slug="salesforce", display_name="Salesforce",
            account=(user.get("email") or None),
            user_email=(user.get("email") or None))
    except Exception:  # noqa: BLE001
        log.warning("salesforce reconnect-notify failed", exc_info=True)
    return render_finish_page(
        ok=True,
        title="Salesforce connected — Neo",
        heading="Salesforce connected ✓",
        body_html=(
            f"<p>Org: <code>{html.escape(instance)}</code></p>"
            f"<p>Refresh token: {html.escape(has_refresh)}.</p>"
            "<p>Neo can now query your Salesforce CRM via the flag-gated "
            "wrapper at <code>neo.domain.salesforce</code>.</p>"
        ),
        slug="salesforce",
        back_href="/app",
    )
