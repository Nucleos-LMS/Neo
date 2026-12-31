"""Hands-free SESSION RECORDER storage.

"Could you record every session, audio and the video of what's happening, so
you hear my mic and what you're saying back, and then debug them - just on my
account." Hands-free bugs (self-interruption on speaker, cards failing, task
jumps failing) do not reproduce from code, so the SPA records what actually
happened and Neo reads it back afterwards with ``tools/voice_session.py``.

This module is the ONE place the on-disk layout lives, shared by the upload
route (``neo/web/routes/voice_sessions.py``) and the reader CLI:

    <root>/<email>/<session-id>/
        meta.json         first/last upload, user agent, counts
        events.jsonl      timeline (one JSON object per line, ``t`` = epoch ms)
        snapshots.jsonl   sanitized DOM snapshots ({t, reason, html, w, h})
        mic/<seq>-<t>.<ext>     MediaRecorder chunks of the hands-free mic
        tts/<clip>-<t>.<ext>    every TTS clip Neo played

PRIVACY: recordings hold the voices of whoever is near the user. Same rule as
voice-pipecat/recordings — outside the repo, never committed, never sent off
the box. Dirs are 0700, files 0600. Sessions older than RETENTION_DAYS are
purged (opportunistically by the upload route, and by ``voice_session.py
purge``).
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from neo.core.config import env_get

log = logging.getLogger("neo.voice_sessions")

RETENTION_DAYS = 14
# Per-request caps. A mic chunk is ~10s of opus (~20-60 KB) and a TTS clip a
# few hundred KB; 8 MB is generous without letting one POST fill the disk.
MAX_BLOB_BYTES = 8 * 1024 * 1024
MAX_EVENTS_BYTES = 4 * 1024 * 1024
# Per-session ceiling — a hands-free session left running all day stops
# recording rather than eating the disk (a /tmp leak once filled root).
MAX_SESSION_BYTES = 600 * 1024 * 1024
# Per-user ceiling across every kept session.
MAX_USER_BYTES = 4 * 1024 * 1024 * 1024

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
CLIP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_EMAIL_SAFE_RE = re.compile(r"[^a-z0-9@._+-]")

# Container types MediaRecorder / the TTS endpoint actually produce.
_EXT_BY_MIME = {
    "audio/webm": "webm",
    "audio/ogg": "ogg",
    "audio/mp4": "m4a",
    "audio/aac": "aac",
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/wav": "wav",
    "audio/x-wav": "wav",
    "video/webm": "webm",
    "video/mp4": "m4a",
}

# Belt-and-braces scrub of anything token-shaped that slipped past the
# client's sanitizer: signed attachment links, turn tokens, bearer headers.
_SCRUB_RES = (
    (re.compile(r"([?&](?:sig|token|access_token|code|key)=)[^&\"'\s<>]+", re.I), r"\1[redacted]"),
    (re.compile(r"(X-(?:Neo|Echo)-Turn-Token[\"']?\s*[:=]\s*[\"']?)[^\"'\s,}]+", re.I), r"\1[redacted]"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]{12,}", re.I), r"\1[redacted]"),
    (re.compile(r"\b(?:sk-ant-|xox[abpr]-|ghp_|gho_|github_pat_)[A-Za-z0-9_-]{8,}"), "[redacted]"),
)


def scrub(text: str) -> str:
    for rx, rep in _SCRUB_RES:
        text = rx.sub(rep, text)
    return text


def root_dir() -> Path:
    """NEO_VOICE_SESSIONS_DIR / ECHO_VOICE_SESSIONS_DIR > $NEO_DATA/
    voice-sessions (paths.data(); outside the code tree)."""
    try:
        from neo.core.config import setting
        v = (setting("VOICE_SESSIONS_DIR", "") or "").strip()
    except Exception:  # noqa: BLE001 — bare-module callers
        v = (env_get("NEO_VOICE_SESSIONS_DIR") or "").strip()
    if v:
        return Path(v)
    from neo.core import paths
    return paths.data() / "voice-sessions"


def email_dirname(email: str) -> str:
    e = (email or "").strip().lower()
    safe = _EMAIL_SAFE_RE.sub("_", e).strip(".")
    if not safe or "/" in safe or safe in (".", ".."):
        raise ValueError("bad email")
    return safe[:200]


def ext_for(mime: str) -> str:
    base = (mime or "").split(";", 1)[0].strip().lower()
    return _EXT_BY_MIME.get(base, "bin")


def _mkdir_private(p: Path) -> None:
    p.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(p, 0o700)
    except OSError:
        pass


def _write_private(path: Path, data: bytes, *, append: bool = False) -> None:
    flags = os.O_WRONLY | os.O_CREAT | (os.O_APPEND if append else os.O_TRUNC)
    fd = os.open(str(path), flags, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def dir_bytes(p: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(p):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


class QuotaExceeded(Exception):
    pass


class SessionStore:
    """Disk writer for ONE user's sessions. The route checks the opt-in; this
    class only enforces layout, caps and file modes."""

    def __init__(self, email: str, root: Path | None = None):
        self.email = (email or "").strip().lower()
        self.root = Path(root) if root else root_dir()
        self.user_dir = self.root / email_dirname(self.email)

    def session_dir(self, session_id: str) -> Path:
        if not SESSION_ID_RE.match(session_id or ""):
            raise ValueError("bad session id")
        return self.user_dir / session_id

    def _ensure(self, session_id: str) -> Path:
        _mkdir_private(self.root)
        _mkdir_private(self.user_dir)
        sd = self.session_dir(session_id)
        _mkdir_private(sd)
        return sd

    def _check_quota(self, sd: Path, incoming: int) -> None:
        if dir_bytes(sd) + incoming > MAX_SESSION_BYTES:
            raise QuotaExceeded("session")
        if dir_bytes(self.user_dir) + incoming > MAX_USER_BYTES:
            raise QuotaExceeded("user")

    def _touch_meta(self, sd: Path, session_id: str, meta: dict | None,
                    *, now: float, add: dict | None = None) -> None:
        mp = sd / "meta.json"
        cur: dict = {}
        if mp.exists():
            try:
                cur = json.loads(mp.read_text())
            except (OSError, ValueError):
                cur = {}
        if not cur:
            cur = {"session_id": session_id, "email": self.email,
                   "created_at": int(now * 1000)}
        if isinstance(meta, dict):
            for k in ("user_agent", "started_at", "task", "app_version",
                      "mic_mime", "platform"):
                if k in meta and meta[k] is not None:
                    cur[k] = scrub(str(meta[k]))[:500] if isinstance(meta[k], str) else meta[k]
        counts = cur.setdefault("counts", {})
        for k, v in (add or {}).items():
            counts[k] = int(counts.get(k, 0)) + int(v)
        cur["last_upload_at"] = int(now * 1000)
        _write_private(mp, json.dumps(cur, indent=1).encode())

    def append_batch(self, session_id: str, body: dict, *,
                     now: float | None = None) -> dict:
        """events + snapshots, appended as JSONL. Returns accepted counts."""
        now = time.time() if now is None else now
        sd = self._ensure(session_id)
        events = body.get("events") if isinstance(body.get("events"), list) else []
        snaps = body.get("snapshots") if isinstance(body.get("snapshots"), list) else []
        ev_lines = [scrub(json.dumps(e, separators=(",", ":"), default=str))
                    for e in events if isinstance(e, dict)]
        sn_lines = [scrub(json.dumps(s, separators=(",", ":"), default=str))
                    for s in snaps if isinstance(s, dict)]
        payload_len = sum(len(x) + 1 for x in ev_lines + sn_lines)
        self._check_quota(sd, payload_len)
        if ev_lines:
            _write_private(sd / "events.jsonl",
                           ("\n".join(ev_lines) + "\n").encode(), append=True)
        if sn_lines:
            _write_private(sd / "snapshots.jsonl",
                           ("\n".join(sn_lines) + "\n").encode(), append=True)
        self._touch_meta(sd, session_id, body.get("meta"), now=now,
                         add={"events": len(ev_lines), "snapshots": len(sn_lines)})
        return {"events": len(ev_lines), "snapshots": len(sn_lines)}

    def save_blob(self, session_id: str, kind: str, data: bytes, *,
                  mime: str, t: int, seq: int | None = None,
                  clip: str | None = None, now: float | None = None) -> str:
        """One mic chunk or TTS clip. Filenames are built here from validated
        integers/ids only — nothing client-supplied reaches the path raw."""
        now = time.time() if now is None else now
        if kind not in ("mic", "tts"):
            raise ValueError("bad kind")
        if len(data) > MAX_BLOB_BYTES:
            raise QuotaExceeded("blob")
        sd = self._ensure(session_id)
        self._check_quota(sd, len(data))
        sub = sd / kind
        _mkdir_private(sub)
        ext = ext_for(mime)
        if kind == "mic":
            name = f"{int(seq or 0):06d}-{int(t)}.{ext}"
        else:
            cid = clip if (clip and CLIP_ID_RE.match(clip)) else "clip"
            name = f"{cid}-{int(t)}.{ext}"
        _write_private(sub / name, data)
        self._touch_meta(sd, session_id, None, now=now, add={kind: 1})
        return name


    def has_clip(self, session_id: str, clip: str) -> bool:
        sub = self.session_dir(session_id) / "tts"
        return sub.is_dir() and any(p.name.startswith(clip + "-") for p in sub.iterdir())


def clip_id_for_key(key: str) -> str:
    """A TTS stash key is a short-lived capability URL; the file name keeps
    only a hash of it (stable, so a replayed paragraph is stored once)."""
    import hashlib
    return "tts_" + hashlib.sha256((key or "").encode()).hexdigest()[:16]


def _newest(sd: Path) -> float:
    """When the last thing was recorded. What tools/voice_session.py makes
    from a recording (render/) does not count: looking at one must not keep
    it longer."""
    newest = 0.0
    for r, dirs, files in os.walk(sd):
        if Path(r) == sd and "render" in dirs:
            dirs.remove("render")
        for f in files:
            try:
                newest = max(newest, os.path.getmtime(os.path.join(r, f)))
            except OSError:
                pass
    return newest or sd.stat().st_mtime


def _purge_roots() -> list[Path]:
    """The app's recordings, and the copies ``voice_session.py pull`` makes."""
    from neo.core import paths
    return list(dict.fromkeys([root_dir(), Path(paths.service_home()) / "voice-sessions"]))


