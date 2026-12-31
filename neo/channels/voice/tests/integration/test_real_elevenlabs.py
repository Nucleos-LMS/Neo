"""Layer 2 — real ElevenLabs TTS, audio written to a file.

Connects to the exact multi-stream-input WS endpoint + params server.py
uses (voice_id, model, pcm_16000), synthesizes a short utterance, and
writes the decoded PCM to a real .wav on disk. Asserts the file exists and
holds real audio.

This is the canary for the 2026 TTS outage (per-key quota exhaustion →
``isFinal`` with ``audio: null`` → 3s of silence on the call). If the file
comes out empty, the production pipeline would emit silence too.

Distinct from tests/test_elevenlabs_tts.py: that asserts ≥1 audio frame on
the wire; this asserts the end-to-end "bytes land in a playable file"
artifact the ticket calls for. Skips when the key is unset or its per-key
character quota is too low.
"""
from __future__ import annotations

import asyncio
import base64
import json
import wave

import pytest

from . import _util

SAMPLE_RATE = 16000  # mirror server.py: ElevenLabsTTSService(sample_rate=16000)


def _check_quota_or_skip(api_key: str, min_chars: int = 50) -> None:
    import urllib.request

    try:
        req = urllib.request.Request(
            "https://api.elevenlabs.io/v1/user/subscription",
            headers={"xi-api-key": api_key},
        )
        with urllib.request.urlopen(req, timeout=10) as r:
            data = json.loads(r.read())
    except Exception as e:
        pytest.skip(f"could not probe ElevenLabs subscription: {e}")
    remaining = (data.get("character_limit", 0) or 0) - (data.get("character_count", 0) or 0)
    if remaining < min_chars:
        pytest.skip(f"ElevenLabs has {remaining} chars left (< {min_chars}); skipping")


@pytest.mark.asyncio
async def test_real_tts_writes_audio_file(tmp_path):
    api_key = _util.require_disk("ELEVENLABS_API_KEY")
    _check_quota_or_skip(api_key, min_chars=50)

    from websockets.asyncio.client import connect as websocket_connect

    voice_id = _util.real_value("ELEVENLABS_VOICE_ID") or "pFZP5JQG7iQjIQuC4Bku"
    model = _util.real_value("ELEVENLABS_MODEL") or "eleven_turbo_v2_5"
    url = (
        f"wss://api.elevenlabs.io/v1/text-to-speech/{voice_id}/multi-stream-input"
        f"?model_id={model}&output_format=pcm_{SAMPLE_RATE}&auto_mode=true"
    )

    pcm = bytearray()
    errors_seen: list[dict] = []
    async with websocket_connect(url, additional_headers={"xi-api-key": api_key}) as ws:
        ctx = "pytest-tts-file"
        await ws.send(json.dumps({"text": " ", "context_id": ctx}))
        await ws.send(json.dumps({"text": "Hi, this is Neo.", "context_id": ctx}))
        await ws.send(json.dumps({"context_id": ctx, "flush": True}))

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
                errors_seen.append({"code": msg.get("code"), "error": msg.get("error")})
                break
            audio_val = msg.get("audio")
            if audio_val:
                pcm.extend(base64.b64decode(audio_val))
            if msg.get("isFinal"):
                break
        try:
            await ws.send(json.dumps({"context_id": ctx, "close_context": True}))
            await ws.send(json.dumps({"close_socket": True}))
        except Exception:
            pass

    assert not errors_seen, f"ElevenLabs reported errors: {errors_seen}"
    assert len(pcm) > 0, "no audio bytes received from ElevenLabs"

    out = tmp_path / "echo_tts.wav"
    with wave.open(str(out), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)  # pcm_16000 is 16-bit signed mono
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(bytes(pcm))

    assert out.exists(), "TTS .wav file was not written"
    # Header is 44 bytes; anything meaningfully larger means real audio landed.
    assert out.stat().st_size > 1000, (
        f"TTS file suspiciously small ({out.stat().st_size} bytes) — likely "
        "the quota-exhaustion silence bug"
    )
    with wave.open(str(out), "rb") as wf:
        assert wf.getframerate() == SAMPLE_RATE
        assert wf.getnframes() > 0, "WAV file has zero audio frames"
