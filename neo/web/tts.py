"""Text-to-speech for the Neo web app's play-back button.

The web thread view puts a play button on Neo's replies; tapping it POSTs the
message text here and gets back an MP3 to play. We call ElevenLabs'
text-to-speech endpoint directly over HTTPS — the SAME voice the phone agent
speaks with (``neo/channels/voice/server.py``), so Neo sounds identical on a call
and in the app. Same in-process, no-MCP shape as ``transcribe.py`` (the
matching speech-to-text half of the web voice surface).

Messages are Markdown; ElevenLabs reads its input literally, so
``speakable_text`` first strips the syntax down to what a person would say —
link labels instead of URLs, no code fences, no table pipes.
"""
from __future__ import annotations

import asyncio
import base64
import logging
import os
import re
import secrets
import time
from pathlib import Path
from typing import AsyncIterator, Callable

import httpx

log = logging.getLogger(__name__)

REPO = Path(__file__).resolve().parent.parent.parent

# The phone agent's Neo voice (neo/channels/voice/server.py's default) — one voice
# across surfaces is the point, so the fallback chain ends on the same id.
_DEFAULT_VOICE_ID = "pFZP5JQG7iQjIQuC4Bku"
_DEFAULT_MODEL = "eleven_turbo_v2_5"

# Cost/latency cap. ElevenLabs accepts far more, but a reply longer than this
# isn't a listening experience — synthesize the head and stop cleanly.
MAX_TTS_CHARS = 4000


def _env_from_file(name: str, env_path: Path) -> str | None:
    try:
        for line in env_path.read_text().splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


def _eleven_key() -> str | None:
    """ElevenLabs API key: env first, else the phone agent's voice-pipecat/.env
    (the web app runs as root and can read it — same pattern as ``_deepgram_key``)."""
    key = os.environ.get("ELEVENLABS_API_KEY")
    if key:
        return key
    return _env_from_file("ELEVENLABS_API_KEY", REPO / "voice-pipecat" / ".env")


def _voice_id() -> str:
    vid = os.environ.get("ELEVENLABS_VOICE_ID")
    if vid:
        return vid
    return (
        _env_from_file("ELEVENLABS_VOICE_ID", REPO / "voice-pipecat" / ".env")
        or _DEFAULT_VOICE_ID
    )


_CODE_FENCE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`]*)`")
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_HEADING = re.compile(r"^#{1,6}\s+", re.MULTILINE)
_EMPHASIS = re.compile(r"(\*{1,3}|_{1,3})(\S(?:.*?\S)?)\1")
_STRIKE = re.compile(r"~~(.*?)~~")
_TABLE_RULE = re.compile(r"^\s*\|?[\s:|-]+\|[\s:|-]*$", re.MULTILINE)
_BLOCKQUOTE = re.compile(r"^\s*>\s?", re.MULTILINE)
_LIST_MARK = re.compile(r"^(\s*)[-*+]\s+", re.MULTILINE)
_HRULE = re.compile(r"^\s*([-*_]\s*){3,}$", re.MULTILINE)
_BARE_URL = re.compile(r"https?://\S+")


