"""Notion API wrapper for Neo.

Drop-in fallback for when the claude.ai Notion connector isn't reachable
from a ``claude --print`` subprocess. Flag-gated like the other identity
loaders in the credentials dir (``neo.core.paths.creds_dir()``):

  - ``notion_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``NotionDisabled``.
  - ``notion_token.json`` — OAuth shape persisted by
    ``neo/web/routes/notion.py``::

        {
          "access_token":   "secret_...",
          "token_type":     "bearer",
          "issued_at":      1717000000,
          "scope":          "...",
          "workspace_id":   "...",
          "workspace_name": "...",
          "bot_id":         "...",
          "refresh_token":  "...",      # optional — public integrations
          "expires_at":     1717003600  #   are long-lived; only set if
        }                               #   the provider returned expires_in

    The legacy static-PAT shape (``api_key`` or ``token``) is still
    accepted for backward compatibility with installations provisioned
    before the OAuth callback existed.

Public surface (unchanged from the static-PAT era):

  - ``search_pages(query, ...)`` → POST /v1/search, paginated results
  - ``get_page(page_id)``        → GET /v1/pages/{id}
  - ``get_block_children(block_id, ...)`` → page body (blocks under a page)
  - ``NotionClient``              → lower-level paginated POST/GET helper

Notion's pagination is cursor-based (``start_cursor`` / ``has_more`` /
``next_cursor``). All endpoints honor ``page_size`` up to 100.
"""
from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

log = logging.getLogger("neo.domain.notion")

from neo.core import turn_api
from neo.core.service_api import ServiceApi, Session, own_address
from neo.core.paths import creds_dir as _neo_creds_dir  # instance layout
from neo.core.paths import creds_dir_at_import as _creds_dir_at_import  # import-time: logs, never raises
CREDS_DIR = _creds_dir_at_import()
# OAuth-canonical path that neo/web/routes/notion.py writes after a
# successful /auth/notion/callback. Preferred when present.
OAUTH_TOKEN_FILE = CREDS_DIR / "notion_oauth_token.json"
# Legacy path from the never-shipped Internal-Integration-Token era.
# Still read as a defensive fallback so any pre-OAuth deployment keeps
# working, and so an ops-level `mv` mid-migration can't brick the wrapper.
SHARED_TOKEN_FILE = CREDS_DIR / "notion_token.json"
# Back-compat alias — older tests + callers reference notion.TOKEN_FILE.
TOKEN_FILE = SHARED_TOKEN_FILE
FLAG_FILE = CREDS_DIR / "notion_enabled.flag"
OAUTH_CLIENT_FILE = CREDS_DIR / "notion_oauth_client.json"


def _resolve_token_file(
    override: Path | None = None, *, user: str | None = None,
    account: str | None = None,
) -> Path:
    """Pick the token file the wrapper should read.

    Resolution order:
      1. explicit ``override`` argument (tests + callers that pin a path),
      2. the REQUESTER's own Notion token, when they have connected one
         (Avery: everyone has their own Notion account),
      3. ``OAUTH_TOKEN_FILE`` if it exists on disk,
      4. ``SHARED_TOKEN_FILE`` (legacy fallback; may also not exist, in
         which case ``NotionConfig.load`` raises ``NotionDisabled``).

    Steps 3-4 are the shared credential and keep today's behaviour for an
    org that has connected nothing per-person.
    """
    if override is not None:
        return override
    shared = OAUTH_TOKEN_FILE if OAUTH_TOKEN_FILE.exists() else SHARED_TOKEN_FILE
    from neo.core.connections import resolve_token_file as _rtf
    return _rtf("notion", user=user, account=account, default=shared) or shared

DEFAULT_BASE_URL = "https://api.notion.com/v1"
DEFAULT_NOTION_VERSION = "2022-06-28"
DEFAULT_TOKEN_ENDPOINT = "https://api.notion.com/v1/oauth/token"
# Refresh this many seconds before stamped expiry so a call never races
# a mid-flight 401 (only relevant when the provider returns expires_in).
EXPIRY_SKEW_SECS = 30


class NotionDisabled(RuntimeError):
    """Raised when ``notion_enabled.flag`` is missing or token absent."""


class NotionAuthError(RuntimeError):
    """Raised on 401/403 from Notion after refresh has been attempted."""


