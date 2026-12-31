"""Read.AI cross-call search — local wrapper over the Read.AI MCP.

Read.AI's API does NOT expose semantic search. Its MCP exposes exactly three
tools (`list_meetings`, `get_meeting_by_id`, `create_meeting_agent`) and the
resources/prompts surfaces both return empty. The UI "Copilot" search is not
reachable over the API. So we build search locally:

  1. Paginate `list_meetings` to enumerate meetings (cursor = last meeting's
     ULID; the API caps `limit` at 10).
  2. For each, `get_meeting_by_id` with expand=[summary, action_items,
     transcript] to pull the searchable content.
  3. Mirror into SQLite (the readai_meetings table in storage.py).
  4. Search across the cache (substring/occurrence ranking for v1).

`ReadAIClient` here handles only token plumbing + the two MCP calls + the two
cache-backed query entrypoints. The OAuth *issuing* flow lives in
connect.py and is out of scope — we only consume + refresh the
token it persisted.

Token plumbing (per the ticket — already proven working, do not rebuild):
  - access token at <creds_dir>/readai_token.json
    (10-min lifetime; we refresh on 401 and preemptively within 30s of expiry)
  - refresh is a refresh_token grant against the token_endpoint in
    readai_oauth_client.json (https://authn.read.ai/oauth2/token); it returns a
    fresh access_token and usually rotates the refresh_token, so we persist the
    rotated token back atomically (tmp + os.replace) and re-assert the service user's
    read ACL after every write.
  - MCP endpoint: POST https://api.read.ai/mcp with a JSON-RPC tools/call body;
    responses come back as text/event-stream (SSE) carrying one JSON-RPC frame.
"""
from __future__ import annotations

import base64
import fcntl
import json
import logging
import os
from neo.core import net_reach
from neo.core.service_api import own_address
from neo.core.config import setting
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from neo.core.paths import creds_dir_at_import as _creds_dir_at_import  # import-time: logs, never raises
from typing import Any

from neo.core import oauth_dcr

log = logging.getLogger("neo.domain.readai_search")

DEFAULT_TOKEN_PATH = _creds_dir_at_import() / "readai_token.json"
DEFAULT_CLIENT_CONFIG_PATH = _creds_dir_at_import() / "readai_oauth_client.json"
MCP_URL = "https://api.read.ai/mcp"
# Fallback if the client config doesn't carry token_endpoint.
DEFAULT_TOKEN_ENDPOINT = "https://authn.read.ai/oauth2/token"
# RFC 9728 protected-resource metadata -> names the authorization server, which
# in turn advertises the RFC 7591 dynamic-registration endpoint. These are the
# PROVIDER's own URLs (Read.AI data, discovered or defaulted), not this
# deployment's identity -- the protocol that walks them is app-agnostic and
# lives in neo/core/oauth_dcr.py.
RESOURCE_METADATA_URL = (
    "https://api.read.ai/.well-known/oauth-protected-resource/mcp"
)
PROVIDER_DEFAULTS = oauth_dcr.Defaults(
    authorization_endpoint="https://authn.read.ai/oauth2/auth",
    token_endpoint=DEFAULT_TOKEN_ENDPOINT,
    registration_endpoint="https://api.read.ai/oauth/register",
    audience="https://api.read.ai/mcp",
    scope="openid profile email offline_access mcp:execute meeting:read",
)
# Refresh this many seconds before the stamped expiry so a call never races
# the 10-min lifetime to a mid-flight 401.
EXPIRY_SKEW_SECS = 30
# The Read.AI MCP caps list_meetings limit at 10.
LIST_LIMIT_CAP = 10
# expand fields we pull for the searchable mirror.
MEETING_EXPAND = ["summary", "action_items", "transcript"]
# The service user that must keep read access to the rotated token. A
# DEPLOYMENT fact, so it reads from the environment — and from the SAME
# variable connect.py already uses, with the same default. The
# hardcoded account name that used to sit here named a user that did not exist on
# this box, so every setfacl from this module was a silent no-op while the
# route granted the real user; the two writers of the same file disagreed.
from neo.core.paths import service_user as _service_user  # noqa: E402
ACL_READ_USER = setting("SERVICE_USER", "") or _service_user()