def purge_expired(root: Path | None = None, *, days: int = RETENTION_DAYS,
                  now: float | None = None) -> list[str]:
    """Remove session dirs whose newest file is older than ``days``. Returns
    the removed paths (relative to root): only what is really gone. One that
    cannot be read or removed is logged and does not keep the others."""
    root = Path(root) if root else root_dir()
    now = time.time() if now is None else now
    cutoff = now - days * 86400
    removed: list[str] = []
    if not root.is_dir():
        return removed
    for udir in list(root.iterdir()):
        try:
            if udir.is_symlink() or not udir.is_dir():
                continue
            sessions = list(udir.iterdir())
        except OSError as e:
            log.error("voice recordings: cannot look into a folder: %s", type(e).__name__)
            continue
        for sd in sessions:
            try:
                if sd.is_symlink() or not sd.is_dir() or _newest(sd) >= cutoff:
                    continue
                shutil.rmtree(sd)
            except FileNotFoundError:
                if sd.exists():
                    continue        # half gone: the next pass takes the rest
            except OSError as e:
                log.error("voice recordings: an expired one could not be removed: %s",
                          type(e).__name__)
                continue
            removed.append(f"{udir.name}/{sd.name}")
    return removed


_last_purge = [0.0]


def maybe_purge(root: Path | None = None, *, every_secs: int = 3600) -> int:
    """At most once an hour per process. The app's sweep loop calls it, so a
    recording goes when it is due and not when the next one arrives; the
    upload route calls it too. Returns how many went."""
    now = time.time()
    if 0 <= now - _last_purge[0] < every_secs:
        return 0
    _last_purge[0] = now
    gone = 0
    for r in [root] if root else _purge_roots():
        try:
            gone += len(purge_expired(r, now=now))
        except Exception:  # noqa: BLE001 — retention must never 500 an upload
            log.exception("voice recordings: removing expired ones failed")
    return gone


def enabled_for(store, email: str) -> bool:
    """The server-side opt-in check (never trust the client's own flag)."""
    if not email:
        return False
    base = getattr(store, "_base", store)
    try:
        return bool((base.get_user_settings(email) or {}).get("voice_debug_recording"))
    except Exception:  # noqa: BLE001 — fail CLOSED
        return False