@dataclass
class NotionConfig:
    """Loaded OAuth-or-PAT token config.

    ``access_token`` is the bearer used on every API request. ``refresh_token``
    + ``expires_at`` are populated only when the persisted token came from an
    OAuth flow that returned them; for the typical Notion public-integration
    token (no expiry, no refresh) they stay None and the wrapper behaves
    exactly like the original static-PAT path.
    """

    access_token: str
    base_url: str
    notion_version: str
    refresh_token: str | None = None
    expires_at: int | None = None
    token_path: Path | None = None
    extras: dict[str, Any] = field(default_factory=dict)

    # ``api_key`` kept as a read-only alias of ``access_token`` so any
    # external caller still reading ``cfg.api_key`` keeps working.
    @property
    def api_key(self) -> str:
        return self.access_token

    @classmethod
    def load(
        cls, token_path: Path | None = None, *, user: str | None = None,
        account: str | None = None,
    ) -> "NotionConfig":
        if turn_api.in_turn() and token_path is None:
            got = turn_api.need("notion", account, NotionDisabled)
            return cls(access_token="", base_url=got["base"], notion_version=DEFAULT_NOTION_VERSION,
                       extras={"account": account})
        token_file = _resolve_token_file(token_path, user=user, account=account)
        # The flag always sits beside its token, so a per-user token is
        # gated by that person's own flag and the shared token by the
        # shared one.
        flag = token_file.parent / FLAG_FILE.name
        if not flag.exists():
            raise NotionDisabled(
                f"notion_enabled.flag missing at {flag} — Notion "
                f"access is not authorized. Ask a super admin to create the flag "
                f"from terminal (or finish the /auth/notion/start handshake)."
            )
        if not token_file.exists():
            raise NotionDisabled(
                f"notion_token.json missing at {token_file} — token "
                f"not provisioned. Visit /auth/notion/start in the web app to "
                f"complete the OAuth flow."
            )
        data = json.loads(token_file.read_text())
        # Prefer the OAuth field name; fall back to the legacy PAT fields
        # so installations provisioned before this rewrite keep working.
        access_token = (
            data.get("access_token")
            or data.get("api_key")
            or data.get("token")
            or ""
        )
        if not access_token:
            raise NotionDisabled(
                f"notion_token.json at {token_file} has no access_token / "
                f"api_key field."
            )
        expires_at = data.get("expires_at")
        try:
            expires_at = int(expires_at) if expires_at is not None else None
        except (TypeError, ValueError):
            expires_at = None
        return cls(
            access_token=access_token,
            base_url=own_address(data.get("base_url"), DEFAULT_BASE_URL, "notion.com", NotionDisabled),
            notion_version=data.get("notion_version") or DEFAULT_NOTION_VERSION,
            refresh_token=data.get("refresh_token"),
            expires_at=expires_at,
            token_path=token_file,
            extras={
                k: v for k, v in data.items()
                if k not in {
                    "access_token", "api_key", "token", "base_url",
                    "notion_version", "refresh_token", "expires_at",
                }
            },
        )


# ---- OAuth refresh ----------------------------------------------------------


def _load_oauth_client() -> dict[str, Any] | None:
    """Read the registered OAuth client (client_id + client_secret).

    Returns None when the client config isn't on disk — the wrapper treats
    that as "this install has a long-lived public-integration token; no
    refresh path is available" and surfaces the 401 instead.
    """
    path = Path(
        os.environ.get("NOTION_OAUTH_CLIENT_PATH", str(OAUTH_CLIENT_FILE))
    )
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None


def refresh_token(cfg: NotionConfig) -> bool:
    """Exchange the stored refresh_token for a new access_token.

    Returns True on success (cfg now carries the rotated token), False if
    there's no path forward (no refresh_token, no client config, or the
    provider rejected the refresh). The 401-retry path in NotionClient
    swallows False and surfaces the original 401 as NotionAuthError.
    """
    from neo.domain import app_auth  # noqa: WPS433
    if not cfg.refresh_token:
        return False
    client_cfg = _load_oauth_client()
    if not client_cfg:
        return False
    got = app_auth.renew_stored(cfg.token_path or _resolve_token_file(), cfg.access_token,
                                lambda token: _ask_for_new(client_cfg, token))
    if got is None:
        return False
    cfg.access_token = got["access_token"]
    cfg.refresh_token = got.get("refresh_token") or None
    cfg.expires_at = got.get("expires_at")
    return True