class ReadAICredentialError(RuntimeError):
    """Raised when the token can't be loaded or refreshed — the sync should
    exit non-zero on this (vs per-meeting errors which it logs + continues)."""


class ReadAIClientStale(ReadAICredentialError):
    """The OAuth CLIENT itself is no longer recognized by the resource server.

    Distinct from an expired access token, and the distinction matters because
    the remedies are opposite. The token endpoint kept happily
    minting access tokens from our refresh token while api.read.ai/mcp rejected
    every one of them with ``invalid_token`` and a WWW-Authenticate that said
    to "re-register". Re-running the consent flow could never fix that — it
    re-minted tokens for the same dead client — so "press Reauthorize" looked
    broken forever and meetings silently stopped being captured for weeks.

    When you see this: register a NEW client and run the consent flow again.
    That is what ``/auth/readai/start`` now does by itself.
    """


class ReadAIClientRegistrationError(ReadAICredentialError):
    """Dynamic client registration failed for Read.AI. Kept as a Read.AI-shaped
    error so callers that catch ReadAICredentialError still see it, while the
    protocol itself raises the app-agnostic ``oauth_dcr.DcrError``."""


def discover_endpoints(*, http_get=None) -> dict:
    """Read.AI's endpoints, via the app-agnostic RFC 9728/8414 walk."""
    return oauth_dcr.discover_endpoints(
        RESOURCE_METADATA_URL, PROVIDER_DEFAULTS, http_get=http_get)


def register_client(
    redirect_uri: str,
    *,
    client_name: str | None = None,
    endpoints: dict | None = None,
    http_post=None,
) -> dict:
    """Mint a fresh Read.AI OAuth client (RFC 7591).

    Read.AI retired the dev.read.ai console (the hostname no longer resolves)
    and moved to OAuth 2.1 + DCR, which is why the hand-registered client from
    before that move stopped being honoured."""
    eps = endpoints or discover_endpoints()
    try:
        return oauth_dcr.register_client(
            redirect_uri, eps, name=client_name, http_post=http_post)
    except oauth_dcr.DcrError as e:
        raise ReadAIClientRegistrationError(f"Read.AI: {e}") from e


def write_client_config(
    cfg: dict, path: Path | str = DEFAULT_CLIENT_CONFIG_PATH
) -> Path:
    """Persist a Read.AI client config atomically, preserving the read ACL."""
    return oauth_dcr.write_client_config(
        cfg, path, acl_read_user=ACL_READ_USER)


def needs_registration(path: Path | str = DEFAULT_CLIENT_CONFIG_PATH) -> bool:
    """True when the stored Read.AI client should be replaced by a fresh one."""
    return oauth_dcr.needs_registration(path)


def transcript_to_text(transcript: Any) -> str:
    """Flatten a Read.AI transcript ({speakers, turns}) into a plain-text
    blob for the cache. Each turn becomes 'Speaker: text'. Strings pass
    through; anything falsy → ''."""
    if not transcript:
        return ""
    if isinstance(transcript, str):
        return transcript
    turns = transcript.get("turns") if isinstance(transcript, dict) else None
    if not turns:
        return ""
    lines: list[str] = []
    for turn in turns:
        speaker = ""
        sp = turn.get("speaker")
        if isinstance(sp, dict):
            speaker = sp.get("name") or ""
        elif isinstance(sp, str):
            speaker = sp
        text = turn.get("text") or ""
        lines.append(f"{speaker}: {text}" if speaker else text)
    return "\n".join(lines)


def meeting_to_row(meeting: dict, *, now: int | None = None) -> dict:
    """Map a Read.AI meeting dict (from list_meetings or get_meeting_by_id)
    onto the readai_meetings column kwargs for Store.upsert_readai_meeting."""
    now = int(time.time()) if now is None else now
    owner = meeting.get("owner") or {}
    action_items = meeting.get("action_items")
    return {
        "id": meeting["id"],
        "title": meeting.get("title"),
        "start_time_ms": meeting.get("start_time_ms"),
        "end_time_ms": meeting.get("end_time_ms"),
        "owner_email": owner.get("email") if isinstance(owner, dict) else None,
        "participants_json": json.dumps(meeting.get("participants") or []),
        "summary": meeting.get("summary"),
        "action_items_json": (
            json.dumps(action_items) if action_items is not None else None
        ),
        "transcript": transcript_to_text(meeting.get("transcript")),
        "report_url": meeting.get("report_url"),
        "fetched_at": now,
        "indexed_at": now,
    }


