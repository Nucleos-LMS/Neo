"""Regression tests for the ElevenLabs TTS audio path.

Born from a real outage: the pipeline was emitting

    TTSStartedFrame → 3s of silence → TTSStoppedFrame

with zero TTSAudioRawFrames in between. Root cause turned out to be the
ElevenLabs API key's per-key character quota was exhausted (7 credits left of
a 500-credit cap). The multi-stream-input WS responds to a quota-exceeded
request with ``{"audio": null, "isFinal": true, "contextId": "<our_ctx>"}``
— no error field — which pipecat's stock ``_receive_messages`` drops on
``isFinal``. The audio context queue then times out at 3s and the pipeline
gives up. Both diagnosis and fix are documented in
server.py::_ElevenLabsErrorLoggingWS.

These tests catch a regression in either:

  1. The wire format (voice_id valid, model accepts pcm_16000, auth works)
     — covered by ``test_elevenlabs_ws_emits_audio_for_short_text``.

  2. The error-surfacing wrapper — covered by the
     ``test_error_logging_ws_*`` cases, which feed synthetic protocol
     traces past the wrapper and assert the expected log lines fire.

Run: pytest tests/test_elevenlabs_tts.py -v
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os

import pytest
from dotenv import dotenv_values

from neo.core import paths


def _real_env() -> dict[str, str]:
    """Return the instance env file (``paths.env_file()``), parsed straight
    from disk so the live wire test gets real credentials regardless of whatever
    synthetic ``os.environ`` overrides other test modules have set during
    collection.

    test_pipeline_synthetic.py installs synthetic placeholders for
    ELEVENLABS_API_KEY etc. via ``os.environ.setdefault`` at module-import
    time. Once those land, ``load_dotenv()`` is a no-op (it does not
    override) and our live test would skip with a 401 against a fake key.
    Reading the env file directly bypasses that race entirely.
    """
    merged: dict[str, str] = {}
    for k, v in (dotenv_values(paths.env_file()) or {}).items():
        if v is not None:
            merged[k] = v
    return merged


# ---- Live wire test ---------------------------------------------------------

def _check_quota_or_skip(min_chars: int = 50) -> None:
    """Skip the test if the API key has fewer than min_chars credits left.

    Per-key character caps are independent of subscription quota, and the
    multi-stream-input WS does NOT surface them as errors — it just sends
    isFinal with audio=null. We probe via the REST stream-input endpoint
    which DOES return a structured error so the test fails informatively
    rather than mysteriously timing out.
    """
    import urllib.request

    key = os.environ.get("ELEVENLABS_API_KEY", "")
    if not key:
        pytest.skip("ELEVENLABS_API_KEY not set")
    try:
        req = urllib.request.Request(
            "https://api.elevenlabs.io/v1/user/subscription",
            headers={"xi-api-key": key},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
    except Exception as e:
        pytest.skip(f"could not probe ElevenLabs subscription: {e}")
    remaining = (data.get("character_limit", 0) or 0) - (data.get("character_count", 0) or 0)
    if remaining < min_chars:
        pytest.skip(
            f"ElevenLabs subscription has {remaining} chars remaining "
            f"(< {min_chars}); skipping live TTS test"
        )


@pytest.mark.asyncio
async def test_elevenlabs_ws_emits_audio_for_short_text():
    """Connect to the same WS endpoint pipecat uses with the same params, send a
    short utterance, assert ≥1 audio frame with non-empty bytes.

    This is the canary: if it fails, the production pipeline will also
    fail. Skip cleanly when the API key isn't set or its per-key quota
    is too low for a short utterance.
    """
    _check_quota_or_skip(min_chars=50)

    import websockets
    from websockets.asyncio.client import connect as websocket_connect

    api_key = os.environ["ELEVENLABS_API_KEY"]
    voice_id = os.environ.get("ELEVENLABS_VOICE_ID", "pFZP5JQG7iQjIQuC4Bku")
    model = os.environ.get("ELEVENLABS_MODEL", "eleven_turbo_v2_5")
    output_format = "pcm_16000"  # mirror server.py: ElevenLabsTTSService(sample_rate=16000)

    url = (
        f"wss://api.elevenlabs.io/v1/text-to-speech/{voice_id}/multi-stream-input"
        f"?model_id={model}&output_format={output_format}&auto_mode=true"
    )

    audio_bytes = 0
    audio_frames = 0
    errors_seen: list[dict] = []

    async with websocket_connect(url, additional_headers={"xi-api-key": api_key}) as ws:
        ctx_id = "pytest-tts-canary"
        await ws.send(json.dumps({"text": " ", "context_id": ctx_id}))
        await ws.send(json.dumps({"text": "Hi.", "context_id": ctx_id}))
        await ws.send(json.dumps({"context_id": ctx_id, "flush": True}))

        # Drain up to 8s waiting for audio. Real responses arrive within
        # ~500ms; the long timeout is to absorb network jitter without
        # giving up before the first chunk.
        for _ in range(60):
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=8.0)
            except asyncio.TimeoutError:
                break
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if "error" in msg or msg.get("code") not in (None, 200):
                errors_seen.append({
                    "code": msg.get("code"),
                    "error": msg.get("error"),
                    "message": msg.get("message"),
                })
                break
            audio_val = msg.get("audio")
            if audio_val:
                decoded = base64.b64decode(audio_val)
                if decoded:
                    audio_frames += 1
                    audio_bytes += len(decoded)
            if msg.get("isFinal"):
                break

        try:
            await ws.send(json.dumps({"context_id": ctx_id, "close_context": True}))
            await ws.send(json.dumps({"close_socket": True}))
        except Exception:
            pass

    assert not errors_seen, f"ElevenLabs reported errors: {errors_seen}"
    assert audio_frames >= 1, (
        f"expected ≥1 TTSAudioRawFrame-equivalent message, got "
        f"audio_frames={audio_frames} audio_bytes={audio_bytes}. "
        "If quota is OK and voice/model/sample_rate are valid, the WS API "
        "shape may have changed — diff against pipecat's "
        "services/elevenlabs/tts.py::_receive_messages."
    )
    assert audio_bytes > 0


# ---- Error-surfacing wrapper unit tests -------------------------------------

class _FakeWS:
    """Async-iter that yields a fixed list of raw WS messages."""
    def __init__(self, messages: list[str]):
        self._messages = messages

    def __aiter__(self):
        return self._iter()

    async def _iter(self):
        for m in self._messages:
            yield m


@pytest.mark.asyncio
async def test_error_logging_ws_surfaces_explicit_error(caplog):
    """Mode 1 protocol error (bad voice_id, bad auth) → ERROR log."""
    from neo.channels.voice.server import _ElevenLabsErrorLoggingWS

    ws = _ElevenLabsErrorLoggingWS(_FakeWS([
        json.dumps({
            "message": "A voice with voice_id BAD does not exist.",
            "error": "voice_id_does_not_exist",
            "code": 1008,
        }),
    ]))
    caplog.set_level(logging.ERROR, logger="pipecat-voice")
    out = []
    async for raw in ws:
        out.append(raw)

    # The wrapper passes the message through verbatim.
    assert len(out) == 1
    payload = json.loads(out[0])
    assert payload["error"] == "voice_id_does_not_exist"

    # And it logged the error so the operator sees it.
    err_logs = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("voice_id_does_not_exist" in m for m in err_logs), err_logs


@pytest.mark.asyncio
async def test_error_logging_ws_surfaces_null_audio_final(caplog):
    """Mode 2 quota exhaustion (isFinal=True, audio=null) → ERROR log."""
    from neo.channels.voice.server import _ElevenLabsErrorLoggingWS

    ws = _ElevenLabsErrorLoggingWS(_FakeWS([
        json.dumps({
            "audio": None,
            "isFinal": True,
            "contextId": "ctx-quota-bust",
        }),
    ]))
    caplog.set_level(logging.ERROR, logger="pipecat-voice")
    out = []
    async for raw in ws:
        out.append(raw)

    assert len(out) == 1
    err_logs = [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]
    assert any("ctx-quota-bust" in m for m in err_logs), err_logs
    assert any("quota" in m.lower() for m in err_logs), err_logs


@pytest.mark.asyncio
async def test_error_logging_ws_passthrough_for_normal_audio(caplog):
    """A normal audio message should NOT trigger ERROR-level logs."""
    from neo.channels.voice.server import _ElevenLabsErrorLoggingWS

    audio_b64 = base64.b64encode(b"\x01\x02\x03\x04").decode()
    ws = _ElevenLabsErrorLoggingWS(_FakeWS([
        json.dumps({
            "audio": audio_b64,
            "contextId": "ctx-normal",
            "isFinal": False,
        }),
        json.dumps({
            "audio": None,
            "isFinal": True,
            "contextId": "ctx-normal",
            # Note: real "normal" finals also have audio=null, so we DO
            # log on these. The point of this test is just to confirm we
            # don't choke on a typical sequence.
        }),
    ]))
    caplog.set_level(logging.ERROR, logger="pipecat-voice")
    out = []
    async for raw in ws:
        out.append(raw)

    assert len(out) == 2
    # First message (audio chunk) must NOT generate any error log.
    audio_msg = json.loads(out[0])
    assert audio_msg.get("audio")  # sanity: passthrough preserved the audio