def speakable_text(markdown: str) -> str:
    """Markdown → what a voice should actually say.

    Code blocks are skipped with a spoken placeholder (reading source aloud is
    noise); links speak their label; URLs with no label speak as "a link";
    table/format syntax is dropped. The result is capped at MAX_TTS_CHARS on a
    sentence boundary where possible.
    """
    text = markdown or ""
    text = _CODE_FENCE.sub(" Code block omitted. ", text)
    text = _IMAGE.sub("", text)
    text = _LINK.sub(r"\1", text)
    text = _INLINE_CODE.sub(r"\1", text)
    text = _TABLE_RULE.sub("", text)
    text = text.replace("|", ", ")
    text = _HEADING.sub("", text)
    text = _BLOCKQUOTE.sub("", text)
    text = _HRULE.sub("", text)
    text = _LIST_MARK.sub(r"\1", text)
    text = _EMPHASIS.sub(r"\2", text)
    text = _STRIKE.sub(r"\1", text)
    text = _BARE_URL.sub("a link", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if len(text) > MAX_TTS_CHARS:
        cut = text.rfind(". ", 0, MAX_TTS_CHARS)
        text = text[: cut + 1] if cut > 0 else text[:MAX_TTS_CHARS]
    return text


# --- short-lived audio stash -------------------------------------------------
# The app's CSP is `default-src 'self'` with no media-src, so a media element
# may only load SAME-ORIGIN URLs — blob: and data: sources are refused by the
# browser (iOS Safari included; that was the "fetch 200s but no
# sound"). So the SPA no longer plays a fetched blob: POST /api/tts stashes
# the MP3 here and returns a same-origin GET URL the <audio> element is
# allowed to play. Entries are small (64kbps MP3, ≤4000 chars of speech) and
# the browser caches the GET privately, so a short TTL is plenty.
#
# OWNER-BOUND (voice design, P3): each entry remembers the email
# that created it, and a lookup by anyone else is a miss (the route 404s) —
# a key that leaks into a log, a recording or a shared screen no longer
# replays someone else's audio to whoever holds a session.
_STASH: dict[str, tuple[bytes, float, str | None]] = {}
STASH_TTL_SECS = 15 * 60
STASH_MAX = 64


def _owner(owner: str | None) -> str | None:
    o = (owner or "").strip().lower()
    return o or None


def _owner_ok(entry_owner: str | None, owner: str | None) -> bool:
    """An owned entry is visible only to that owner; an unowned one (internal
    callers, tests) to anyone who holds the key."""
    return entry_owner is None or entry_owner == _owner(owner)


def stash_audio(audio: bytes, now: float | None = None, *, owner: str | None = None,
                key: str | None = None) -> str:
    """Park synthesized audio and return its opaque one-use-URL key. ``owner``
    binds the entry to the email that made it (see above)."""
    t = time.monotonic() if now is None else now
    expired = [k for k, (_, exp, _o) in _STASH.items() if exp <= t]
    for k in expired:
        _STASH.pop(k, None)
    while len(_STASH) >= STASH_MAX:
        _STASH.pop(next(iter(_STASH)))  # oldest insertion first
    key = key or secrets.token_urlsafe(16)
    _STASH[key] = (audio, t + STASH_TTL_SECS, _owner(owner))
    return key


def stashed_audio(key: str, now: float | None = None, *,
                  owner: str | None = None) -> bytes | None:
    """The stashed audio for ``key``, or None when unknown, expired, or
    owned by someone other than ``owner``."""
    t = time.monotonic() if now is None else now
    entry = _STASH.get(key)
    if not entry:
        return None
    audio, exp, entry_owner = entry
    if exp <= t:
        _STASH.pop(key, None)
        return None
    if not _owner_ok(entry_owner, owner):
        return None
    return audio


# --- streaming TTS relay (voice design, P3 / gap G3) --------------
# /with-timestamps synthesizes a whole paragraph before a byte comes back.
# The streaming endpoint returns MP3 as it is synthesized, so the first word
# can sound while the rest is still being made. POST /api/tts/stream
# registers the text here and STARTS the upstream request at once; the
# same-origin GET /api/tts/stream/<key> (CSP: no blob:) relays the bytes as
# they arrive. Every GET of a key reads ONE shared buffer — Safari's media
# element probes then re-requests, and neither may bill a second synthesis.
# When the stream completes, the whole clip is also stashed under the same
# key (owner-bound), so replays and the debug recorder find it like any clip.
#
# OFF BY DEFAULT: the endpoint shape (POST /v1/text-to-speech/{voice}/stream,
# chunked audio/mpeg) is confirmed by the pipecat dependency's ElevenLabs HTTP
# service, not by code or docs in this repo. Turn it on with NEO_TTS_STREAM=1
# (ECHO_TTS_STREAM also read). Off, POST /api/tts/stream answers exactly like
# POST /api/tts {timestamps, as_url}, so the client has one path either way.
STREAM_TTL_SECS = 5 * 60
STREAM_MAX = 32
STREAM_MAX_BYTES = 8 * 1024 * 1024


def stream_enabled() -> bool:
    from neo.core.config import setting
    return (setting("TTS_STREAM") or "").strip().lower() in ("1", "true", "yes", "on")


class _StreamJob:
    __slots__ = ("text", "owner", "exp", "buf", "done", "err", "changed", "task")

    def __init__(self, text: str, owner: str | None, exp: float):
        self.text = text
        self.owner = owner
        self.exp = exp
        self.buf = bytearray()
        self.done = False
        self.err: str | None = None
        self.changed = asyncio.Event()
        self.task: asyncio.Task | None = None

    def _wake(self) -> None:
        old, self.changed = self.changed, asyncio.Event()
        old.set()


_STREAMS: dict[str, _StreamJob] = {}

# (text) -> async iterator of MP3 bytes. Split out so tests inject a fake
# upstream; the real one is _eleven_stream.
StreamOpener = Callable[[str], AsyncIterator[bytes]]


async def _eleven_stream(text: str) -> AsyncIterator[bytes]:
    key = _eleven_key()
    if not key:
        raise RuntimeError("tts_unconfigured")
    model = os.environ.get("ELEVENLABS_TTS_MODEL", _DEFAULT_MODEL)
    url = (
        f"https://api.elevenlabs.io/v1/text-to-speech/{_voice_id()}/stream"
        "?output_format=mp3_44100_64"
    )
    body = {
        "text": text,
        "model_id": model,
        "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
    }
    async with httpx.AsyncClient(timeout=60) as client:
        async with client.stream(
            "POST", url, json=body,
            headers={"xi-api-key": key, "Content-Type": "application/json",
                     "Accept": "audio/mpeg"},
        ) as resp:
            resp.raise_for_status()
            async for chunk in resp.aiter_bytes():
                if chunk:
                    yield chunk


async def _fill(key: str, job: _StreamJob, opener: StreamOpener) -> None:
    try:
        async for chunk in opener(job.text):
            if len(job.buf) + len(chunk) > STREAM_MAX_BYTES:
                break
            job.buf += chunk
            job._wake()
        if not job.buf:
            job.err = "tts_failed"
    except Exception as e:  # noqa: BLE001 — a dead upstream ends the clip, never the app
        # Class only: an httpx error string can carry the request URL/headers.
        log.info("tts stream: upstream ended (%s)", type(e).__name__)
        if not job.buf:
            job.err = "tts_failed"
    finally:
        job.done = True
        if job.buf and not job.err:
            stash_audio(bytes(job.buf), owner=job.owner, key=key)
        job._wake()


def start_stream(text: str, owner: str | None, opener: StreamOpener | None = None,
                 now: float | None = None) -> str:
    """Register ``text`` (already speakable) for streaming, start synthesizing
    it NOW, and return the key its GET reads. Needs a running event loop."""
    t = time.monotonic() if now is None else now
    for k in [k for k, j in _STREAMS.items() if j.exp <= t]:
        _STREAMS.pop(k, None)
    while len(_STREAMS) >= STREAM_MAX:
        _STREAMS.pop(next(iter(_STREAMS)))
    key = secrets.token_urlsafe(16)
    job = _StreamJob(text, _owner(owner), t + STREAM_TTL_SECS)
    _STREAMS[key] = job
    job.task = asyncio.get_running_loop().create_task(_fill(key, job, opener or _eleven_stream))
    return key


def stream_job(key: str, owner: str | None, now: float | None = None) -> _StreamJob | None:
    """The live stream behind ``key`` for this ``owner``, else None (unknown,
    expired, or someone else's — all the same 404 to the route)."""
    t = time.monotonic() if now is None else now
    job = _STREAMS.get(key)
    if job is None:
        return None
    if job.exp <= t:
        _STREAMS.pop(key, None)
        return None
    if not _owner_ok(job.owner, owner):
        return None
    return job


async def first_bytes(job: _StreamJob) -> str | None:
    """Wait until the stream has audio or has ended; the error code when it
    ended with none (so the route can 502 instead of serving silence)."""
    while not job.buf and not job.done:
        ev = job.changed
        if job.buf or job.done:
            break
        await ev.wait()
    return job.err if not job.buf else None


async def read_stream(job: _StreamJob) -> AsyncIterator[bytes]:
    """Every byte of the clip from the start, as it arrives, until it ends."""
    pos = 0
    while True:
        if pos < len(job.buf):
            chunk = bytes(job.buf[pos:])
            pos += len(chunk)
            yield chunk
            continue
        if job.done:
            return
        ev = job.changed
        if pos < len(job.buf) or job.done:
            continue
        await ev.wait()


async def synthesize(text: str) -> tuple[bytes, str | None]:
    """Synthesize ``text`` to MP3 bytes via ElevenLabs.

    Returns ``(mp3_bytes, None)`` on success, or ``(b"", err)`` where err is
    ``"tts_unconfigured"`` (no key) or ``"tts_failed"`` (any request error).
    Callers pass ALREADY-speakable text (run ``speakable_text`` first).
    """
    key = _eleven_key()
    if not key:
        return b"", "tts_unconfigured"
    if not text.strip():
        return b"", "tts_failed"
    model = os.environ.get("ELEVENLABS_TTS_MODEL", _DEFAULT_MODEL)
    url = (
        f"https://api.elevenlabs.io/v1/text-to-speech/{_voice_id()}"
        "?output_format=mp3_44100_64"
    )
    body = {
        "text": text,
        "model_id": model,
        "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
    }
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                url,
                headers={
                    "xi-api-key": key,
                    "Content-Type": "application/json",
                    "Accept": "audio/mpeg",
                },
                json=body,
            )
            resp.raise_for_status()
            audio = resp.content
        if not audio:
            return b"", "tts_failed"
        return audio, None
    except Exception:  # noqa: BLE001 — any failure degrades to a clean error code
        return b"", "tts_failed"