class ReadAIClient:
    def __init__(
        self,
        *,
        token_path: Path | str = DEFAULT_TOKEN_PATH,
        client_config_path: Path | str = DEFAULT_CLIENT_CONFIG_PATH,
        store=None,
        db_path: Path | str | None = None,
        mcp_url: str = MCP_URL,
        now_fn=time.time,
    ):
        self.token_path = Path(token_path)
        self.client_config_path = Path(client_config_path)
        self.mcp_url = mcp_url
        self._now = now_fn
        self._token: dict | None = None
        self._client_cfg: dict | None = None
        if store is not None:
            self.store = store
        else:
            from neo.core.storage import Store  # lazy: search/since work w/o creds

            if db_path is None:
                from neo.core.paths import state_db_path

                db_path = state_db_path()
            self.store = Store.system(Path(db_path), reason="Read.AI meeting cache")

    # ---- token handling -------------------------------------------------

    def _load_token(self, force: bool = False) -> dict:
        if force:
            self._token = None
        if self._token is None:
            if not self.token_path.exists():
                raise ReadAICredentialError(
                    f"Read.AI token missing at {self.token_path}. Run the "
                    "OAuth flow at /auth/readai/start first."
                )
            try:
                self._token = json.loads(self.token_path.read_text())
            except (OSError, json.JSONDecodeError) as e:
                raise ReadAICredentialError(
                    f"Read.AI token at {self.token_path} unreadable: {e}"
                ) from e
        return self._token

    def _load_client_cfg(self) -> dict:
        if self._client_cfg is None:
            if not self.client_config_path.exists():
                raise ReadAICredentialError(
                    f"Read.AI client config missing at {self.client_config_path}"
                )
            self._client_cfg = json.loads(self.client_config_path.read_text())
        return self._client_cfg

    def _preserve_perms(self, path: Path) -> None:
        """Re-assert owner-only perms + the service user's read ACL.

        If we (re)write the token from a different uid, the ACL set by the
        OAuth route can get stripped, leaving the service unable to read its
        own token. Delegates to the platform helper so the token writer and
        the client-config writer stay in lockstep."""
        oauth_dcr.preserve_perms(path, ACL_READ_USER)

    def _save_token(self, token: dict) -> None:
        """Persist the token atomically: write a temp file in the same dir,
        fsync, then os.replace onto the target. os.replace is atomic on POSIX
        so a concurrent reader (or a racing writer) always sees a complete
        JSON file — never a half-written one. Perms/ACL re-asserted after."""
        self._token = token
        target = self.token_path
        fd, tmp = tempfile.mkstemp(
            dir=str(target.parent), prefix=".readai_token.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as fh:
                json.dump(token, fh, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        self._preserve_perms(target)

    def _refresh_token(self, failed_access_token: str | None = None) -> dict:
        """refresh_token grant. Persists the (possibly rotated) token.

        Serialized across processes via an exclusive flock next to the token
        file: Read.AI (Ory) rotates the refresh token on every grant and
        treats a replay of a consumed refresh token as theft — it revokes the
        ENTIRE grant chain, killing the connection until manual reauth. Two
        concurrent refreshers (sync timer, a task session, the dashboard
        Refresh button) must therefore never POST the same refresh_token.
        Inside the lock we re-read the token from disk; if another process
        already rotated it while we waited, we use its result instead of
        refreshing again.

        ``failed_access_token``: the access token that just got a 401, if
        that's what triggered this refresh — a reloaded token equal to it is
        known-bad regardless of its stamped expiry, so we refresh anyway."""
        lock_path = self.token_path.with_name(self.token_path.name + ".lock")
        lock_fh = None
        try:
            lock_fh = open(lock_path, "a")
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        except OSError:
            # Can't lock (e.g. read-only consumer) — proceed unserialized;
            # such a consumer can't persist a rotation anyway and will fail
            # loudly in _save_token rather than silently losing the token.
            log.warning("readai: could not take refresh lock at %s", lock_path)
            if lock_fh is not None:
                lock_fh.close()
            lock_fh = None
        try:
            token = self._load_token(force=True)
            if (
                token.get("expires_at", 0) - int(self._now()) > EXPIRY_SKEW_SECS
                and token.get("access_token") != failed_access_token
            ):
                # Someone else refreshed while we waited on the lock.
                return token
            return self._refresh_token_locked(token)
        finally:
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                lock_fh.close()

    def _refresh_token_locked(self, token: dict) -> dict:
        cfg = self._load_client_cfg()
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise ReadAICredentialError(
                "Read.AI token has no refresh_token — manual reauth required "
                "at /auth/readai/start."
            )
        endpoint = own_address(cfg.get("token_endpoint"), DEFAULT_TOKEN_ENDPOINT, "read.ai",
                               ReadAICredentialError)
        form = {"grant_type": "refresh_token", "refresh_token": refresh_token}
        auth = base64.b64encode(
            f"{cfg['client_id']}:{cfg['client_secret']}".encode()
        ).decode()
        status, body = self._http_post(
            endpoint,
            data=urllib.parse.urlencode(form).encode(),
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": f"Basic {auth}",
            },
        )
        if status != 200:
            raise ReadAICredentialError(
                f"Read.AI token refresh failed: HTTP {status}: {body[:300]}"
            )
        try:
            fresh = json.loads(body)
        except json.JSONDecodeError as e:
            raise ReadAICredentialError(
                f"Read.AI token refresh returned non-JSON: {e}"
            ) from e
        now = int(self._now())
        persist = dict(token)
        persist["access_token"] = fresh["access_token"]
        # Refresh tokens rotate — keep the newest; fall back to the old one
        # only if the response omitted it.
        if fresh.get("refresh_token"):
            persist["refresh_token"] = fresh["refresh_token"]
        persist["expires_at"] = now + int(fresh.get("expires_in", 600))
        persist["issued_at"] = now
        if fresh.get("scope"):
            persist["scope"] = fresh["scope"]
        if fresh.get("token_type"):
            persist["token_type"] = fresh["token_type"]
        if fresh.get("id_token"):
            persist["id_token"] = fresh["id_token"]
        self._save_token(persist)
        log.info("readai: refreshed access token, expires_at=%d", persist["expires_at"])
        return persist

    def _access_token(self) -> str:
        """Return a usable access token, refreshing preemptively if it's
        within EXPIRY_SKEW_SECS of expiry."""
        token = self._load_token()
        expires_at = token.get("expires_at", 0)
        if expires_at - int(self._now()) <= EXPIRY_SKEW_SECS:
            log.info("readai: token within %ds of expiry, refreshing", EXPIRY_SKEW_SECS)
            token = self._refresh_token()
        return token["access_token"]

    # ---- HTTP seam (monkeypatched in tests) -----------------------------

    def _http_post(
        self,
        url: str,
        *,
        data: bytes | None = None,
        json_body: dict | None = None,
        headers: dict | None = None,
    ) -> tuple[int, str]:
        """Single HTTP POST seam used by both the MCP call and token refresh.

        Returns (status_code, body_text). 4xx/5xx come back as a status code
        rather than raising so callers can branch on 401. Tests monkeypatch
        this method to avoid network."""
        headers = dict(headers or {})
        if json_body is not None:
            data = json.dumps(json_body).encode()
            headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        try:
            with net_reach.urlopen(req, timeout=60) as resp:
                return resp.getcode(), resp.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="replace")

    # ---- MCP plumbing ---------------------------------------------------

    @staticmethod
    def _parse_mcp_body(body: str) -> dict:
        """Parse an MCP response body into its JSON-RPC envelope.

        Read.AI answers with text/event-stream (one `data: {...}` line per
        SSE frame); we take the last data frame. Plain JSON is also accepted
        so the parser survives a content-type change."""
        envelope: dict | None = None
        for line in body.splitlines():
            line = line.strip()
            if line.startswith("data:"):
                payload = line[len("data:"):].strip()
                if payload and payload != "[DONE]":
                    envelope = json.loads(payload)
        if envelope is None:
            envelope = json.loads(body)
        return envelope

    @staticmethod
    def _result_payload(envelope: dict) -> Any:
        """Extract the tool result from a JSON-RPC envelope. tools/call wraps
        the real payload as a JSON string inside result.content[].text."""
        if "error" in envelope:
            err = envelope["error"]
            raise RuntimeError(f"Read.AI MCP error: {err}")
        result = envelope.get("result", {})
        content = result.get("content")
        if isinstance(content, list) and content:
            text = content[0].get("text")
            if isinstance(text, str):
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return text
        return result

    def _mcp_call(self, name: str, arguments: dict) -> Any:
        """One tools/call round-trip with a single 401-triggered refresh+retry."""
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }

        def _post(token: str) -> tuple[int, str]:
            return self._http_post(
                self.mcp_url,
                json_body=payload,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Accept": "application/json, text/event-stream",
                },
            )

        used = self._access_token()
        status, body = _post(used)
        if status == 401:
            log.info("readai: MCP returned 401, refreshing token and retrying")
            token = self._refresh_token(failed_access_token=used)
            status, body = _post(token["access_token"])
            if status == 401:
                # A token minted SECONDS ago was refused. The access token is
                # not the problem — the client registration behind it is no
                # longer honoured by the resource server. Say so, loudly and
                # specifically, instead of the old generic "HTTP 401" that read
                # like an expiry and sent everyone back to re-login forever.
                raise ReadAIClientStale(
                    "Read.AI rejected a freshly minted access token "
                    f"(tool={name}). The OAuth client itself is no longer "
                    "recognized, so re-running the login cannot fix it — the "
                    "client must be re-registered. Reconnect Read.AI at "
                    "/auth/readai/start, which now registers a new client "
                    f"automatically. Server said: {body[:200]}"
                )
        if status != 200:
            raise RuntimeError(
                f"Read.AI MCP {name} failed: HTTP {status}: {body[:300]}"
            )
        return self._result_payload(self._parse_mcp_body(body))

    # ---- public MCP wrappers --------------------------------------------

    def list_meetings(self, limit: int = LIST_LIMIT_CAP, cursor: str | None = None) -> dict:
        """One page of meetings. Returns
        {"meetings": [...], "has_more": bool, "next_cursor": <ULID or None>}.

        The Read.AI API caps limit at 10; we clamp so a caller asking for more
        doesn't get a server-side error. The next cursor is the last meeting's
        ULID per the API's cursor contract."""
        args: dict[str, Any] = {"limit": max(1, min(limit, LIST_LIMIT_CAP))}
        if cursor:
            args["cursor"] = cursor
        data = self._mcp_call("list_meetings", args)
        meetings = data.get("data", []) if isinstance(data, dict) else []
        has_more = bool(data.get("has_more")) if isinstance(data, dict) else False
        next_cursor = meetings[-1]["id"] if (has_more and meetings) else None
        return {
            "meetings": meetings,
            "has_more": has_more,
            "next_cursor": next_cursor,
        }

    def get_meeting(self, meeting_id: str) -> dict:
        """Full meeting incl. summary, action_items, transcript."""
        return self._mcp_call(
            "get_meeting_by_id", {"id": meeting_id, "expand": MEETING_EXPAND}
        )

    # ---- cache-backed query entrypoints ---------------------------------

    def search_meetings(
        self, query: str, limit: int = 10, since_ts: int | None = None,
    ) -> list[dict]:
        """Search the local cache. Returns meetings with relevance `score`
        and a matching `excerpt`, best first. Populate the cache via
        tools/readai_sync.py first."""
        return self.store.search_readai_meetings(
            query, limit=limit, since_ts=since_ts
        )

    def meetings_since(self, ts: int) -> list[dict]:
        """Cached meetings with end_time_ms >= ts (epoch ms), freshest first.
        For triage to surface follow-ups since the last run."""
        return self.store.readai_meetings_since(ts)
