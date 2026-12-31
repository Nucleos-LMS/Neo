"""GitHub App token broker for Neo.

Replaces the old fine-grained PAT in the gh CLI's ``hosts.yml`` with
GitHub App installation tokens (read-only, org-scoped, 1-hour lifetime,
nothing to rotate manually). The app (e.g. "Acme Neo", slug ``acme-neo``)
is owned by the org's GitHub organization; users connect it click-through via
``neo/web/routes/github.py`` (/auth/github/start).

Flag-gated like the other identity loaders in
the credentials dir (``neo.core.paths.creds_dir()``):

  - ``github_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``GithubDisabled``.
  - ``github_app_client.json`` — app identity (written once at setup)::

        {
          "app_id": "123456",
          "client_id": "Iv1.example",
          "app_slug": "acme-neo",
          "private_key_path": "<absolute path to the app private key .pem>"
        }

  - ``github_app_installation.json`` — persisted by the web app's callback
    after the user installs the app (installation_id, account, repo
    selection).
  - ``github_installation_token.json`` — short-lived token cache. Neo
    runner subprocesses are short-lived, so the cache lives on disk
    (0640 + a read ACL for the turn account) rather than only in process memory.

Public surface:

  - ``get_token()`` → str — a currently-valid installation token,
    minting a fresh one via the app JWT when the cached one has <5 min
    left.
  - ``installation_info()`` → dict — account / repo-selection metadata.
  - ``git_remote_url(owner_repo)`` → an authenticated https clone URL.

Usage from a runner::

    from neo.domain.github_app import get_token
    token = get_token()
    # API:  Authorization: Bearer <token>
    # git:  https://x-access-token:<token>@github.com/<org>/repo.git
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any

log = logging.getLogger("neo.domain.github_app")

from neo.core import turn_api
from neo.core.service_api import ServiceApi, Session
from neo.core import paths as _neo_paths  # instance layout

# Resolved LAZILY: creds_dir() now raises when it cannot read
# where credentials live, and a raise at import would take down every service
# that imports this module. CREDS_DIR / CLIENT_FILE / ... stay importable as
# attributes (module __getattr__), and a test's monkeypatch.setattr wins.
_FILES = {
    "CLIENT_FILE": "github_app_client.json",
    "INSTALLATION_FILE": "github_app_installation.json",
    "TOKEN_CACHE_FILE": "github_installation_token.json",
    "FLAG_FILE": "github_enabled.flag",
}


def _const(name: str) -> Path:
    """A path constant: a patched module global wins, else resolved now."""
    g = globals()
    if name in g:
        return g[name]
    if name == "CREDS_DIR":
        return _neo_paths.creds_dir()
    return _neo_paths.creds_dir() / _FILES[name]


def __getattr__(name: str):  # PEP 562
    if name == "CREDS_DIR" or name in _FILES:
        return _const(name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


API_BASE = "https://api.github.com"
from neo.core.vault_acl import TURN_ACCOUNT as ACL_READ_USER  # once the legacy turn account, now deleted

# Re-mint when fewer than this many seconds remain on the cached token.
_TOKEN_SLACK_SEC = 300


class GithubDisabled(RuntimeError):
    """Raised when the github_enabled.flag is absent or config is missing."""


def _client_path() -> Path:
    return Path(os.environ.get("GITHUB_APP_CLIENT_PATH", str(_const("CLIENT_FILE"))))


def _installation_path() -> Path:
    return Path(
        os.environ.get("GITHUB_APP_INSTALLATION_PATH", str(_const("INSTALLATION_FILE")))
    )


def _token_cache_path() -> Path:
    return Path(os.environ.get("GITHUB_TOKEN_CACHE_PATH", str(_const("TOKEN_CACHE_FILE"))))


def _flag_path() -> Path:
    return Path(os.environ.get("GITHUB_FLAG_PATH", str(_const("FLAG_FILE"))))


def flag_source() -> tuple[Path, str]:
    """(flag path checked, where that path came from): ``env:GITHUB_FLAG_PATH``,
    ``patched``, or ``creds_dir:<env|org_setting|data>``.
    Raises paths.CredsDirUnresolved when the creds dir cannot be read.
    """
    env = os.environ.get("GITHUB_FLAG_PATH")
    if env:
        return Path(env), "env:GITHUB_FLAG_PATH"
    if "FLAG_FILE" in globals():
        return Path(globals()["FLAG_FILE"]), "patched"
    d, src = _neo_paths.creds_dir_source()
    return d / _FILES["FLAG_FILE"], f"creds_dir:{src}"


def _require_enabled() -> None:
    try:
        flag, src = flag_source()
    except _neo_paths.CredsDirUnresolved as e:
        raise GithubDisabled(
            f"GitHub access off — cannot tell where github_enabled.flag lives: {e}"
        ) from e
    if not flag.exists():
        raise GithubDisabled(
            f"GitHub access off — flag missing at {flag} (path source: {src}). "
            f"Connect via the web app (/auth/github/start) or `touch` the flag."
        )


def load_client_config() -> dict[str, Any]:
    path = _client_path()
    if not path.exists():
        raise GithubDisabled(f"GitHub App client config missing at {path}")
    cfg = json.loads(path.read_text())
    for key in ("client_id", "private_key_path"):
        if not cfg.get(key):
            raise GithubDisabled(f"GitHub App client config missing '{key}'")
    return cfg


def load_installation() -> dict[str, Any]:
    path = _installation_path()
    if not path.exists():
        raise GithubDisabled(
            f"GitHub App not installed yet — {path} missing. "
            f"Connect via the web app (/auth/github/start)."
        )
    inst = json.loads(path.read_text())
    if not inst.get("installation_id"):
        raise GithubDisabled(f"{path} has no installation_id")
    return inst


def mint_app_jwt(cfg: dict[str, Any] | None = None) -> str:
    """Short-lived JWT identifying us as the app (NOT an installation).

    GitHub accepts the Client ID as issuer (preferred over the numeric
    App ID since 2024). 9-minute expiry keeps us safely under the
    10-minute cap even with clock skew (iat is backdated 60s).
    """
    import jwt  # PyJWT — imported lazily so non-GitHub codepaths don't need it

    cfg = cfg or load_client_config()
    key = Path(cfg["private_key_path"]).read_text()
    now = int(time.time())
    return jwt.encode(
        {"iat": now - 60, "exp": now + 540, "iss": cfg["client_id"]},
        key,
        algorithm="RS256",
    )


def _api(path: str, *, auth: str, method: str = "GET", body: dict | None = None) -> dict:
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {auth}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
        method=method,
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode())


def end_installation(inst: dict[str, Any]) -> bool:
    """Uninstall the app at GitHub, so nothing can mint a token any more. True
    when it is gone there, also when it already was."""
    from neo.core import public_http
    number = int(inst["installation_id"])
    status, _ = public_http.request("DELETE", f"{API_BASE}/app/installations/{number}", {
        "Authorization": f"Bearer {mint_app_jwt()}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "Neo",
    }, timeout=10)
    return status in (204, 404)


def _atomic_write_json(out: Path, payload: dict[str, Any]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(out.parent), prefix=f".{out.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(payload, fh, indent=2)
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
        log.warning("github_app: chmod failed on %s", out, exc_info=True)
    # Match the readai_token ACL pattern so turn-account subprocesses can read.
    try:
        subprocess.run(
            ["setfacl", "-m", f"u:{ACL_READ_USER}:r", str(out)],
            check=False, capture_output=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        log.warning("github_app: setfacl failed on %s", out, exc_info=True)


def _read_cached_token() -> dict[str, Any] | None:
    path = _token_cache_path()
    if not path.exists():
        return None
    try:
        cached = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not cached.get("token") or not cached.get("expires_at_epoch"):
        return None
    if cached["expires_at_epoch"] - time.time() < _TOKEN_SLACK_SEC:
        return None
    return cached


def get_token(force: bool = False) -> str:
    """Return a currently-valid installation access token.

    Reads the on-disk cache first (runner subprocesses are short-lived);
    mints a fresh 1-hour token via the app JWT when the cache is absent,
    malformed, or within 5 minutes of expiry.
    """
    if turn_api.in_turn():
        raise GithubDisabled(
            "Neo's task holds no GitHub key. Call the API with "
            "turn_api.call('github', method, path, json=...), push with tools/app_push.py")
    _require_enabled()
    if not force:
        cached = _read_cached_token()
        if cached:
            return cached["token"]

    cfg = load_client_config()
    inst = load_installation()
    app_jwt = mint_app_jwt(cfg)
    resp = _api(
        f"/app/installations/{inst['installation_id']}/access_tokens",
        auth=app_jwt,
        method="POST",
    )
    token = resp["token"]
    # GitHub returns ISO-8601 expires_at; keep both forms for humans + math.
    expires_at = resp.get("expires_at", "")
    expires_epoch = time.time() + 3600
    try:
        from datetime import datetime, timezone

        expires_epoch = datetime.strptime(
            expires_at, "%Y-%m-%dT%H:%M:%SZ"
        ).replace(tzinfo=timezone.utc).timestamp()
    except (ValueError, TypeError):
        pass
    _atomic_write_json(
        _token_cache_path(),
        {
            "token": token,
            "expires_at": expires_at,
            "expires_at_epoch": expires_epoch,
            "installation_id": inst["installation_id"],
            "minted_at": int(time.time()),
        },
    )
    log.info(
        "github_app: minted installation token (installation=%s, expires=%s)",
        inst["installation_id"], expires_at,
    )
    return token


def read(path: str) -> dict:
    """GET with the App's key, or through the service in a turn, which has none."""
    if turn_api.in_turn():
        return turn_api.fetch("github", "GET", path) or {}
    return _api(path, auth=get_token())


