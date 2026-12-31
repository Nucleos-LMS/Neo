"""GitHub App install flow — click-through connect for read-only repo access.

Unlike the Notion OAuth code-exchange flows, the GitHub
connection uses the **GitHub App installation** flow: we bounce the user
to ``github.com/apps/<slug>/installations/new``, GitHub renders its own
account picker + repo selector (read-only permissions are baked into the
app registration), and redirects back here with an ``installation_id``.
No long-lived secret is exchanged — Neo mints 1-hour installation
tokens on demand via ``neo/domain/github_app.py`` using the app's private
key.

Routes:
  - GET /auth/github/start    — login-gated; sets CSRF state; redirects
    to GitHub's install page.
  - GET /auth/github/callback — verifies state, confirms the
    installation belongs to OUR app via a JWT-authenticated API call,
    persists installation metadata + enable flag.

The app identity lives in
``<creds dir>/github_app_client.json``; the
private key stays at the ``private_key_path`` that client file names
(root-only).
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

from .. import oauth_state, org_connection_gate
from ..oauth_finish_page import render_finish_page
from neo.core import paths as _neo_paths  # instance layout (creds dir)

log = logging.getLogger("neo.web.github")

router = APIRouter()

CLIENT_CONFIG_PATH = _neo_paths.creds_dir_at_import() / "github_app_client.json"
INSTALLATION_OUT_PATH = _neo_paths.creds_dir_at_import() / "github_app_installation.json"
FLAG_PATH = _neo_paths.creds_dir_at_import() / "github_enabled.flag"

API_BASE = "https://api.github.com"
from neo.core.vault_acl import TURN_ACCOUNT as ACL_READ_USER  # the turn account that reads tokens


def _client_config_path() -> Path:
    return Path(os.environ.get("GITHUB_APP_CLIENT_PATH", str(CLIENT_CONFIG_PATH)))


def _installation_out_path() -> Path:
    return Path(
        os.environ.get("GITHUB_APP_INSTALLATION_PATH", str(INSTALLATION_OUT_PATH))
    )


def _flag_out_path() -> Path:
    return Path(os.environ.get("GITHUB_FLAG_PATH", str(FLAG_PATH)))


def _load_client() -> dict[str, Any]:
    path = _client_config_path()
    if not path.exists():
        raise RuntimeError(
            f"GitHub App client config missing at {path}. Expected keys: "
            f"app_id, client_id, app_slug, private_key_path."
        )
    return json.loads(path.read_text())


def _mint_app_jwt(cfg: dict[str, Any]) -> str:
    import jwt  # PyJWT

    key = Path(cfg["private_key_path"]).read_text()
    now = int(time.time())
    return jwt.encode(
        {"iat": now - 60, "exp": now + 540, "iss": cfg["client_id"]},
        key,
        algorithm="RS256",
    )


def _fetch_installation(cfg: dict[str, Any], installation_id: str) -> dict[str, Any]:
    """GET /app/installations/{id} authenticated AS THE APP.

    This is the integrity check: a forged ``installation_id`` for some
    other app 404s here because our JWT only resolves installations of
    our own app.
    """
    req = urllib.request.Request(
        f"{API_BASE}/app/installations/{urllib.parse.quote(str(installation_id))}",
        headers={
            "Authorization": f"Bearer {_mint_app_jwt(cfg)}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def _persist_installation(inst: dict[str, Any]) -> Path:
    """Atomic write of installation metadata + enable flag + turn-account read ACL."""
    out = _installation_out_path()
    out.parent.mkdir(parents=True, exist_ok=True)

    persist = {
        "installation_id": inst["id"],
        "account": (inst.get("account") or {}).get("login"),
        "account_type": (inst.get("account") or {}).get("type"),
        "repository_selection": inst.get("repository_selection"),
        "permissions": inst.get("permissions", {}),
        "app_slug": inst.get("app_slug"),
        "connected_at": int(time.time()),
    }

    fd, tmp = tempfile.mkstemp(dir=str(out.parent), prefix=f".{out.name}.", suffix=".tmp")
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
        log.warning("github_persist: chmod failed on %s", out, exc_info=True)

    flag = _flag_out_path()
    try:
        flag.parent.mkdir(parents=True, exist_ok=True)
        flag.touch()
        os.chmod(flag, 0o640)
    except OSError:
        log.warning("github_persist: flag touch failed on %s", flag, exc_info=True)

    if shutil.which("setfacl"):
        try:
            subprocess.run(
                ["setfacl", "-m", f"u:{ACL_READ_USER}:r", str(out), str(flag)],
                check=False, capture_output=True, timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            log.warning("github_persist: setfacl failed", exc_info=True)

    log.info(
        "github_app: saved installation id=%s account=%s selection=%s",
        persist["installation_id"], persist["account"],
        persist["repository_selection"],
    )
    return out


@router.get("/auth/github/start")
def start(request: Request):
    """Kick off the GitHub App install flow.

    Administrators only: the installation is the organization's. GitHub round-trips ``state``
    through the install redirect.
    """
    user = request.session.get("user")
    if not user:
        return RedirectResponse(url="/login")
    # One installation serves the whole organization, so connecting it (or
    # replacing it) is an administrator's act.
    if not org_connection_gate.is_administrator(request, user.get("email")):
        log.warning("github_app: refused start for %s (not an administrator)",
                    user.get("email"))
        return org_connection_gate.refused_page("GitHub")
    # UNCONFIGURED → the SETUP WIZARD, never a 500.
    # The wizard lives in the app now, not on the retired Jinja page —
    # sending people there would land them on an unstyled page.
    # There's nothing to authorize against until the org's OAuth client
    # exists, and creating it IS the wizard's job — so Connect and
    # Workspace setup are one flow.
    try:
        cfg = _load_client()
    except Exception:  # noqa: BLE001 — missing/unreadable client config
        log.info("github_oauth: not configured — routing to the setup wizard")
        return RedirectResponse(
            url="/app/integrations?setup=github#setup-wizard", status_code=302,
        )
    slug = (cfg.get("app_slug") or "").strip()
    if not slug:
        # Without the app's own name there is no install page to open.
        return RedirectResponse(
            url="/app/integrations?setup=github#setup-wizard", status_code=302,
        )
    state = oauth_state.issue(request.session, "github")
    url = (
        f"https://github.com/apps/{urllib.parse.quote(slug)}/installations/new"
        f"?{urllib.parse.urlencode({'state': state})}"
    )
    log.info("github_app: starting install flow user=%s", user.get("email"))
    return RedirectResponse(url=url)


@router.get("/auth/github/callback", response_class=HTMLResponse)
@router.get("/connections/github/callback", response_class=HTMLResponse)
def callback(request: Request):
    """GitHub's redirect after install. Verify → persist → success page.

    Registered under both paths: ``/auth/github/callback`` (matches the
    other provider routes) and ``/connections/github/callback`` (the
    Setup URL the GitHub App is registered with, and the user-facing
    "Connections" naming). GitHub sends the post-install redirect to the
    app's Setup URL, so the alias keeps the round-trip working regardless
    of which the app config points at.
    """
    user = request.session.get("user")
    if not user:
        raise HTTPException(401, "not signed in")
    # Checked again here: this is the step that writes the organization's
    # file, and it can be reached without /start.
    if not org_connection_gate.is_administrator(request, user.get("email")):
        log.warning("github_app: refused callback for %s (not an administrator)",
                    user.get("email"))
        return org_connection_gate.refused_page("GitHub")

    installation_id = request.query_params.get("installation_id")
    setup_action = request.query_params.get("setup_action", "install")
    state = request.query_params.get("state")

    if not installation_id:
        raise HTTPException(400, "missing installation_id")

    # The state minted at /start must ALWAYS round-trip.
    # Accepting a state-less callback let a third party drive a signed-in
    # user's browser here with an installation_id of THEIR choosing (login
    # CSRF: Neo would persist the attacker's installation). An install
    # begun directly on github.com is re-done from Neo's Connect button.
    if not state or not oauth_state.consume(request.session, "github", state):
        return HTMLResponse(
            "<h1>GitHub connection not started from Neo</h1>"
            "<p>This link is missing or reused its sign-in check. Start again from "
            '<a href="/app/integrations">Integrations</a> and tap Connect on GitHub.</p>',
            status_code=400,
        )

    cfg = _load_client()
    try:
        inst = _fetch_installation(cfg, installation_id)
    except Exception as e:
        log.exception("github_app: installation verification failed")
        return HTMLResponse(
            f"<h1>GitHub installation verification failed</h1><pre>{html.escape(str(e))}</pre>",
            status_code=500,
        )

    _persist_installation(inst)
    account = (inst.get("account") or {}).get("login", "?")
    selection = inst.get("repository_selection", "?")
    perms = ", ".join(f"{k}: {v}" for k, v in sorted(
        (inst.get("permissions") or {}).items())) or "none listed"
    return render_finish_page(
        ok=True,
        title="GitHub connected — Neo",
        heading="GitHub connected ✓",
        body_html=(
            f"<p>Account: <code>{html.escape(str(account))}</code> "
            f"({html.escape(str(setup_action))})</p>"
            f"<p>Repositories: <code>{html.escape(str(selection))}</code></p>"
            f"<p>What GitHub allows Neo to do: {html.escape(perms)}</p>"
        ),
        slug="github",
        back_href="/app",
    )


def register_router(app) -> None:
    """Include this module's router on the FastAPI app.

    Exposed as a callable (rather than the bare ``router`` symbol) so the
    test_wiring.py parametrized harness can pin the create_app -> module
    edge with its standard spy mechanism.
    """
    app.include_router(router)
