"""Dynamic OAuth client registration — RFC 9728 → RFC 8414 → RFC 7591.

WHY THIS IS PLATFORM AND NOT AN APP (owner decision): apps are never
platform code. Only app-agnostic features and capabilities belong here.

Every OAuth integration Neo ships carries the same hidden assumption: that a
human once went to the provider's developer console, hand-registered a client,
and copied the id/secret onto this box. That assumption is what makes an OAuth
app need CODE — and therefore a commit, and therefore a place in the shipped
registry. It also breaks: one provider retired its console and
moved to OAuth 2.1, our client stopped being honoured, and pressing
Reconnect could never help because consent re-ran against a dead client.

RFC 7591 removes the assumption. A client can be minted at connect time by an
unauthenticated POST, which means an OAuth integration no longer needs a
console visit, a pre-provisioned secret, or per-provider glue to obtain one.
That is the primitive a runtime app RECORD needs in order to describe an OAuth
app as data: a record cannot carry a client id someone typed into a vendor
console, but it can carry a metadata URL and register itself.

So this module knows about the RFCs and nothing else. No provider name, no
hostname, no deployment identity. Callers pass their own metadata URL and
their own defaults.

The three specs, in the order they chain:
  * RFC 9728 — the protected resource advertises its authorization server(s).
  * RFC 8414 — the authorization server advertises authorize / token /
    registration endpoints.
  * RFC 7591 — POST client metadata to the registration endpoint, get a
    client_id (and usually a client_secret) back.
"""
from __future__ import annotations

import json
import logging
import os
from neo.core.config import env_get
from neo.core import net_reach
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("oauth_dcr")

# What to call ourselves in the provider's "authorized apps" list. A
# DEPLOYMENT property, never a product one: this used to read "Neo (Acme)"
# inside shipped platform code, so every deployment of this codebase announced
# itself as that org. Read it from the environment, and fall back to the
# product name rather than to anybody's company.
CLIENT_NAME_ENV = "NEO_OAUTH_CLIENT_NAME"
DEFAULT_CLIENT_NAME = "Neo"


class DcrError(RuntimeError):
    """Dynamic client registration failed — network, or the authorization
    server rejected our metadata. Named so a caller can fall back to a manual
    setup wizard instead of silently continuing with a client that was never
    created."""


@dataclass(frozen=True)
class Defaults:
    """Known-good endpoints for one provider, used when discovery is
    unavailable. Discovery is an optimisation for the day a provider moves a
    URL — it must never become a new hard dependency for reconnecting, so
    every discovered value has one of these behind it."""

    authorization_endpoint: str
    token_endpoint: str
    registration_endpoint: str
    audience: str = ""
    scope: str = ""
    # Scopes to ask for, filtered against scopes_supported when the server
    # publishes it. Defaults to splitting `scope`.
    wanted_scopes: tuple[str, ...] = field(default=())

    def as_endpoints(self) -> dict:
        return {
            "authorization_endpoint": self.authorization_endpoint,
            "token_endpoint": self.token_endpoint,
            "registration_endpoint": self.registration_endpoint,
            "audience": self.audience,
            "scope": self.scope,
        }


def client_name() -> str:
    """This deployment's name as the provider should display it."""
    return (env_get(CLIENT_NAME_ENV) or "").strip() or DEFAULT_CLIENT_NAME


def _http_get_json(url: str, timeout: int = 20) -> dict:
    """GET + parse JSON. A tiny seam so discovery is monkeypatchable."""
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    with net_reach.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode())


def _http_post_json(url: str, json_body: dict) -> tuple[int, str]:
    """POST JSON, returning (status, text) without raising on 4xx/5xx."""
    req = urllib.request.Request(
        url,
        data=json.dumps(json_body).encode(),
        headers={"Content-Type": "application/json",
                 "Accept": "application/json"},
        method="POST",
    )
    try:
        with net_reach.urlopen(req, timeout=30) as resp:
            return resp.getcode(), resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")


def discover_endpoints(
    resource_metadata_url: str,
    defaults: Defaults,
    *,
    http_get=None,
) -> dict:
    """Resolve a provider's OAuth endpoints from its published metadata.

    ANY failure degrades to ``defaults`` rather than raising. A metadata blip
    must not make reconnecting impossible."""
    get = http_get or _http_get_json
    endpoints = defaults.as_endpoints()
    wanted = list(defaults.wanted_scopes) or defaults.scope.split()
    try:
        resource = get(resource_metadata_url) or {}
        servers = resource.get("authorization_servers") or []
        if resource.get("resource"):
            endpoints["audience"] = resource["resource"]
        if not servers:
            return endpoints
        issuer = str(servers[0]).rstrip("/")
        meta = get(f"{issuer}/.well-known/oauth-authorization-server") or {}
        for key in ("authorization_endpoint", "token_endpoint",
                    "registration_endpoint"):
            if meta.get(key):
                endpoints[key] = meta[key]
        # Keep only scopes the server actually advertises, so registration
        # can't be rejected for asking for one that was retired.
        supported = set(meta.get("scopes_supported") or [])
        if supported and wanted:
            keep = [s for s in wanted if s in supported]
            if keep:
                endpoints["scope"] = " ".join(keep)
    except Exception:  # noqa: BLE001 — degrade to defaults, never block reconnect
        log.warning("oauth_dcr: endpoint discovery failed for %s, using defaults",
                    resource_metadata_url, exc_info=True)
    return endpoints


