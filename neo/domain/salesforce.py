"""Salesforce API wrapper for Neo.

Owned OAuth connection layer for Salesforce CRM — the flag-gated,
cross-model path Neo reaches for BEFORE the claude.ai MCP (which is
frequently absent in a ``claude --print`` subprocess). Same shape as the
other identity loaders in the credentials dir (``neo.core.paths.creds_dir()``):

  - ``salesforce_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``SalesforceDisabled``.
  - ``salesforce_token.json`` — the OAuth token persisted by the callback at
    ``neo/domain/app_plugins/salesforce/connect.py``::

        {
          "access_token":  "00D...!AQ...",
          "refresh_token": "5Aep...",       # long-lived; used to re-mint
          "instance_url":  "https://acme.my.salesforce.com",
          "token_type":    "Bearer",
          "issued_at":     1717003600,
          "api_version":   "v60.0",         # optional, defaults below
          ...
        }

  - ``salesforce_oauth_client.json`` — ``{"client_id", "client_secret",
    "token_endpoint"?}`` — the connected-app credentials used to refresh.

Salesforce access tokens (session ids) expire per the org's session-timeout
policy and DON'T carry an ``expires_in``, so there's no reliable absolute
expiry to pre-empt. Instead we refresh reactively: a 401 (``INVALID_SESSION_ID``)
triggers one refresh-with-refresh_token, then a single retry. The refresh
response may also hand back a new ``instance_url`` (org migration), and a new
refresh token that soon replaces the old one; both are saved.

Public surface (small, mirrors what Claude reaches for via Bash):

  - ``query(soql)``                → run a SOQL query, auto-follows
    ``nextRecordsUrl`` pagination and returns the flat record list
  - ``get_record(sobject, rec_id, fields=...)`` → single record dict
  - ``search(sosl_or_term)``       → SOSL search across objects
  - ``describe(sobject)``          → object metadata (fields, etc.)
  - ``list_sobjects()``            → available objects on the org
  - ``SalesforceClient``           → lower-level request helper

SOQL/SOSL are what Salesforce exposes for reads; there is no ClickUp-style
convenience filter API, so the small helpers below build the common queries
(recent Opportunities, a Contact/Account by name) as SOQL strings.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger("neo.salesforce")

from neo.core import net_reach, turn_api
from neo.core.service_api import ServiceApi, Session
from neo.core.paths import creds_dir as _neo_creds_dir  # instance layout
from neo.core.paths import creds_dir_at_import as _creds_dir_at_import  # import-time: logs, never raises
CREDS_DIR = _creds_dir_at_import()
TOKEN_FILE = CREDS_DIR / "salesforce_token.json"
FLAG_FILE = CREDS_DIR / "salesforce_enabled.flag"
OAUTH_CLIENT_FILE = CREDS_DIR / "salesforce_oauth_client.json"

DEFAULT_API_VERSION = "v60.0"
DEFAULT_LOGIN_BASE = "https://login.salesforce.com"   # as neo/domain/app_plugins/salesforce/connect.py


class SalesforceDisabled(RuntimeError):
    """Raised when ``salesforce_enabled.flag`` is missing or token absent."""


class SalesforceAuthError(RuntimeError):
    """Raised on 401/403 from Salesforce after a refresh has been attempted."""


def _token_file() -> Path:
    return Path(os.environ.get("SALESFORCE_TOKEN_PATH", str(TOKEN_FILE)))


def _flag_file() -> Path:
    return Path(os.environ.get("SALESFORCE_FLAG_PATH", str(FLAG_FILE)))


def _resolve_user_token(
    user: str | None, account: str | None,
) -> tuple[Path, Path]:
    """(token, flag) for the person this turn acts for.

    Salesforce is "totally individualized" — a CRM seat is
    a person's own login, and a deal touched as the wrong user is wrong data.
    Returns their own token when they have connected one, the shared token
    otherwise. The SALESFORCE_TOKEN_PATH env override still wins outright so
    tests and pinned callers are unaffected.
    """
    pinned = os.environ.get("SALESFORCE_TOKEN_PATH")
    if pinned:
        return Path(pinned), _flag_file()
    from neo.core.connections import resolve_token_file
    tok = resolve_token_file(
        "salesforce", user=user, account=account, default=_token_file(),
    ) or _token_file()
    if tok == _token_file():
        return tok, _flag_file()
    return tok, tok.parent / FLAG_FILE.name


def _oauth_client_file() -> Path:
    return Path(
        os.environ.get("SALESFORCE_OAUTH_CLIENT_PATH", str(OAUTH_CLIENT_FILE))
    )


@dataclass
class SalesforceConfig:
    access_token: str
    instance_url: str
    refresh_token: str | None = None
    api_version: str = DEFAULT_API_VERSION
    token_path: Path | None = None
    account: str | None = None      # only in a turn, where access_token is ""

    @classmethod
    def load(
        cls, *, user: str | None = None, account: str | None = None,
    ) -> "SalesforceConfig":
        if turn_api.in_turn():
            got = turn_api.need("salesforce", account, SalesforceDisabled)
            return cls("", got["base"], api_version=got["facts"]["api_version"], account=account)
        tok_path, flag = _resolve_user_token(user, account)
        if not flag.exists():
            raise SalesforceDisabled(
                f"salesforce_enabled.flag missing at {flag} — Salesforce "
                f"access is not authorized. Connect Salesforce from the "
                f"Integrations page (or ask a super admin to create the flag)."
            )
        if not tok_path.exists():
            raise SalesforceDisabled(
                f"salesforce_token.json missing at {tok_path} — token not "
                f"provisioned. Connect Salesforce at /auth/salesforce/start."
            )
        data = json.loads(tok_path.read_text())
        access_token = data.get("access_token") or ""
        instance_url = (data.get("instance_url") or "").rstrip("/")
        if not access_token:
            raise SalesforceDisabled(
                f"salesforce_token.json at {tok_path} has no access_token."
            )
        if not instance_url:
            raise SalesforceDisabled(
                f"salesforce_token.json at {tok_path} has no instance_url — "
                f"reconnect Salesforce so the callback records it."
            )
        api_version = data.get("api_version") or DEFAULT_API_VERSION
        return cls(
            access_token=access_token,
            instance_url=instance_url,
            refresh_token=data.get("refresh_token") or None,
            api_version=api_version,
            token_path=tok_path,
        )


# ---- OAuth refresh ----------------------------------------------------------


def _load_oauth_client() -> dict[str, Any] | None:
    """Read the connected-app client (client_id + client_secret).

    Returns None when the config isn't on disk — the wrapper then surfaces
    the 401 rather than attempting a refresh it can't complete.
    """
    path = _oauth_client_file()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def refresh_token(cfg: SalesforceConfig) -> bool:
    """Exchange the stored refresh_token for a fresh access_token.

    Returns True on success (cfg now carries the new token), False when
    there's no path forward (no refresh_token, no client config, or the
    provider rejected the refresh). The 401-retry path swallows False and
    surfaces the original 401 as SalesforceAuthError.
    """
    from neo.domain import app_auth  # noqa: WPS433
    if not cfg.refresh_token:
        return False
    client_cfg = _load_oauth_client()
    if not client_cfg:
        return False
    got = app_auth.renew_stored(cfg.token_path or _token_file(), cfg.access_token,
                                lambda token: _ask_for_new(client_cfg, token))
    if got is None:
        return False
    cfg.access_token = got["access_token"]
    cfg.refresh_token = got.get("refresh_token") or None
    cfg.instance_url = (got.get("instance_url") or cfg.instance_url).rstrip("/")
    return True


def _ask_for_new(client_cfg: dict[str, Any], token: str) -> dict[str, Any] | None:
    """One renewal request. None when the provider refused or did not answer."""
    body = urllib.parse.urlencode({
        "grant_type": "refresh_token",
        "refresh_token": token,
        "client_id": client_cfg.get("client_id", ""),
        "client_secret": client_cfg.get("client_secret", ""),
    }).encode()
    endpoint = client_cfg.get("token_endpoint") or (
        f"{(client_cfg.get('login_base') or DEFAULT_LOGIN_BASE).rstrip('/')}/services/oauth2/token")
    req = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with net_reach.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body_text = e.read().decode(errors="replace")[:200]
        log.warning("salesforce_refresh: provider returned %d: %s", e.code, body_text)
        return None
    except Exception:  # noqa: BLE001
        log.exception("salesforce_refresh: token exchange failed")
        return None


# ---- HTTP client ------------------------------------------------------------


class SalesforceClient:
    """Bearer-token HTTP client with 401 refresh-retry.

    All reads go through the REST Data API at
    ``{instance_url}/services/data/{api_version}/...``. A 401 (expired
    session) triggers one refresh + retry.
    """

    def __init__(self, cfg: SalesforceConfig | None = None, timeout: int = 30,
                 *, user: str | None = None, account: str | None = None):
        self.cfg = cfg or SalesforceConfig.load(user=user, account=account)
        self.timeout = timeout

    @property
    def api_base(self) -> str:
        return f"{self.cfg.instance_url}/services/data/{self.cfg.api_version}"

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.cfg.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _do_get(self, url: str) -> dict[str, Any]:
        req = urllib.request.Request(url, headers=self._headers(), method="GET")
        with net_reach.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode())

    def get_absolute(self, url: str) -> dict[str, Any]:
        """GET an absolute Salesforce URL (e.g. a ``nextRecordsUrl`` path
        or a full instance URL) with a single refresh-retry on 401/403."""
        if url.startswith("/"):
            url = f"{self.cfg.instance_url}{url}"
        if not url.startswith(self.cfg.instance_url + "/"):
            raise SalesforceAuthError("that address is not this Salesforce org")
        remote = turn_api.in_turn() and not self.cfg.access_token
        try:
            if remote:
                return turn_api.fetch("salesforce", "GET", url[len(self.cfg.instance_url):],
                                      account=self.cfg.account) or {}
            return self._do_get(url)
        except urllib.error.HTTPError as e:
            body_text = e.read().decode(errors="replace")[:500] if e.fp else ""
            if e.code in (401, 403):
                if not remote and refresh_token(self.cfg):
                    try:
                        return self._do_get(url)
                    except urllib.error.HTTPError as again:
                        # A result shared by another process can have ended too.
                        if again.code != 401:
                            raise
                        if refresh_token(self.cfg):
                            return self._do_get(url)
                raise SalesforceAuthError(
                    f"Salesforce {e.code} on {url}: {body_text} — session "
                    f"expired and refresh failed; reconnect Salesforce."
                )
            raise

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        """GET ``{api_base}{path}?<params>`` (path is relative to the data API)."""
        url = f"{self.api_base}{path}"
        qs = urllib.parse.urlencode(
            {k: v for k, v in params.items() if v is not None}
        )
        if qs:
            url = f"{url}?{qs}"
        return self.get_absolute(url)


# ---- What the service needs to know (neo/domain/app_sends.py) -----------------


def _open(person: str, account: str | None) -> Session:
    cfg = SalesforceConfig.load(user=person, account=account)
    return Session("Salesforce", cfg.instance_url, SalesforceClient(cfg)._headers(),
                   (cfg.access_token, cfg.refresh_token or ""), {"api_version": cfg.api_version})


def _only_reads(method: str, path: str, body: Any) -> bool:
    # Not every GET: tooling/executeAnonymous and the org's own Apex run code.
    return method == "GET" and re.match(
        r"/services/data/v[\d.]+(/(query|queryAll|search|parameterizedSearch|sobjects|recent|limits)(/|$)|/?$)",
        path) is not None


def _renew(person: str, account: str | None) -> bool:
    from neo.domain import app_auth  # noqa: WPS433
    cfg = SalesforceConfig.load(user=person, account=account)
    return app_auth.renewed_moments_ago(cfg.token_path) or refresh_token(cfg)


SERVICE_API = ServiceApi(open=_open, only_reads=_only_reads, renew=_renew)


# ---- Convenience: reads -----------------------------------------------------


def query(
    soql: str,
    *,
    client: SalesforceClient | None = None,
    max_records: int = 5000,
) -> list[dict[str, Any]]:
    """Run a SOQL query and return the flattened record list.

    Follows ``nextRecordsUrl`` pagination until ``done`` is true or
    ``max_records`` is reached (a safety cap so a runaway query doesn't
    chew the org's API quota). Raises if the cap is hit mid-stream so a
    silently-truncated result never masquerades as complete.
    """
    c = client or SalesforceClient()
    out: list[dict[str, Any]] = []
    data = c.get("/query", q=soql)
    while True:
        out.extend(data.get("records") or [])
        if len(out) > max_records:
            raise RuntimeError(
                f"SOQL query exceeded {max_records} records — narrow the "
                f"query or raise max_records explicitly."
            )
        if data.get("done", True):
            break
        nxt = data.get("nextRecordsUrl")
        if not nxt:
            break
        data = c.get_absolute(nxt)
    return out


def query_iter(
    soql: str,
    *,
    client: SalesforceClient | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield SOQL records across ``nextRecordsUrl`` pages (no cap)."""
    c = client or SalesforceClient()
    data = c.get("/query", q=soql)
    while True:
        for rec in data.get("records") or []:
            yield rec
        if data.get("done", True):
            return
        nxt = data.get("nextRecordsUrl")
        if not nxt:
            return
        data = c.get_absolute(nxt)


def get_record(
    sobject: str,
    rec_id: str,
    *,
    fields: list[str] | None = None,
    client: SalesforceClient | None = None,
) -> dict[str, Any]:
    """Fetch a single record via ``GET /sobjects/{type}/{id}``."""
    c = client or SalesforceClient()
    path = f"/sobjects/{sobject}/{rec_id}"
    params: dict[str, Any] = {}
    if fields:
        params["fields"] = ",".join(fields)
    return c.get(path, **params)


def search(
    query_str: str,
    *,
    client: SalesforceClient | None = None,
) -> list[dict[str, Any]]:
    """SOSL search across objects.

    Accepts either a full SOSL string (starting with ``FIND``) or a bare
    term, which is wrapped as ``FIND {term} IN ALL FIELDS RETURNING ...``.
    Returns the flattened ``searchRecords`` list.
    """
    c = client or SalesforceClient()
    q = query_str.strip()
    if not q.upper().startswith("FIND"):
        safe = q.replace("{", "").replace("}", "")
        q = (
            f"FIND {{{safe}}} IN ALL FIELDS RETURNING "
            f"Account(Id, Name), Contact(Id, Name, Email), "
            f"Opportunity(Id, Name, StageName, Amount), Lead(Id, Name, Company)"
        )
    data = c.get("/search", q=q)
    return data.get("searchRecords") or []


def describe(
    sobject: str,
    *,
    client: SalesforceClient | None = None,
) -> dict[str, Any]:
    """Object metadata via ``GET /sobjects/{type}/describe``."""
    c = client or SalesforceClient()
    return c.get(f"/sobjects/{sobject}/describe")


def list_sobjects(
    *,
    client: SalesforceClient | None = None,
) -> list[dict[str, Any]]:
    """List the org's available objects via ``GET /sobjects``."""
    c = client or SalesforceClient()
    return c.get("/sobjects").get("sobjects") or []


def _soql_escape(value: str) -> str:
    """Escape a value for safe inclusion in a SOQL string literal."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def recent_opportunities(
    *,
    limit: int = 20,
    client: SalesforceClient | None = None,
) -> list[dict[str, Any]]:
    """Most recently modified Opportunities — the common pipeline read."""
    soql = (
        "SELECT Id, Name, StageName, Amount, CloseDate, Probability, "
        "Account.Name, Owner.Name, LastModifiedDate "
        "FROM Opportunity ORDER BY LastModifiedDate DESC "
        f"LIMIT {int(limit)}"
    )
    return query(soql, client=client)


def find_contact(
    name_or_email: str,
    *,
    limit: int = 10,
    client: SalesforceClient | None = None,
) -> list[dict[str, Any]]:
    """Find Contacts by name or email substring via SOQL LIKE."""
    needle = _soql_escape(name_or_email)
    soql = (
        "SELECT Id, Name, Email, Phone, Title, Account.Name FROM Contact "
        f"WHERE Name LIKE '%{needle}%' OR Email LIKE '%{needle}%' "
        f"ORDER BY LastModifiedDate DESC LIMIT {int(limit)}"
    )
    return query(soql, client=client)


# ---- CLI smoke test ---------------------------------------------------------


def _main() -> int:
    """python3 -m neo.domain.salesforce → verify token + print org limits."""
    cfg = SalesforceConfig.load()
    c = SalesforceClient(cfg)
    who = c.get("/")  # data API version index (cheap, auth-checking call)
    print(f"OK: connected to {cfg.instance_url} (api {cfg.api_version})")
    print(f"  data API resources: {len(who)} endpoints")
    opps = recent_opportunities(limit=3, client=c)
    print(f"  recent opportunities: {len(opps)}")
    for o in opps:
        print(
            f"    {o.get('Name')!r} — {o.get('StageName')} "
            f"${o.get('Amount')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
