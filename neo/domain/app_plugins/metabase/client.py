"""Metabase API wrapper for Neo.

Neo's owned, flag-gated connector to the org's Metabase instance — the
analytics source of truth that sits on top of every site's replica database.
Same pattern as ``neo/domain/clickup.py`` / ``neo/domain/notion.py``:

  - ``metabase_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``MetabaseDisabled``. Created by the admin from terminal
    (or the /integrations connect flow); Neo never creates it.
  - ``metabase_token.json`` — ``{"api_key": "mb_...", "base_url":
    "https://metabase.example.com"}``. ``api_key`` is a Metabase API key
    (Admin > Settings > Authentication > API Keys); ``base_url`` is the
    full instance URL. (A ``session_token`` / ``username``+``password`` are
    also honored as fallbacks.)

Auth: an API key
goes in the ``x-api-key`` header; a session token goes in
``X-Metabase-Session``.

Public surface (small, tuned to counting sites across all databases):

  - ``list_databases()``                 → every Metabase database (one per
    site replica) as ``[{id, name, engine, ...}]``
  - ``get_card(card_id)``                → a saved question's definition
  - ``run_native_query(database_id, sql)`` → run ad-hoc SQL against one site
    DB, returns ``{"columns": [...], "rows": [[...], ...]}``
  - ``run_card(card_id, database_id=None)`` → run a saved card (optionally
    retargeted at another database), returns the same row shape
  - ``MetabaseClient``                   → lower-level GET/POST helper

Nothing here mutates Metabase state. (The Drive downloader clones+deletes
cards to bust caching; this wrapper deliberately does not — it runs native
queries and reads results, which is all Neo needs and keeps it read-only.)
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import ssl
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from neo.core import net_reach, public_http, turn_api
from neo.core.service_api import ServiceApi, Session
from neo.core.paths import creds_dir as _neo_creds_dir  # instance layout
from neo.core.paths import creds_dir_at_import as _creds_dir_at_import  # import-time: logs, never raises
CREDS_DIR = _creds_dir_at_import()
TOKEN_FILE = CREDS_DIR / "metabase_token.json"
FLAG_FILE = CREDS_DIR / "metabase_enabled.flag"


def _resolve(user: str | None, account: str | None) -> tuple[Path, Path]:
    """(token, flag) for the person this turn acts for — see clickup._resolve.

    Returns their own credential when they have connected one, the shared
    credential otherwise, so an org that has connected nothing per-person
    behaves exactly as before. The flag always sits beside its token.
    """
    from neo.core.connections import resolve_token_file
    tok = resolve_token_file(
        "metabase", user=user, account=account, default=TOKEN_FILE,
    ) or TOKEN_FILE
    return tok, tok.parent / FLAG_FILE.name


# Manifest kept by the SECRET_CARD writer: filenames it created from a card a
# HUMAN submitted in their authenticated browser. That submission IS the
# authorization — Neo can't write creds files itself, so a manifest entry
# proves human intent the same way a terminal-made flag does.
CARD_MANIFEST = CREDS_DIR / ".card_written.json"


def _card_provisioned(fname: str) -> bool:
    try:
        return fname in json.loads(CARD_MANIFEST.read_text())
    except Exception:  # noqa: BLE001 — missing/corrupt manifest → not proven
        return False


class MetabaseDisabled(RuntimeError):
    """Raised when access isn't authorized (no flag AND not card-provisioned)
    or the token is absent."""


class MetabaseAuthError(RuntimeError):
    """Raised on 401/403 from Metabase."""


class MetabaseTooLarge(RuntimeError):
    """The answer is over the limit for an address typed on the Apps page."""


@dataclass
class MetabaseConfig:
    base_url: str
    api_key: str | None = None
    session_token: str | None = None
    username: str | None = None
    password: str | None = None
    account: str | None = None
    public_only: bool = False   # the address was typed on the Apps page
    remote: bool = False        # in a turn: the service holds the key

    @classmethod
    def load(
        cls, *, user: str | None = None, account: str | None = None,
    ) -> "MetabaseConfig":
        if turn_api.in_turn():
            got = turn_api.need("metabase", account, MetabaseDisabled)
            return cls(base_url=got["base"], account=account, remote=True)
        token_file, flag_file = _resolve(user, account)
        # Authorized when EITHER the terminal-made flag exists OR the token
        # was provisioned through a human-submitted vault card (the card
        # manifest proves it — see _card_provisioned). Avery:
        # people should be able to add their own connections via the card
        # flow without a terminal step; the card submission is the human act
        # the flag used to represent.
        if not flag_file.exists() and not _card_provisioned(token_file.name):
            raise MetabaseDisabled(
                f"Metabase access is not authorized: no {flag_file.name} and "
                f"{token_file.name} wasn't provisioned via a vault card. "
                f"Enter the credential through the connection card (or "
                f"create the flag from an admin terminal)."
            )
        if not token_file.exists():
            raise MetabaseDisabled(
                f"metabase_token.json missing at {token_file} — token "
                f"not provisioned."
            )
        data = json.loads(token_file.read_text())
        base_url = (data.get("base_url") or data.get("url") or "").rstrip("/")
        if not base_url:
            raise MetabaseDisabled(
                f"metabase_token.json at {token_file} has no base_url field."
            )
        api_key = data.get("api_key") or data.get("token") or None
        session_token = data.get("session_token") or None
        if not (api_key or session_token or (data.get("username") and data.get("password"))):
            raise MetabaseDisabled(
                f"metabase_token.json at {token_file} has no api_key, "
                f"session_token, or username/password."
            )
        return cls(
            base_url=base_url,
            api_key=api_key,
            session_token=session_token,
            username=data.get("username") or None,
            password=data.get("password") or None,
            public_only=bool(data.get("public_address")),
        )


class MetabaseClient:
    """Minimal Metabase HTTP client (stdlib only, read-only usage)."""

    def __init__(self, cfg: MetabaseConfig | None = None, timeout: int = 120,
                 *, user: str | None = None, account: str | None = None):
        self.cfg = cfg or MetabaseConfig.load(user=user, account=account)
        self.timeout = timeout
        self._session_token = self.cfg.session_token

    def _open(self, method: str, url: str, headers: dict[str, str], data: bytes | None) -> bytes:
        """The answer's body; HTTPError for anything but a success."""
        if not self.cfg.public_only:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with net_reach.urlopen(req, timeout=self.timeout, context=_ssl_context()) as r:
                return r.read()
        status, raw = public_http.request(method, url, headers, data, timeout=self.timeout)
        if status >= 300:
            raise urllib.error.HTTPError(url, status, "", None, io.BytesIO(raw))
        if len(raw) > public_http.MAX_ANSWER:
            raise MetabaseTooLarge("Metabase's answer is over 4 MB. Ask for fewer rows or columns.")
        return raw

    # -- auth ---------------------------------------------------------------
    def _ensure_session(self) -> None:
        """Log in with username/password if that's the only credential."""
        if self.cfg.api_key or self._session_token:
            return
        payload = json.dumps(
            {"username": self.cfg.username, "password": self.cfg.password}
        ).encode()
        raw = self._open("POST", f"{self.cfg.base_url}/api/session",
                         {"Content-Type": "application/json"}, payload)
        self._session_token = json.loads(raw.decode())["id"]

    def _headers(self) -> dict[str, str]:
        h = {"Accept": "application/json", "Content-Type": "application/json"}
        if self.cfg.api_key:
            h["x-api-key"] = self.cfg.api_key
        else:
            self._ensure_session()
            h["X-Metabase-Session"] = self._session_token or ""
        return h

    def _call(self, method: str, path: str, body: Any | None = None) -> Any:
        url = f"{self.cfg.base_url}{path}"
        data = json.dumps(body).encode() if body is not None else None
        try:
            if self.cfg.remote:
                return turn_api.fetch("metabase", method, path, json=body, account=self.cfg.account)
            raw = self._open(method, url, self._headers(), data).decode()
            return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = e.read().decode()[:500]
            if e.code in (401, 403):
                raise MetabaseAuthError(
                    f"Metabase {e.code} on {path}: {detail} — API key may be "
                    f"invalid or lack permissions"
                )
            raise

    def get(self, path: str) -> Any:
        return self._call("GET", path)

    def post(self, path: str, body: Any | None = None) -> Any:
        return self._call("POST", path, body)

    # -- high-level ---------------------------------------------------------
    def list_databases(self) -> list[dict[str, Any]]:
        """All Metabase databases (one per site replica)."""
        data = self.get("/api/database")
        # Newer Metabase wraps the list in {"data": [...], "total": N}
        if isinstance(data, dict):
            return data.get("data") or []
        return data or []

    def get_card(self, card_id: int) -> dict[str, Any]:
        return self.get(f"/api/card/{card_id}")

    @staticmethod
    def _shape(result: dict[str, Any]) -> dict[str, Any]:
        """Normalize a /api/dataset response to {columns, rows}."""
        data = (result or {}).get("data", {})
        cols = [c.get("display_name") or c.get("name") for c in data.get("cols", [])]
        return {"columns": cols, "rows": data.get("rows", [])}

    def run_native_query(self, database_id: int, sql: str) -> dict[str, Any]:
        """Run ad-hoc SQL against one database. Returns {columns, rows}."""
        body = {
            "type": "native",
            "native": {"query": sql},
            "database": database_id,
        }
        return self._shape(self.post("/api/dataset", body))

    def run_card(self, card_id: int, database_id: int | None = None) -> dict[str, Any]:
        """Run a saved card. If database_id is given, retarget the card's
        native query at that database (no card mutation — uses /api/dataset).
        """
        if database_id is None:
            result = self.post(f"/api/card/{card_id}/query")
            return self._shape(result)
        card = self.get_card(card_id)
        native = card.get("dataset_query", {}).get("native", {})
        sql = native.get("query")
        if not sql:
            raise ValueError(
                f"card {card_id} is not a native-SQL question; cannot retarget"
            )
        return self.run_native_query(database_id, sql)