def register_client(
    redirect_uri: str,
    endpoints: dict,
    *,
    name: str | None = None,
    grant_types: tuple[str, ...] = ("authorization_code", "refresh_token"),
    auth_method: str = "client_secret_basic",
    http_post=None,
) -> dict:
    """Register a fresh OAuth client (RFC 7591) and return its config dict.

    Registration is an unauthenticated POST, so Neo performs it itself and
    the minted client_secret goes straight to disk — it never passes through a
    chat surface, a log line, or a human's clipboard.

    Raises ``DcrError`` on anything that is not a created client."""
    body = {
        "client_name": name or client_name(),
        "redirect_uris": [redirect_uri],
        "grant_types": list(grant_types),
        "response_types": ["code"],
        "token_endpoint_auth_method": auth_method,
        "scope": endpoints.get("scope", ""),
    }
    post = http_post or _http_post_json
    reg_url = endpoints.get("registration_endpoint") or ""
    if not reg_url:
        raise DcrError(
            "no registration_endpoint: this provider does not advertise RFC "
            "7591 dynamic client registration, so its client must be created "
            "in the provider's own console.")
    try:
        status, text = post(reg_url, body)
    except Exception as e:  # noqa: BLE001 — network/DNS
        raise DcrError(
            f"client registration failed to reach {reg_url}: {e}") from e
    if status not in (200, 201):
        raise DcrError(
            f"client registration returned HTTP {status}: {text[:300]}")
    try:
        reg = json.loads(text)
    except json.JSONDecodeError as e:
        raise DcrError(
            f"client registration returned non-JSON: {text[:200]}") from e
    if not reg.get("client_id"):
        raise DcrError(
            f"client registration returned no client_id: {text[:200]}")
    audience = reg.get("audience") or endpoints.get("audience", "")
    if isinstance(audience, list):
        audience = audience[0] if audience else endpoints.get("audience", "")
    cfg = {
        "client_id": reg["client_id"],
        "client_secret": reg.get("client_secret", ""),
        "redirect_uri": redirect_uri,
        "scope": reg.get("scope") or endpoints.get("scope", ""),
        "audience": audience,
        "authorization_endpoint": endpoints.get("authorization_endpoint", ""),
        "token_endpoint": endpoints.get("token_endpoint", ""),
        "registration_endpoint": reg_url,
        # The marker that says "this came from DCR, not a retired console".
        # A start route re-registers any config WITHOUT it exactly once,
        # which is what self-heals a legacy hand-registered client.
        "registered_via": "dcr",
        "registered_at": int(time.time()),
    }
    # Registration management credentials, when the AS returns them, so a
    # future cleanup can DELETE the client instead of orphaning it.
    for key in ("registration_access_token", "registration_client_uri"):
        if reg.get(key):
            cfg[key] = reg[key]
    log.info("oauth_dcr: registered a new OAuth client at %s (redirect_uri=%s)",
             reg_url, redirect_uri)
    return cfg


def preserve_perms(path: Path | str, acl_read_user: str | None = None) -> None:
    """Re-assert owner-only perms, plus a read ACL for the service user.

    chmod is authoritative; setfacl is best-effort (an absent binary or a
    caller without the rights must not crash a refresh). A credential file
    nobody can read is how a connection broke once — an
    integration that reports itself connected and is not."""
    p = Path(path)
    try:
        os.chmod(p, 0o640)
    except OSError:
        log.warning("oauth_dcr: chmod failed on %s", p, exc_info=True)
    if acl_read_user and shutil.which("setfacl"):
        try:
            subprocess.run(
                ["setfacl", "-m", f"u:{acl_read_user}:r", str(p)],
                check=False, capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            log.warning("oauth_dcr: setfacl failed on %s", p, exc_info=True)


def write_client_config(
    cfg: dict, path: Path | str, *, acl_read_user: str | None = None
) -> Path:
    """Persist a client config atomically (tmp + os.replace), then re-assert
    perms. A concurrent reader must never observe a half-written file.

    The config being replaced is kept alongside as ``<name>.prev``: a
    re-registration that turns out NOT to be the problem has to be undoable by
    hand, and the secret it carries exists nowhere else once it is overwritten.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        prev = target.with_name(target.name + ".prev")
        try:
            prev.write_text(target.read_text())
            preserve_perms(prev, acl_read_user)
        except OSError:
            log.warning("oauth_dcr: could not keep a .prev of %s", target,
                        exc_info=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(target.parent), prefix=".oauth_client.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            json.dump(cfg, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, target)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass
    preserve_perms(target, acl_read_user)
    return target


def needs_registration(path: Path | str) -> bool:
    """True when the stored client should be replaced by a freshly minted one:
    absent, unreadable, missing a client_id, or a LEGACY console-issued client
    (no ``registered_via: dcr`` marker). The marker is what stops this from
    re-registering on every single Connect."""
    p = Path(path)
    if not p.exists():
        return True
    try:
        cfg = json.loads(p.read_text())
    except (OSError, json.JSONDecodeError):
        return True
    if not cfg.get("client_id"):
        return True
    return cfg.get("registered_via") != "dcr"
