"""YouTube Data API v3 wrapper for Neo — video upload as a first-class workflow.

YouTube uses Google OAuth, so this rides the SAME secondary-Google-identity
machinery as the other Google identities (the personal Google identity, etc.):

  - ``google_youtube_enabled.flag`` (empty file) — gates all access. If absent,
    every call raises ``YouTubeDisabled``.
  - ``oauth_tokens_youtube.json`` — the OAuth token blob written by the connect
    flow at ``/auth/google/connect/google_youtube`` (``_persist_google_connect_token``
    in neo/web/routes/auth.py). It carries the full Google-creds shape
    (access_token + refresh_token + client_id/secret + token_uri + expires_at),
    so this wrapper can build ``google.oauth2.credentials.Credentials`` and
    auto-refresh the short-lived access token itself — hence the registry row is
    marked ``auto_refresh=True``.

The credentials dir is ``neo.core.paths.creds_dir()`` and is
overridable via ``NEO_CREDS_DIR`` (the test suite uses this to
isolate from production paths).

GUARDRAIL — draft-first, human-Send only. This wrapper CAN publish a video
live, but (exactly like the Buffer / email / Teams path) the only caller that
runs ``upload_video`` is the card-Send dispatch in neo/web/routes/tasks.py, which
fires only on an explicit human tap of a YouTube draft card. Neo never uploads
on its own; it emits a card and waits.

PROVISIONING: this wrapper only READS the token + flag. They are dropped by the
Google connect flow (Avery taps Connect on the YouTube card / integrations
dashboard and grants the youtube.upload scope). Never written from code here.
"""
from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from neo.core.paths import creds_dir as _paths_creds_dir  # NEO_CREDS_DIR > NEO_DATA > config
from typing import Any, Callable

from neo.core import turn_send
from neo.core.env_guard import assert_can_send



def _creds_dir() -> Path:
    """Credentials dir, honoring the test-only env override. Resolved per call
    (not cached) so a mid-test env override stays effective."""
    return _paths_creds_dir()


# Bare filenames — resolved against _creds_dir() on every access. These match
# the registry row (integrations_registry.py) and the connect-flow persist path.
TOKEN_FILENAME = "oauth_tokens_youtube.json"
FLAG_FILENAME = "google_youtube_enabled.flag"
CONN_SLUG = "google_youtube"

# YouTube's own numeric video categories. 22 = "People & Blogs", the safe
# general-purpose default; 27 = "Education", 28 = "Science & Technology".
DEFAULT_CATEGORY_ID = "22"
# Valid privacy statuses YouTube accepts on videos.insert.
PRIVACY_STATUSES = ("public", "unlisted", "private")


def _token_file() -> Path:
    return _creds_dir() / TOKEN_FILENAME


def _flag_file() -> Path:
    return _creds_dir() / FLAG_FILENAME


class YouTubeDisabled(RuntimeError):
    """Raised when the flag is missing or the token isn't provisioned."""


class YouTubeError(RuntimeError):
    """Raised on an upload / API failure from YouTube."""


class YouTubeAuthError(YouTubeError):
    """Raised when the token can't be refreshed / is unauthorized (401/403)."""


class YouTubeUnsure(YouTubeError):
    """All of the video was handed over and no clear answer came back: it may
    be on YouTube. Uploading again could put it there twice."""


@dataclass
class YouTubeConfig:
    access_token: str
    refresh_token: str | None
    client_id: str | None
    client_secret: str | None
    token_uri: str
    scopes: list[str]
    expires_at: int | None
    account: str | None
    # The file this was read from; a renewed token goes back to the same one.
    path: Path | None = None

    @classmethod
    def load(cls, user: str | None = None) -> "YouTubeConfig":
        """The sign-in ``user`` may publish with: their own, or the
        organization's when its sharing rule allows them. Refused otherwise,
        and when nobody is named."""
        if turn_send.in_turn():
            raise YouTubeDisabled("Neo's task holds no YouTube key. Put the video on a youtube card; "
                                  "the person's Send uploads it")
        from neo.core.connections import (
            CredentialDenied, named_person, resolve_token_file)
        try:
            token_file = resolve_token_file(
                CONN_SLUG, user=named_person(CONN_SLUG, user), action="upload",
                default=_token_file()) or _token_file()
        except CredentialDenied as e:
            raise YouTubeDisabled(str(e)) from e
        flag = token_file.parent / FLAG_FILENAME
        if not flag.exists():
            raise YouTubeDisabled(
                f"YouTube access is not authorized: no google_youtube_enabled.flag "
                f"at {flag}. Connect the organization's YouTube channel from the "
                f"integrations dashboard (or the YouTube connect card) — that grants "
                f"the youtube.upload scope and drops the token + flag."
            )
        if not token_file.exists():
            raise YouTubeDisabled(
                f"{TOKEN_FILENAME} missing at {token_file} — YouTube token not "
                f"provisioned. Complete the /auth/google/connect/google_youtube flow."
            )
        try:
            data = json.loads(token_file.read_text())
        except (OSError, json.JSONDecodeError) as e:
            raise YouTubeDisabled(f"{TOKEN_FILENAME} unreadable: {e}") from e
        access_token = data.get("access_token") or data.get("token") or ""
        if not access_token and not data.get("refresh_token"):
            raise YouTubeDisabled(
                f"{TOKEN_FILENAME} has neither access_token nor refresh_token — "
                f"reconnect the YouTube channel to re-grant."
            )
        scope = data.get("scope") or data.get("scopes") or ""
        scopes = scope.split() if isinstance(scope, str) else list(scope)
        return cls(
            access_token=access_token,
            refresh_token=data.get("refresh_token"),
            client_id=data.get("client_id"),
            client_secret=data.get("client_secret"),
            token_uri=data.get("token_uri") or "https://oauth2.googleapis.com/token",
            scopes=scopes,
            expires_at=data.get("expires_at"),
            account=data.get("account"),
            path=token_file,
        )