def _open(person: str, account: str | None) -> Session:
    token = get_token()
    return Session("GitHub", API_BASE, {
        "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28"}, (token,))


def _describe(get, method: str, path: str, body: Any) -> list[tuple[str, str]]:
    m = re.match(r"(/repos/[^/]+/[^/]+)(/(?:issues|pulls)/\d+)?", path)
    if not m:
        return []
    repo, item = get(m[1]), get(m[1] + m[2]) if m[2] else {}
    seen = {True: "private", False: "PUBLIC, anyone can read it"}.get(repo.get("private"), "")
    return [("Repository", str(repo.get("full_name") or "")), ("Who can see it", seen),
            ("On", str(item.get("title") or "")), ("Link", str(item.get("html_url") or ""))]


def _git(session: Session, repo: str) -> tuple[str, str]:
    basic = base64.b64encode(f"x-access-token:{session.secrets[0]}".encode()).decode()
    return f"https://github.com/{repo}.git", f"Authorization: Basic {basic}"


#: What the service needs to know (neo/domain/app_sends.py).
SERVICE_API = ServiceApi(open=_open, describe=_describe, git=_git)


def installation_info() -> dict[str, Any]:
    """Account + repo-selection metadata for the stored installation."""
    _require_enabled()
    return load_installation()


def git_remote_url(owner_repo: str) -> str:
    """Authenticated https clone/fetch URL for ``owner/repo``."""
    token = get_token()
    return f"https://x-access-token:{token}@github.com/{owner_repo}.git"


def list_repos() -> list[dict[str, Any]]:
    """Repos the installation can see (paginated to 100 — plenty for now)."""
    if turn_api.in_turn():
        turn_api.need("github", None, GithubDisabled)
        got = turn_api.fetch("github", "GET", "/installation/repositories", params={"per_page": 100})
        return (got or {}).get("repositories", [])
    token = get_token()
    resp = _api("/installation/repositories?per_page=100", auth=token)
    return resp.get("repositories", [])
