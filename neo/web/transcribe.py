"""Speech-to-text for the Neo web app's voice composer.

The web composer records a short audio clip (webm/opus on desktop Chrome/
Firefox, mp4/aac on iOS Safari) and POSTs the raw bytes here to be turned into
text the user can then edit + send. We call Deepgram's prerecorded endpoint
directly over HTTPS — no MCP/tools needed — so it runs fine in-process under
The web app (same shape as ``task_search.py``'s direct Anthropic call).

Deepgram auto-detects the container/codec from the byte stream, so both the
webm/opus and mp4/aac clips the browser produces work with NO transcoding.

The same path backs the live-subtitles page (``/static/subtitles/``), which
feeds it 5-second foreign-language clips — hence the optional ``language``
argument. nova-3 is English-only, so any non-English request drops to nova-2,
which carries the broad language roster (Italian included).
"""
from __future__ import annotations

import os
import re
from pathlib import Path

import httpx

REPO = Path(__file__).resolve().parent.parent.parent

_DEEPGRAM_URL = (
    "https://api.deepgram.com/v1/listen"
    "?model=nova-3&smart_format=true&punctuate=true"
)

# BCP-47-ish: "it", "pt-BR". Anything else is refused rather than pasted into
# the query string — the language lands in a URL we build, so it never gets to
# be free-form caller input.
_LANG_RE = re.compile(r"^[a-z]{2}(-[A-Z]{2})?$")


def _listen_url(language: str | None) -> str:
    """Deepgram prerecorded URL for ``language`` (None/"en" → the default)."""
    if not language or language == "en" or not _LANG_RE.match(language):
        return _DEEPGRAM_URL
    return (
        "https://api.deepgram.com/v1/listen"
        f"?model=nova-2&language={language}&smart_format=true&punctuate=true"
    )


def _deepgram_key() -> str | None:
    """Deepgram API key: env first, else the phone agent's voice-pipecat/.env.

    The web app runs as root, so it can read voice-pipecat/.env where the phone
    agent keeps DEEPGRAM_API_KEY. Same env-then-.env-file pattern
    ``task_search._api_key`` uses for the Anthropic key."""
    key = os.environ.get("DEEPGRAM_API_KEY")
    if key:
        return key
    try:
        for line in (REPO / "voice-pipecat" / ".env").read_text().splitlines():
            if line.startswith("DEEPGRAM_API_KEY="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    except OSError:
        pass
    return None


async def transcribe_audio(
    audio: bytes, content_type: str, language: str | None = None,
) -> tuple[str, str | None]:
    """Transcribe raw audio bytes via Deepgram prerecorded.

    Returns ``(text, None)`` on success, or ``("", err)`` where err is
    ``"stt_unconfigured"`` (no key) or ``"stt_failed"`` (any request/parse
    error). ``content_type`` is passed straight through so Deepgram can detect
    the container (audio/webm, audio/mp4, ...). ``language`` is a BCP-47 code
    ("it"); omit it for the English default."""
    key = _deepgram_key()
    if not key:
        return "", "stt_unconfigured"
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                _listen_url(language),
                headers={
                    "Authorization": f"Token {key}",
                    "Content-Type": content_type,
                },
                content=audio,
            )
            resp.raise_for_status()
            data = resp.json()
        text = data["results"]["channels"][0]["alternatives"][0]["transcript"]
        return text.strip(), None
    except Exception:  # noqa: BLE001 — any failure degrades to a clean error code
        return "", "stt_failed"