class YouTubeClient:
    """Thin YouTube Data API v3 client backed by the connected Google identity.

    Auto-refreshes the short-lived access token on build (persisting the fresh
    token back to the credentials file), so long-running Neo processes never
    hit a stale-token 401 mid-upload.
    """

    def __init__(self, cfg: YouTubeConfig | None = None, *, user: str | None = None):
        self.cfg = cfg or YouTubeConfig.load(user)
        self._service = None

    # ---- credentials / service ---------------------------------------
    def _credentials(self):
        try:
            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request
        except ImportError as e:  # noqa: BLE001
            raise YouTubeError(
                "google-auth / google-api-python-client not installed in the "
                "Neo's venv"
            ) from e

        creds = Credentials(
            token=self.cfg.access_token or None,
            refresh_token=self.cfg.refresh_token,
            token_uri=self.cfg.token_uri,
            client_id=self.cfg.client_id,
            client_secret=self.cfg.client_secret,
            scopes=self.cfg.scopes or None,
        )
        # Proactively refresh when we know (or suspect) the access token is
        # stale: past its stamped expiry, or absent entirely. Google's client
        # would also refresh on a 401, but doing it here lets us persist the
        # fresh token so the NEXT process reuses it instead of re-refreshing.
        now = int(time.time())
        stale = (not self.cfg.access_token) or (
            self.cfg.expires_at is not None and int(self.cfg.expires_at) <= now + 60
        )
        if stale and self.cfg.refresh_token:
            try:
                creds.refresh(Request())
            except Exception as e:  # noqa: BLE001
                raise YouTubeAuthError(
                    f"YouTube token refresh failed: {e} — reconnect the channel"
                ) from e
            self._persist_refreshed(creds)
        return creds

    def _persist_refreshed(self, creds) -> None:
        """Write the freshly-refreshed access token + expiry back to the token
        file (best-effort; a failure here never blocks the upload). Reuses the
        registry's atomic writer so the turn account's read-ACL is preserved."""
        path = self.cfg.path or _token_file()
        try:
            data = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return
        data["access_token"] = creds.token
        if getattr(creds, "expiry", None) is not None:
            data["expires_at"] = int(creds.expiry.timestamp())
        data["issued_at"] = int(time.time())
        data.pop("last_refresh_error", None)
        try:
            from neo.core import integrations_registry as _reg  # type: ignore
            _reg._atomic_write_token(path, data)
        except Exception:  # noqa: BLE001 — fall back to a plain write
            try:
                path.write_text(json.dumps(data, indent=2))
            except OSError:
                pass

    def service(self):
        if self._service is None:
            try:
                from googleapiclient.discovery import build
            except ImportError as e:  # noqa: BLE001
                raise YouTubeError(
                    "googleapiclient not installed in Neo's venv"
                ) from e
            self._service = build(
                "youtube", "v3", credentials=self._credentials(),
                cache_discovery=False,
            )
        return self._service

    # ---- reads --------------------------------------------------------
    def list_channels(self) -> list[dict[str, Any]]:
        """The channel(s) this identity owns — used to verify the connection
        points at the right (Product11) channel before an upload."""
        try:
            resp = self.service().channels().list(
                part="snippet,statistics", mine=True,
            ).execute()
        except Exception as e:  # noqa: BLE001
            raise _wrap_api_error(e)
        out = []
        for it in resp.get("items", []):
            sn = it.get("snippet", {})
            st = it.get("statistics", {})
            out.append({
                "id": it.get("id"),
                "title": sn.get("title"),
                "custom_url": sn.get("customUrl"),
                "subscribers": st.get("subscriberCount"),
                "videos": st.get("videoCount"),
            })
        return out

    # ---- upload (the workflow) ---------------------------------------
    def upload_video(
        self,
        file_path: str | Path,
        title: str,
        description: str = "",
        *,
        tags: list[str] | None = None,
        category_id: str = DEFAULT_CATEGORY_ID,
        privacy_status: str = "public",
        made_for_kids: bool = False,
        progress_cb: Callable[[float], None] | None = None,
    ) -> dict[str, Any]:
        """Resumable-upload a local video file to YouTube.

        Returns ``{"id", "url", "title", "privacy_status"}``. Raises
        ``YouTubeError`` on any failure. ``progress_cb`` (optional) is called
        with a 0..1 float as chunks upload.
        """
        assert_can_send("youtube")
        path = Path(file_path)
        if not path.is_file():
            raise YouTubeError(f"video file not found: {path}")
        if not title or not title.strip():
            raise YouTubeError("a video title is required")
        if privacy_status not in PRIVACY_STATUSES:
            raise YouTubeError(
                f"privacy_status must be one of {PRIVACY_STATUSES}, "
                f"got {privacy_status!r}"
            )
        try:
            from googleapiclient.http import MediaFileUpload
        except ImportError as e:  # noqa: BLE001
            raise YouTubeError("googleapiclient not installed") from e

        body = {
            "snippet": {
                "title": title.strip()[:100],  # YouTube caps titles at 100 chars
                "description": description or "",
                "categoryId": str(category_id),
            },
            "status": {
                "privacyStatus": privacy_status,
                "selfDeclaredMadeForKids": bool(made_for_kids),
            },
        }
        if tags:
            body["snippet"]["tags"] = list(tags)

        media = MediaFileUpload(
            str(path), chunksize=8 * 1024 * 1024, resumable=True,
            mimetype="video/*",
        )
        request = None
        try:
            request = self.service().videos().insert(
                part="snippet,status", body=body, media_body=media,
            )
            response = None
            while response is None:
                status, response = request.next_chunk()
                if status and progress_cb:
                    try:
                        progress_cb(status.progress())
                    except Exception:  # noqa: BLE001 — progress reporting is best-effort
                        pass
        except Exception as e:  # noqa: BLE001
            said = _wrap_api_error(e)
            raise (YouTubeUnsure(str(said)) if _may_be_there(request, media, e) else said) from e

        vid = response.get("id") if isinstance(response, dict) else None
        if not vid:
            raise YouTubeUnsure(f"upload returned no video id: {response}")
        return {
            "id": vid,
            "url": f"https://www.youtube.com/watch?v={vid}",
            "studio_url": f"https://studio.youtube.com/video/{vid}/edit",
            "title": (response.get("snippet") or {}).get("title") or title,
            "privacy_status": (response.get("status") or {}).get(
                "privacyStatus"
            ) or privacy_status,
        }