def _ask_for_new(client_cfg: dict[str, Any], token: str) -> dict[str, Any] | None:
    """One renewal request. None when the provider refused or did not answer."""
    auth = base64.b64encode(
        f"{client_cfg.get('client_id','')}:{client_cfg.get('client_secret','')}"
        .encode()
    ).decode()
    body = json.dumps({
        "grant_type": "refresh_token",
        "refresh_token": token,
    }).encode()
    try:
        endpoint = own_address(client_cfg.get("token_endpoint"), DEFAULT_TOKEN_ENDPOINT,
                               "notion.com", NotionDisabled)
    except NotionDisabled as e:
        log.warning("notion_refresh: %s", e)
        return False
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
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body_text = e.read().decode(errors="replace")[:200]
        log.warning(
            "notion_refresh: provider returned %d: %s", e.code, body_text
        )
        return None
    except Exception:
        log.exception("notion_refresh: token exchange failed")
        return None


# ---- HTTP client ------------------------------------------------------------


class NotionClient:
    """Bearer-token HTTP client with cursor pagination + 401 refresh-retry."""

    def __init__(self, cfg: NotionConfig | None = None, timeout: int = 30):
        self.cfg = cfg or NotionConfig.load()
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.cfg.access_token}",
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Notion-Version": self.cfg.notion_version,
        }

    def _maybe_preemptive_refresh(self) -> None:
        """If we're inside the skew window before stamped expiry, refresh
        proactively so the next call doesn't race a 401. No-op when there
        is no ``expires_at`` (Notion public integrations are typically
        long-lived) or no ``refresh_token``."""
        if not self.cfg.expires_at or not self.cfg.refresh_token:
            return
        if self.cfg.expires_at - EXPIRY_SKEW_SECS <= int(time.time()):
            refresh_token(self.cfg)

    def _do_request(
        self, method: str, path: str,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        url = f"{self.cfg.base_url}{path}"
        if query:
            qs = {k: v for k, v in query.items() if v is not None}
            if qs:
                url = f"{url}?{urllib.parse.urlencode(qs)}"
        data = None
        if body is not None:
            data = json.dumps(body).encode()
        req = urllib.request.Request(
            url, data=data, headers=self._headers(), method=method,
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read().decode())

    def _request(
        self, method: str, path: str,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        remote = turn_api.in_turn() and not self.cfg.access_token
        if not remote:
            self._maybe_preemptive_refresh()
        try:
            if remote:      # the service holds the key: a read comes back, a write asks
                return turn_api.fetch("notion", method, path, params=query, json=body,
                                      account=self.cfg.extras.get("account")) or {}
            return self._do_request(method, path, body=body, query=query)
        except urllib.error.HTTPError as e:
            # 401/403 path: try one refresh, then retry. If refresh isn't
            # possible (no refresh_token or no client config), surface the
            # original 401 as NotionAuthError so the caller gets a clear
            # "reauth required" signal rather than a bare HTTPError.
            body_text = e.read().decode()[:500] if e.fp else ""
            if e.code in (401, 403):
                if not remote and refresh_token(self.cfg):
                    return self._do_request(method, path, body=body, query=query)
                raise NotionAuthError(
                    f"Notion {e.code} on {path}: {body_text} — token may "
                    f"be expired and refresh isn't available. Reconnect via "
                    f"/auth/notion/start in the web app."
                )
            raise

    def get(self, path: str, **query: Any) -> dict[str, Any]:
        return self._request("GET", path, query=query)

    def post(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", path, body=body)

    def patch(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._request("PATCH", path, body=body)

    def paginate_post(
        self, path: str, body: dict[str, Any] | None = None,
        *, page_size: int = 100, max_pages: int = 50,
    ) -> Iterator[dict[str, Any]]:
        """POST-with-cursor pagination (used by /search, /databases query).

        Notion responses include ``results``, ``has_more``, ``next_cursor``.
        We pass ``start_cursor`` + ``page_size`` in the body on each call.
        """
        body = dict(body or {})
        body.setdefault("page_size", page_size)
        cursor = None
        pages = 0
        while True:
            pages += 1
            if pages > max_pages:
                raise RuntimeError(
                    f"Notion {path} exceeded {max_pages} pages — bump "
                    f"max_pages explicitly if you really want it all"
                )
            if cursor:
                body["start_cursor"] = cursor
            else:
                body.pop("start_cursor", None)
            resp = self.post(path, body)
            for item in resp.get("results") or []:
                yield item
            if not resp.get("has_more"):
                return
            cursor = resp.get("next_cursor")
            if not cursor:
                return

    def paginate_get(
        self, path: str, *, page_size: int = 100, max_pages: int = 50,
        **query: Any,
    ) -> Iterator[dict[str, Any]]:
        """GET-with-cursor pagination (used by /blocks/{id}/children)."""
        cursor = None
        pages = 0
        while True:
            pages += 1
            if pages > max_pages:
                raise RuntimeError(
                    f"Notion {path} exceeded {max_pages} pages — bump "
                    f"max_pages explicitly if you really want it all"
                )
            params = dict(query)
            params["page_size"] = page_size
            if cursor:
                params["start_cursor"] = cursor
            resp = self.get(path, **params)
            for item in resp.get("results") or []:
                yield item
            if not resp.get("has_more"):
                return
            cursor = resp.get("next_cursor")
            if not cursor:
                return


# ---- What the service needs to know (neo/domain/app_sends.py) -----------------


def _open(person: str, account: str | None) -> Session:
    client = NotionClient(NotionConfig.load(user=person, account=account))
    client._maybe_preemptive_refresh()
    cfg = client.cfg
    return Session("Notion", cfg.base_url, client._headers(), (cfg.access_token, cfg.refresh_token or ""))


def _renew(person: str, account: str | None) -> bool:
    from neo.domain import app_auth  # noqa: WPS433
    cfg = NotionConfig.load(user=person, account=account)
    return app_auth.renewed_moments_ago(cfg.token_path) or refresh_token(cfg)


def _only_reads(method: str, path: str, body: Any) -> bool:
    return method in ("GET", "HEAD") or (method == "POST" and re.fullmatch(
        r"/search|/(databases|data_sources)/[^/%?#;]+/query", path) is not None)


def _title(got: dict[str, Any]) -> str:
    parts = got.get("title") or next((p.get("title") for p in (got.get("properties") or {}).values()
                                      if isinstance(p, dict) and p.get("type") == "title"), None) or []
    return "".join(str(t.get("plain_text") or "") for t in parts if isinstance(t, dict))


def _describe(get, method: str, path: str, body: Any) -> list[tuple[str, str]]:
    ids: list[tuple[str, str]] = []
    m = re.match(r"/(pages|databases|blocks)/([^/]+)", path)
    if m:
        ids.append((m[1], m[2]))
    parent = (body or {}).get("parent") if isinstance(body, dict) else None
    for key, kind in (("page_id", "pages"), ("database_id", "databases"), ("block_id", "blocks")):
        if isinstance(parent, dict) and parent.get(key):
            ids.append((kind, str(parent[key])))
    out: list[tuple[str, str]] = []
    for kind, one in ids:
        if not re.fullmatch(r"[0-9a-fA-F-]{8,40}", one):
            continue
        got = get(f"/{kind}/{one}") or (get(f"/pages/{one}") if kind == "blocks" else {})
        name = _title(got) or str((got.get("child_page") or {}).get("title") or "")
        up = (got.get("parent") or {}).get("page_id")
        if not name and up:
            name = f"a {got.get('type') or 'block'} on " + (_title(get(f"/pages/{up}")) or "a page")
        out += [("Page or database", name), ("Link", str(got.get("url") or ""))]
    return out


SERVICE_API = ServiceApi(open=_open, only_reads=_only_reads, renew=_renew, describe=_describe)


# ---- Convenience: high-level helpers ----------------------------------------


def search_pages(
    query: str,
    *,
    object_type: str | None = "page",
    sort_direction: str = "descending",
    sort_timestamp: str = "last_edited_time",
    page_size: int = 100,
    max_pages: int = 20,
    client: NotionClient | None = None,
) -> list[dict[str, Any]]:
    """Search workspace for pages (or databases) matching ``query``.

    ``object_type``:
      - ``"page"``     → only pages (default)
      - ``"database"`` → only databases
      - ``None``       → both

    Notion's /search is workspace-scoped and full-text by title; for
    body-text search you must pull blocks per-page (use
    :func:`get_block_children`).
    """
    c = client or NotionClient()
    body: dict[str, Any] = {
        "query": query,
        "sort": {
            "direction": sort_direction,
            "timestamp": sort_timestamp,
        },
    }
    if object_type:
        body["filter"] = {"property": "object", "value": object_type}
    return list(c.paginate_post(
        "/search", body, page_size=page_size, max_pages=max_pages,
    ))


def get_page(
    page_id: str,
    *,
    client: NotionClient | None = None,
) -> dict[str, Any]:
    """Single-page fetch via ``GET /pages/{id}``. Returns properties +
    metadata; for body content use :func:`get_block_children`."""
    c = client or NotionClient()
    pid = page_id.replace("-", "")
    return c.get(f"/pages/{pid}")


def get_block_children(
    block_id: str,
    *,
    page_size: int = 100,
    max_pages: int = 50,
    client: NotionClient | None = None,
) -> list[dict[str, Any]]:
    """Fetch all child blocks under a page or block.

    Notion stores page body as a tree of blocks; the top-level page id is
    valid as a block id. This returns the immediate children — recurse if
    you need the full tree.
    """
    c = client or NotionClient()
    bid = block_id.replace("-", "")
    return list(c.paginate_get(
        f"/blocks/{bid}/children",
        page_size=page_size,
        max_pages=max_pages,
    ))


# ---- Write helpers (append / update / archive) ------------------------------
#
# The read surface above is what most tasks need. These add the ability to
# UPDATE a page — required so Neo can maintain living docs (e.g. an
# org's app catalog page) rather than only read them. All three go
# through the same 401-refresh client. Writes require
# the Notion integration to have the "Insert content" / "Update content"
# capabilities AND to be shared on the target page; a 403 surfaces as
# NotionAuthError telling the caller to reconnect with write scope.


def _rich_text(text: str) -> list[dict[str, Any]]:
    """One plain rich-text run. Notion caps a single run at 2000 chars."""
    return [{"type": "text", "text": {"content": text[:2000]}}]


def append_blocks(
    parent_id: str,
    blocks: list[dict[str, Any]],
    *,
    client: NotionClient | None = None,
) -> dict[str, Any]:
    """Append child blocks to a page (or block) via
    ``PATCH /blocks/{id}/children``. ``blocks`` are full Notion block objects.
    Returns the API response (its ``results`` hold the created blocks + ids)."""
    c = client or NotionClient()
    bid = parent_id.replace("-", "")
    return c.patch(f"/blocks/{bid}/children", {"children": blocks})


def archive_block(
    block_id: str,
    *,
    archived: bool = True,
    client: NotionClient | None = None,
) -> dict[str, Any]:
    """Archive (soft-delete) or restore a block via ``PATCH /blocks/{id}``.
    Archiving is how you reversibly "remove" an entry — it drops out of the
    page but is recoverable from Notion's trash."""
    c = client or NotionClient()
    bid = block_id.replace("-", "")
    return c.patch(f"/blocks/{bid}", {"archived": archived})


def make_toggle(
    title: str,
    *,
    child_lines: list[str] | None = None,
) -> dict[str, Any]:
    """Build a toggle block object: ``title`` is the collapsed heading line;
    each ``child_lines`` entry becomes a paragraph inside the toggle. Mirrors
    the shape of the existing app-catalog entries (toggle titled
    "App - vendor contact", body paragraphs listing deployments/notes)."""
    toggle: dict[str, Any] = {
        "object": "block",
        "type": "toggle",
        "toggle": {"rich_text": _rich_text(title)},
    }
    if child_lines:
        toggle["toggle"]["children"] = [
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": _rich_text(line)},
            }
            for line in child_lines
        ]
    return toggle


def add_app_entry(
    page_id: str,
    title: str,
    *,
    child_lines: list[str] | None = None,
    client: NotionClient | None = None,
) -> dict[str, Any]:
    """Append one app to a catalog page as a toggle in the existing format.

    Example::

        add_app_entry(CATALOG_PAGE_ID,
                      "Example Chat - alex@example.com (Alex Example)",
                      child_lines=["New partner - announced Jul 2026"])
    """
    return append_blocks(
        page_id, [make_toggle(title, child_lines=child_lines)], client=client,
    )


# ---- CLI smoke test ---------------------------------------------------------


def _main() -> int:
    """python3 -m neo.domain.notion → verifies token + lists 3 pages."""
    cfg = NotionConfig.load()
    c = NotionClient(cfg)
    pages = search_pages("", client=c, max_pages=1)
    print(f"OK: search returned {len(pages)} page(s) on first page")
    for p in pages[:3]:
        title = ""
        props = p.get("properties") or {}
        # Notion page title can be under a property whose type is "title".
        for v in props.values():
            if isinstance(v, dict) and v.get("type") == "title":
                rich = v.get("title") or []
                title = "".join(
                    (r.get("plain_text") or "") for r in rich
                )
                break
        print(f"  - id={p.get('id')} title={title!r}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