async def synthesize_with_timestamps(text: str) -> tuple[bytes, dict | None, str | None]:
    """Like ``synthesize`` but via ElevenLabs' ``/with-timestamps`` endpoint, so
    the SPA can highlight the word being read.

    Returns ``(mp3_bytes, alignment, None)`` where ``alignment`` is the compact
    ``{"chars": str, "starts": [seconds, ...]}`` (one start per character of
    the text ElevenLabs spoke) or None when the response carried none. On ANY
    failure of this endpoint it falls back to plain ``synthesize`` and returns
    ``(audio, None, err)`` from that — a highlight is never worth a silent
    reply; the SPA estimates word times from the clip length instead.
    """
    key = _eleven_key()
    if not key:
        return b"", None, "tts_unconfigured"
    if not text.strip():
        return b"", None, "tts_failed"
    model = os.environ.get("ELEVENLABS_TTS_MODEL", _DEFAULT_MODEL)
    url = (
        f"https://api.elevenlabs.io/v1/text-to-speech/{_voice_id()}/with-timestamps"
        "?output_format=mp3_44100_64"
    )
    body = {
        "text": text,
        "model_id": model,
        "voice_settings": {"stability": 0.5, "similarity_boost": 0.75},
    }
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                url,
                headers={
                    "xi-api-key": key,
                    "Content-Type": "application/json",
                    "Accept": "application/json",
                },
                json=body,
            )
            resp.raise_for_status()
            data = resp.json()
        audio = base64.b64decode(data.get("audio_base64") or "")
        if not audio:
            raise ValueError("no audio")
        return audio, compact_alignment(data.get("alignment")), None
    except Exception:  # noqa: BLE001 — degrade to the plain endpoint
        audio, err = await synthesize(text)
        return audio, None, err


def compact_alignment(al: object) -> dict | None:
    """ElevenLabs' ``{characters: [...], character_start_times_seconds: [...]}``
    → ``{"chars": "...", "starts": [...]}`` (ms precision), or None when it is
    missing or malformed (lengths disagree, a non-string character)."""
    if not isinstance(al, dict):
        return None
    chars = al.get("characters")
    starts = al.get("character_start_times_seconds")
    if not isinstance(chars, list) or not isinstance(starts, list):
        return None
    if not chars or len(chars) != len(starts):
        return None
    if not all(isinstance(c, str) and len(c) == 1 for c in chars):
        return None
    try:
        out = [round(float(t), 3) for t in starts]
    except (TypeError, ValueError):
        return None
    return {"chars": "".join(chars), "starts": out}