def _may_be_there(request: Any, media: Any, e: Exception) -> bool:
    """Can the video exist after ``e``? YouTube makes it once it has the last
    piece, so not before that was handed over, and not when the answer to it
    is a clear no. A lost session (404, 410) can be one that was finished."""
    if request is None or request.resumable_uri is None:
        return False
    if request.resumable_progress + media.chunksize() < media.size():
        return False
    status = int(getattr(getattr(e, "resp", None), "status", None) or 0)
    return not 400 <= status < 500 or status in (404, 408, 410)


def _wrap_api_error(e: Exception) -> YouTubeError:
    """Turn a googleapiclient HttpError into a clean YouTubeError, mapping
    auth failures to YouTubeAuthError so callers can prompt a reconnect."""
    status = getattr(getattr(e, "resp", None), "status", None)
    detail = str(e)
    try:
        content = getattr(e, "content", b"")
        if content:
            detail = content.decode(errors="replace")[:400]
    except Exception:  # noqa: BLE001
        pass
    if status in (401, 403):
        return YouTubeAuthError(
            f"YouTube {status}: {detail} — token may be expired or lack the "
            f"youtube.upload scope; reconnect the channel"
        )
    return YouTubeError(f"YouTube API error ({status}): {detail}")


# ---- module-level convenience -----------------------------------------
def list_channels(user: str | None = None) -> list[dict[str, Any]]:
    return YouTubeClient(user=user).list_channels()


def upload_video(file_path: str | Path, title: str, description: str = "", *,
                 user: str | None = None, **kw) -> dict[str, Any]:
    return YouTubeClient(user=user).upload_video(file_path, title, description, **kw)


def _main() -> int:
    """python3 -m neo.domain.youtube — verify the token loads + show the channel."""
    from neo.core.connections import command_line_person
    cfg = YouTubeConfig.load(command_line_person())
    print(f"OK: YouTube config loaded (account={cfg.account}, "
          f"scopes={len(cfg.scopes)}, refresh_token={'yes' if cfg.refresh_token else 'no'})")
    try:
        chans = YouTubeClient(cfg).list_channels()
    except YouTubeError as e:
        print(f"  channel lookup failed: {e}")
        return 1
    for c in chans:
        print(f"  channel: {c['title']} ({c['id']}) — {c.get('subscribers')} subs, "
              f"{c.get('videos')} videos")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