# What the service needs to know (neo/domain/app_sends.py) ----------------------

_SESSIONS: dict[str, tuple[float, str]] = {}


def _open(person: str, account: str | None) -> Session:
    cfg = MetabaseConfig.load(user=person, account=account)
    client = MetabaseClient(cfg)
    if not (cfg.api_key or cfg.session_token):
        # One sign-in with the password lasts a while; Metabase limits them.
        name = hashlib.sha256(repr((cfg.base_url, cfg.username, cfg.password)).encode()).hexdigest()
        at, kept = _SESSIONS.get(name, (0.0, ""))
        client._session_token = kept if time.time() - at < 1800 else None
        client._ensure_session()
        if client._session_token != kept:
            _SESSIONS[name] = (time.time(), client._session_token or "")
    return Session("Metabase", cfg.base_url, client._headers(),
                   tuple(s for s in (cfg.api_key, cfg.password, client._session_token) if s),
                   public_only=cfg.public_only)


_SQL_WRITES = re.compile(
    r"\b(insert|update|delete|merge|drop|alter|create|truncate|grant|revoke|call|copy|into|"
    r"execute|exec|do|set|lock|vacuum|attach|load|pg_\w+|lo_\w+|dblink\w*|nextval|setval|set_config|"
    r"query_to_xml\w*|xp_\w+|sleep|benchmark|"
    r"backup|writetext|updatetext|restore|shutdown|kill|dbcc|deny|use|waitfor|reconfigure|bulk|checkpoint|install|pragma|"
    r"export|import|rename|analyze|refresh|reindex|cluster|notify|listen|next\s+value)\b", re.I)


