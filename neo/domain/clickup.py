"""ClickUp API wrapper for Neo.

Drop-in fallback for when the claude.ai ClickUp connector isn't reachable
from a ``claude --print`` subprocess. Flag-gated like the other identity
loaders in the credentials dir (``neo.core.paths.creds_dir()``):

  - ``clickup_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``ClickUpDisabled``.
  - ``clickup_token.json`` — ``{"api_key": "pk_...", "team_id": "9...",
    "base_url": "https://api.clickup.com/api/v2", ...}``. ``team_id`` is
    optional; if absent we resolve the user's first team on demand.

Public surface (small, mirrors what Claude reaches for via Bash):

  - ``list_tasks(assignees=..., updated_after=..., ...)`` → paginated tasks
  - ``get_task(task_id)``                                 → single task dict
  - ``search(query, ...)``                                 → text-search via
    workspace task list with client-side substring match (ClickUp v2 has
    no first-class search endpoint, so we paginate + filter)
  - ``find_member(name_substring)``                       → resolve a name to
    a workspace member id (needed for ``assignees=[id]`` filter)
  - ``ClickUpClient``                                     → lower-level
    paginated GET helper

ClickUp v2 returns ``page`` integer pagination (0-indexed) on
``/team/{team_id}/task`` and friends — last page returns an empty
``tasks`` array. The convenience helpers handle the loop.
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from neo.core import turn_api
from neo.core.service_api import ServiceApi, Session, own_address
from neo.core.paths import creds_dir as _neo_creds_dir  # instance layout
from neo.core.paths import creds_dir_at_import as _creds_dir_at_import  # import-time: logs, never raises
CREDS_DIR = _creds_dir_at_import()
TOKEN_FILE = CREDS_DIR / "clickup_token.json"
FLAG_FILE = CREDS_DIR / "clickup_enabled.flag"


def _resolve(user: str | None, account: str | None) -> tuple[Path, Path]:
    """(token, flag) for the person this turn acts for.

    Everyone on the team has their own ClickUp account (Avery:
    "everyone has accounts"), so the key Neo uses should be theirs. The
    resolver returns their own key when they have connected one and the
    shared key otherwise, which is exactly today's behaviour for an org
    that has connected nothing per-person. The flag always sits beside its
    token, so resolving the token resolves the gate with it.
    """
    from neo.core.connections import resolve_token_file
    tok = resolve_token_file(
        "clickup", user=user, account=account, default=TOKEN_FILE,
    ) or TOKEN_FILE
    return tok, tok.parent / FLAG_FILE.name


class ClickUpDisabled(RuntimeError):
    """Raised when ``clickup_enabled.flag`` is missing or token absent."""


class ClickUpAuthError(RuntimeError):
    """Raised on 401/403 from ClickUp."""


@dataclass
class ClickUpConfig:
    api_key: str
    base_url: str
    team_id: str | None = None
    account: str | None = None      # only in a turn, where api_key is ""

    @classmethod
    def load(
        cls, *, user: str | None = None, account: str | None = None,
    ) -> "ClickUpConfig":
        if turn_api.in_turn():
            got = turn_api.need("clickup", account, ClickUpDisabled)
            return cls("", got["base"], (got.get("facts") or {}).get("team_id"), account)
        token_file, flag_file = _resolve(user, account)
        if not flag_file.exists():
            raise ClickUpDisabled(
                f"clickup_enabled.flag missing at {flag_file} — ClickUp "
                f"access is not authorized. Connect ClickUp on the "
                f"integrations page to use your own key."
            )
        if not token_file.exists():
            raise ClickUpDisabled(
                f"clickup_token.json missing at {token_file} — token "
                f"not provisioned."
            )
        data = json.loads(token_file.read_text())
        api_key = data.get("api_key") or data.get("token") or ""
        if not api_key:
            raise ClickUpDisabled(
                f"clickup_token.json at {token_file} has no api_key field."
            )
        base_url = own_address(data.get("base_url"), "https://api.clickup.com/api/v2",
                               "clickup.com", ClickUpDisabled)
        team_id = data.get("team_id") or None
        return cls(
            api_key=api_key,
            base_url=base_url,
            team_id=str(team_id) if team_id else None,
        )


class ClickUpClient:
    """Bearer-token HTTP client with ``page`` pagination.

    ClickUp's PAT auth uses the raw token in the ``Authorization`` header
    (no ``Bearer`` prefix). OAuth tokens accept the ``Bearer`` prefix; we
    detect by token shape — PATs start with ``pk_``.
    """

    def __init__(self, cfg: ClickUpConfig | None = None, timeout: int = 30,
                 *, user: str | None = None, account: str | None = None):
        self.cfg = cfg or ClickUpConfig.load(user=user, account=account)
        self.timeout = timeout

    def _headers(self) -> dict[str, str]:
        tok = self.cfg.api_key
        # ClickUp PATs (pk_...) go in raw; OAuth tokens want "Bearer".
        auth = tok if tok.startswith("pk_") else f"Bearer {tok}"
        return {
            "Authorization": auth,
            "Accept": "application/json",
            "Content-Type": "application/json",
        }

    def _encode_params(self, params: dict[str, Any]) -> str:
        """ClickUp expects repeated keys for list filters
        (``assignees[]=1&assignees[]=2``). ``urlencode`` with ``doseq=True``
        gives ``assignees=1&assignees=2`` which ClickUp also accepts."""
        flat: list[tuple[str, str]] = []
        for k, v in params.items():
            if v is None:
                continue
            if isinstance(v, (list, tuple, set)):
                for item in v:
                    if item is None:
                        continue
                    flat.append((k, str(item)))
            elif isinstance(v, bool):
                flat.append((k, "true" if v else "false"))
            else:
                flat.append((k, str(v)))
        return urllib.parse.urlencode(flat)

    def request(self, method: str, path: str, body: Any = None, **params: Any) -> dict[str, Any]:
        """Any call. In a turn the service holds the key: a read comes back,
        a write asks the person first (neo/core/turn_api.py)."""
        url = f"{self.cfg.base_url}{path}"
        qs = self._encode_params(params)
        if qs:
            url = f"{url}?{qs}"
        try:
            if turn_api.in_turn() and not self.cfg.api_key:
                return turn_api.fetch("clickup", method, path, json=body, account=self.cfg.account,
                                      params=urllib.parse.parse_qsl(qs, keep_blank_values=True)) or {}
            req = urllib.request.Request(
                url, headers=self._headers(), method=method,
                data=None if body is None else json.dumps(body).encode())
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read().decode()
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            body = e.read().decode()[:500]
            if e.code in (401, 403):
                raise ClickUpAuthError(
                    f"ClickUp {e.code} on {path}: {body} — token may be "
                    f"expired or missing scopes"
                )
            raise

    def get(self, path: str, **params: Any) -> dict[str, Any]:
        """GET ``{base_url}{path}?<params>``. Returns parsed JSON."""
        return self.request("GET", path, **params)

    def paginate(
        self, path: str, item_key: str = "tasks",
        max_pages: int = 50, raise_on_cap: bool = True, **params: Any,
    ) -> Iterator[dict[str, Any]]:
        """Yield items across ``page=`` pagination.

        ClickUp v2 returns up to 100 items per page; ``last_page=true`` or
        an empty items array marks end-of-stream. We honor both.

        ``max_pages`` (default 50 ≈ 5000 tasks) is a safety cap to keep
        runaway queries from chewing API quota; by default we ``raise`` when
        it's hit so a silently-truncated result never masquerades as complete.
        Callers that INTENTIONALLY want just the first N pages (e.g. the Home
        summary asking ClickUp for the freshest page via ``order_by=updated``)
        pass ``raise_on_cap=False`` to stop cleanly at the cap instead.
        """
        page = 0
        while True:
            if page >= max_pages:
                if raise_on_cap:
                    raise RuntimeError(
                        f"ClickUp {path} exceeded {max_pages} pages — bump "
                        f"max_pages explicitly if you really want it all"
                    )
                return
            data = self.get(path, page=page, **params)
            items = data.get(item_key) or []
            for it in items:
                yield it
            # ClickUp signals end via either an empty page or last_page=true.
            if not items or data.get("last_page") is True:
                return
            page += 1

    def resolve_team_id(self) -> str:
        """Return the configured team id or look up the first one."""
        if self.cfg.team_id:
            return self.cfg.team_id
        teams = (self.get("/team").get("teams") or [])
        if not teams:
            raise ClickUpDisabled(
                "ClickUp token has no accessible teams — check the PAT "
                "scope or workspace assignment."
            )
        tid = str(teams[0].get("id") or "")
        if not tid:
            raise ClickUpDisabled("first ClickUp team has no id field")
        self.cfg.team_id = tid
        return tid


# ---- Convenience: task queries ----------------------------------------------


def _epoch_ms(dt: str | datetime | int | None) -> int | None:
    """Coerce to ClickUp's epoch-millis filter format.

    Accepts a datetime, ISO-8601 string, plain ``YYYY-MM-DD``, an int
    that's already in ms, or ``None`` (passthrough).
    """
    if dt is None:
        return None
    if isinstance(dt, int):
        # If it looks like seconds (10 digits), upscale; otherwise assume ms.
        return dt * 1000 if dt < 10_000_000_000 else dt
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    s = str(dt)
    # YYYY-MM-DD → midnight UTC
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        d = datetime.strptime(s, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        return int(d.timestamp() * 1000)
    # ISO with optional Z
    try:
        d = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if d.tzinfo is None:
            d = d.replace(tzinfo=timezone.utc)
        return int(d.timestamp() * 1000)
    except ValueError:
        return None


def list_tasks(
    *,
    assignees: Iterable[str | int] | None = None,
    statuses: Iterable[str] | None = None,
    updated_after: str | datetime | int | None = None,
    due_date_gt: str | datetime | int | None = None,
    due_date_lt: str | datetime | int | None = None,
    include_closed: bool = False,
    archived: bool = False,
    client: ClickUpClient | None = None,
    max_pages: int = 50,
    raise_on_cap: bool = True,
    extra_params: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """List tasks in the configured workspace, with optional filters.

    Mirrors the ``GET /team/{team_id}/task`` API. ``assignees`` accepts
    member ids (resolve names via :func:`find_member`). All filters pass
    through verbatim to ClickUp — no client-side filtering here.
    """
    c = client or ClickUpClient()
    tid = c.resolve_team_id()
    params: dict[str, Any] = {
        "archived": archived,
        "include_closed": include_closed,
    }
    if assignees is not None:
        params["assignees"] = list(assignees)
    if statuses is not None:
        params["statuses"] = list(statuses)
    ua = _epoch_ms(updated_after)
    if ua is not None:
        params["date_updated_gt"] = ua
    dg = _epoch_ms(due_date_gt)
    if dg is not None:
        params["due_date_gt"] = dg
    dl = _epoch_ms(due_date_lt)
    if dl is not None:
        params["due_date_lt"] = dl
    if extra_params:
        params.update(extra_params)
    return list(c.paginate(
        f"/team/{tid}/task", item_key="tasks",
        max_pages=max_pages, raise_on_cap=raise_on_cap, **params,
    ))


def get_task(
    task_id: str,
    *,
    client: ClickUpClient | None = None,
    include_subtasks: bool = False,
) -> dict[str, Any]:
    """Single-task fetch via ``GET /task/{id}``."""
    c = client or ClickUpClient()
    return c.get(
        f"/task/{task_id}",
        include_subtasks=include_subtasks,
    )


def find_member(
    name_substring: str,
    *,
    client: ClickUpClient | None = None,
) -> list[dict[str, Any]]:
    """Case-insensitive substring search across workspace members.

    Useful for resolving "Jordan" → an integer member id you can pass to
    :func:`list_tasks` as ``assignees=[id]``.
    """
    c = client or ClickUpClient()
    tid = c.resolve_team_id()
    needle = (name_substring or "").lower()
    teams = (c.get("/team").get("teams") or [])
    out: list[dict[str, Any]] = []
    for team in teams:
        if str(team.get("id")) != tid:
            continue
        for m in team.get("members") or []:
            user = m.get("user") or {}
            hay = " ".join(str(user.get(k) or "") for k in (
                "username", "email", "first_name", "last_name",
            )).lower()
            if needle in hay:
                out.append(user)
    return out


def search(
    query: str,
    *,
    assignees: Iterable[str | int] | None = None,
    updated_after: str | datetime | int | None = None,
    client: ClickUpClient | None = None,
    max_pages: int = 20,
) -> list[dict[str, Any]]:
    """Text-search tasks by client-side substring match on name/description.

    ClickUp v2 has no first-class search endpoint, so we paginate (capped)
    and filter locally. Use ``assignees`` / ``updated_after`` to narrow
    the haystack first.
    """
    c = client or ClickUpClient()
    needle = (query or "").lower()
    out: list[dict[str, Any]] = []
    for tk in list_tasks(
        assignees=assignees,
        updated_after=updated_after,
        client=c,
        max_pages=max_pages,
    ):
        hay = " ".join(str(tk.get(k) or "") for k in (
            "name", "text_content", "description",
        )).lower()
        if needle in hay:
            out.append(tk)
    return out


# ---- What the service needs to know (neo/domain/app_sends.py) -----------------


def _open(person: str, account: str | None) -> Session:
    cfg = ClickUpConfig.load(user=person, account=account)
    return Session("ClickUp", cfg.base_url, ClickUpClient(cfg)._headers(), (cfg.api_key,),
                   {"team_id": cfg.team_id})


def _describe(get, method: str, path: str, body: Any) -> list[tuple[str, str]]:
    m = re.match(r"/(task|list|folder|space)/([^/]+)", path)
    if not m:
        return []
    got = get(f"/{m[1]}/{m[2]}")
    where = " / ".join(str((got.get(k) or {}).get("name") or "") for k in ("space", "folder", "list")
                       if (got.get(k) or {}).get("name"))
    return [(m[1].capitalize(), str(got.get("name") or "")), ("In", where), ("Link", str(got.get("url") or ""))]


SERVICE_API = ServiceApi(open=_open, describe=_describe, gives_keys=r".*/webhook")


# ---- CLI smoke test ---------------------------------------------------------


def _main() -> int:
    """python3 -m neo.domain.clickup → verifies token + prints one task."""
    cfg = ClickUpConfig.load()
    c = ClickUpClient(cfg)
    teams = c.get("/team").get("teams") or []
    print(f"OK: {len(teams)} team(s) reachable")
    if not teams:
        return 0
    tid = c.resolve_team_id()
    print(f"team_id={tid} name={teams[0].get('name')!r}")
    sample = c.get(
        f"/team/{tid}/task", page=0,
    ).get("tasks") or []
    print(f"sample tasks on page 0: {len(sample)}")
    if sample:
        tk = sample[0]
        print(
            f"  most recent: id={tk.get('id')} name={tk.get('name')!r} "
            f"status={(tk.get('status') or {}).get('status')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
