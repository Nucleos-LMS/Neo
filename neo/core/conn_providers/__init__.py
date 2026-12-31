"""Connection providers: one plug-in object per identity/data provider.

WHY. Microsoft, Google and Slack facts were
spread across slug branches (``slug.startswith("google_")``), env reads
(``GOOGLE_CLIENT_ID``, ``MICROSOFT_TENANT_ID``) and fixed scope strings, so an
org could only bring its own OAuth app by editing ``.env`` in a terminal. A
``Provider`` holds the VENDOR facts (endpoints, scopes and what each one means
in plain words, how a refresh is formed). The ORG facts (which OAuth app, which
tenant) come from org settings through :func:`org_app`, falling back to exactly
the sources the install used before, so nothing changes until an admin saves
the setup screen.

A provider holds no org data. Adding one is a module here plus a line in
``_BUILTIN``.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

# ---------------------------------------------------------------------------
# Types
# ---------------------------------------------------------------------------

GROUP_ORDER = ("identity", "mail", "calendar", "contacts", "files", "chat",
               "people", "admin", "other")


@dataclass(frozen=True)
class Scope:
    """One permission a provider can grant, with its plain-language meaning.

    ``sentence`` is shown to a member on the connect sheet, so it never uses
    vendor words (scope, token, tenant, API). ``sensitive`` marks org-wide or
    admin power: it always gets its own line and is never folded away.
    """
    id: str
    sentence: str
    group: str = "other"
    writes: bool = False
    sensitive: bool = False


@dataclass(frozen=True)
class ConfigField:
    """One value an org admin enters once when setting a provider up."""
    key: str            # org_config key (non-secret) or "secret"
    label: str          # shown on the ADMIN screen (vendor terms allowed)
    secret: bool = False
    required: bool = True
    default: str = ""
    help: str = ""


@dataclass(frozen=True)
class OrgApp:
    """Which OAuth app this org uses for a provider. Never carries the secret."""
    provider: str
    client_id: str
    tenant: str = ""
    has_secret: bool = False
    source: str = "none"  # settings | env | file | none
    extra: dict = field(default_factory=dict)

    @property
    def configured(self) -> bool:
        return bool(self.client_id and self.has_secret)


@dataclass(frozen=True)
class Provider:
    id: str
    display: str
    auth_kind: str                       # oauth2 | api_key | service_account | browser
    authorize_url: str = ""              # may contain {tenant}
    token_url: str = ""                  # may contain {tenant}
    discovery_url: str = ""              # may contain {tenant}
    scopes: tuple[Scope, ...] = ()
    default_scopes: tuple[str, ...] = ()
    slugs: tuple[str, ...] = ()          # integration rows this provider serves
    slug_prefixes: tuple[str, ...] = ()  # e.g. "google_" (secondary identities)
    config_fields: tuple[ConfigField, ...] = ()
    setup_steps: tuple[str, ...] = ()    # admin screen; {redirect_uri} is filled in
    console_url: str = ""
    # app_secrets.SYSTEM_SECRETS name the admin screen writes the secret to
    secret_name: str = ""
    # True when this provider's connect flow has ALWAYS read its creds-dir
    # client file (Slack: app_auth reads slack_oauth_client.json), so the
    # file counts toward "is sign-in set up" for it.
    signin_reads_files: bool = False
    # (org_app, token, oauth_client_blob) -> (endpoint, form)
    refresh: Callable[..., tuple[str, dict[str, str]]] | None = None
    # resolve(files=True) -> (OrgApp, secret); see org_app / signin_app
    resolve: Callable[..., tuple[OrgApp, str]] | None = None

    # -- scopes -------------------------------------------------------------
    def scope(self, scope_id: str) -> Scope | None:
        for s in self.scopes:
            if s.id == scope_id:
                return s
        return None

    def describe_access(self, granted: Iterable[str]) -> list[dict[str, Any]]:
        """Granted scope ids -> ordered, de-duplicated plain-language lines.

        Unknown scopes are NEVER dropped: they render as "Other access: <id>"
        so a member always sees everything they are agreeing to.
        """
        seen: set[str] = set()
        known: list[Scope] = []
        unknown: list[str] = []
        for raw in granted or ():
            sid = str(raw or "").strip()
            if not sid or sid in seen:
                continue
            seen.add(sid)
            s = self.scope(sid)
            if s is None:
                unknown.append(sid)
            else:
                known.append(s)
        order = {g: i for i, g in enumerate(GROUP_ORDER)}
        known.sort(key=lambda s: (order.get(s.group, len(order)), s.sensitive))
        lines: list[dict[str, Any]] = []
        said: set[str] = set()
        for s in known:
            if s.sentence in said:
                continue
            said.add(s.sentence)
            lines.append({"sentence": s.sentence, "group": s.group,
                          "writes": s.writes, "sensitive": s.sensitive})
        for sid in unknown:
            lines.append({"sentence": f"Other access: {sid}", "group": "other",
                          "writes": False, "sensitive": True})
        return lines

    def serves(self, slug: str) -> bool:
        slug = str(slug or "")
        return slug in self.slugs or any(slug.startswith(p) for p in self.slug_prefixes)

    def url(self, which: str, tenant: str = "") -> str:
        tmpl = {"authorize": self.authorize_url, "token": self.token_url,
                "discovery": self.discovery_url}[which]
        return tmpl.format(tenant=tenant or "common")


# ---------------------------------------------------------------------------
# Shared helpers for provider modules
# ---------------------------------------------------------------------------

def setting(key: str) -> str:
    """An org_config string, '' when unset/unreadable. Never raises."""
    try:
        from neo.core import org_config  # noqa: WPS433 -- lazy, import-safe
        return str(org_config.get(key) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def system_secret(name: str) -> str:
    try:
        from neo.core import app_secrets  # noqa: WPS433
        return (app_secrets.get(name) or "").strip()
    except Exception:  # noqa: BLE001
        return ""


def creds_file(name: str) -> dict:
    """A JSON file under the instance credentials dir, {} when absent."""
    try:
        from neo.core.paths import creds_dir  # noqa: WPS433
        with open(Path(creds_dir()) / name) as fh:
            data = json.load(fh) or {}
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

_BUILTIN = ("microsoft", "google", "slack")
_cache: dict[str, Provider] = {}


def _load() -> dict[str, Provider]:
    if not _cache:
        import importlib
        for name in _BUILTIN:
            mod = importlib.import_module(f"{__name__}.{name}")
            p: Provider = mod.PROVIDER
            _cache[p.id] = p
    return _cache


def all_providers() -> list[Provider]:
    return list(_load().values())


def get(provider_id: str) -> Provider | None:
    return _load().get(str(provider_id or "").strip().lower())


def for_slug(slug: str) -> Provider | None:
    for p in _load().values():
        if p.serves(slug):
            return p
    return None


def _resolve(provider_id: str, files: bool) -> tuple[OrgApp, str]:
    p = get(provider_id)
    if p is None or p.resolve is None:
        return OrgApp(provider=str(provider_id), client_id=""), ""
    return p.resolve(files=files)


def org_app(provider_id: str) -> OrgApp:
    """Which OAuth app this org has for ``provider_id`` from ANY source,
    including the legacy client files in the creds dir (never the secret).
    For status/admin display. Sign-in and refresh use :func:`signin_app`."""
    return _resolve(provider_id, True)[0]


def org_app_secret(provider_id: str) -> str:
    """The client secret, any source. Token exchange ONLY; never log it."""
    return _resolve(provider_id, True)[1]


def signin_app(provider_id: str) -> OrgApp:
    """The OAuth app sign-in, connect and refresh use: org settings, then the
    env vars the install always read. NOT the legacy client files: sign-in
    never read them, so an env-less box with a stray oauth_client.json must
    not suddenly grow a sign-in button (no behaviour
    change)."""
    return _resolve(provider_id, _signin_files(provider_id))[0]


def _signin_files(provider_id: str) -> bool:
    p = get(provider_id)
    return bool(p and p.signin_reads_files)


def signin_ready(provider_id: str) -> bool:
    """True when members can sign in to ``provider_id`` today: an OAuth app
    with both a client id and a secret, from the sources sign-in reads."""
    try:
        return signin_app(provider_id).configured
    except Exception:  # noqa: BLE001 -- unreadable config = not ready
        return False


def requested_scopes(provider_id: str, override: Iterable[str] | None = None) -> list[str]:
    """What a connect asks for: ``override`` (the caller's live list) when
    given, else the provider's defaults. De-duplicated, order kept."""
    p = get(provider_id)
    src = list(override) if override else list(p.default_scopes if p else ())
    out: list[str] = []
    for s in src:
        s = str(s or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def signin_secret(provider_id: str) -> str:
    """Secret paired with :func:`signin_app`. Token exchange ONLY."""
    return _resolve(provider_id, _signin_files(provider_id))[1]


def refresh_request(slug: str, token: dict, oauth_client_blob: dict | None = None
                    ) -> tuple[str, dict[str, str]] | None:
    """(endpoint, form) to refresh ``token`` for integration ``slug``, or None
    when no provider here owns that slug."""
    p = for_slug(slug)
    if p is None:
        return None
    return provider_refresh(p.id, token, oauth_client_blob)


def provider_refresh(provider_id: str, token: dict, oauth_client_blob: dict | None = None
                     ) -> tuple[str, dict[str, str]] | None:
    """(endpoint, form) from provider ``provider_id`` directly (the registry's
    own google/ms branches call this). Settings, then env; the token's issuing
    client always wins."""
    p = get(provider_id)
    if p is None or p.refresh is None:
        return None
    app, secret = _resolve(p.id, False)
    return p.refresh(app, dict(token or {}), dict(oauth_client_blob or {}), secret)