#: What may stand before a "(" in SQL that passes without a yes. Any other
#: name could be a function that writes, reads files or calls an address.
_SQL_CALLS = frozenset("""
    select from where on and or not in as is by having when then else case between like ilike over
    filter using values distinct all any some exists union intersect except join with materialized
    recursive partition within group order limit offset interval array row rows range explain
    abs avg bool_and bool_or btrim cast ceil ceiling char_length coalesce concat concat_ws count
    current_date current_timestamp cume_dist date date_add date_diff date_format date_part date_sub
    date_trunc datediff day dayofweek dense_rank every extract first_value floor format greatest hour
    if ifnull initcap isnull json_agg json_array_length json_build_object json_extract
    json_object_agg jsonb_agg jsonb_array_elements jsonb_array_elements_text jsonb_array_length
    jsonb_build_object jsonb_object_agg lag last_value lead least left length ln log lower lpad ltrim
    make_date max md5 median min minute mod month now nth_value ntile nullif numeric decimal
    percent_rank percentile_cont percentile_disc position power quarter random rank regexp_matches
    regexp_replace regexp_split_to_table replace reverse right round row_number rpad rtrim second
    sign split_part sqrt stddev string_agg array_agg array_length strpos substr substring sum to_char
    to_date to_timestamp to_number trim trunc unnest upper varchar char variance week year age
    generate_series width_bucket""".split())


def _calls_only_known(sql: str) -> bool:
    """Comments can stand between a name and its bracket, so they ask."""
    if "/*" in sql or "--" in sql or "#" in sql:
        return False
    # Some engines read a file or an address named in quotes as a table.
    if "://" in sql or re.search(r"\b(from|join)\s*'", sql, re.I):
        return False
    sql = re.sub(r"\s*\.\s*", ".", sql)
    return all(not m[1] or m[1].lower() in _SQL_CALLS
               for m in re.finditer(r"([^\s(),=<>+*/|:-]*)\s*\(", sql))


def _has_native(value: Any) -> bool:
    if isinstance(value, dict):
        return any(str(k).lower() == "native" or _has_native(v) for k, v in value.items())
    return isinstance(value, list) and any(_has_native(v) for v in value)


def _only_reads(method: str, path: str, body: Any) -> bool:
    if method in ("GET", "HEAD"):
        return True
    if method != "POST":
        return False
    if re.fullmatch(r"/api/card/\d+/query", path):
        return True         # a saved question; making or changing one asks
    if path != "/api/dataset" or not isinstance(body, dict):
        return False
    if body.get("type") == "query":
        return not _has_native(body)
    native = body.get("native")
    if body.get("type") != "native" or not isinstance(native, dict) or set(native) - {"query"} \
            or _has_native({k: v for k, v in body.items() if k != "native"}):
        return False
    sql = native.get("query")
    if not isinstance(sql, str):
        return False
    sql = sql.strip().rstrip("; \n\t")
    return (re.match(r"(select|with|show|explain)\b", sql, re.I) is not None and ";" not in sql
            and "{{" not in sql and "[[" not in sql and not _SQL_WRITES.search(sql)
            and _calls_only_known(sql))


SERVICE_API = ServiceApi(open=_open, only_reads=_only_reads,
                         gives_keys=r"/api/(setting|api-key|session|email|slack)")


# Module-level conveniences ----------------------------------------------------

# One SSL context per process. urlopen() without one builds a fresh context
# per request, and ssl.create_default_context() re-reads the system CA store
# every time (~1,500 openat/stat calls per query in strace).
_SSL_CTX: ssl.SSLContext | None = None
_SSL_LOCK = threading.Lock()


def _ssl_context() -> ssl.SSLContext:
    global _SSL_CTX
    with _SSL_LOCK:
        if _SSL_CTX is None:
            _SSL_CTX = ssl.create_default_context()
        return _SSL_CTX


# One client per process for CLIENT_TTL_S. Constructing a MetabaseClient
# resolves the Metabase credential through the choke point — visibility,
# identity mode, token file, use-log write — and the sweeps did that once PER
# QUERY from a dozen threads. A sweep's 40+ queries now share one resolution;
# an auth error drops the client so the next call re-resolves.
CLIENT_TTL_S = float(os.environ.get("METABASE_CLIENT_TTL", "60"))
_CLIENT: dict[str, Any] = {"at": 0.0, "client": None}
_CLIENT_LOCK = threading.Lock()


def _client() -> "MetabaseClient":
    with _CLIENT_LOCK:
        now = time.monotonic()
        c = _CLIENT["client"]
        if c is None or now - _CLIENT["at"] >= CLIENT_TTL_S:
            c = MetabaseClient()
            _CLIENT.update(at=now, client=c)
        return c


def _drop_client() -> None:
    with _CLIENT_LOCK:
        _CLIENT.update(at=0.0, client=None)


def list_databases() -> list[dict[str, Any]]:
    try:
        return _client().list_databases()
    except MetabaseAuthError:
        _drop_client()
        raise


def run_native_query(database_id: int, sql: str) -> dict[str, Any]:
    try:
        return _client().run_native_query(database_id, sql)
    except MetabaseAuthError:
        _drop_client()
        raise


if __name__ == "__main__":  # pragma: no cover - smoke test
    try:
        dbs = list_databases()
    except MetabaseDisabled as e:
        print("DISABLED:", e)
    else:
        print(f"{len(dbs)} databases:")
        for d in dbs:
            print(f"  {d.get('id'):>4}  {d.get('name')}  ({d.get('engine')})")
