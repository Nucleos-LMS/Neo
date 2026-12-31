"""Layer 2 — real Deepgram streaming STT, real audio, real transcript.

Streams real speech audio into Deepgram's live WS (same model + linear16
@ 16kHz that server.py's DeepgramSTTService uses) and asserts a real
transcript comes back containing the spoken words.

Getting a *real transcript* needs *real speech* — silence transcribes to
nothing. So the speech is produced one of two ways:
  1. a fixture WAV pointed to by ``DEEPGRAM_TEST_WAV`` (16-bit mono PCM
     WAV), or
  2. synthesized on the fly via the real ElevenLabs TTS (mirrors how
     tests/canned_audio_gen.py builds the loopback corpus).
Both inputs are themselves real; the only "controllable input" is the
*choice of utterance*. Skips when DEEPGRAM_API_KEY (and, for path 2,
ELEVENLABS_API_KEY) isn't configured.
"""
from __future__ import annotations

import asyncio
import base64
import json
import wave
from pathlib import Path

import pytest

from . import _util

SAMPLE_RATE = 16000
SPOKEN_PHRASE = "Hey Neo, what is on my calendar today?"
# Words we can reliably expect Deepgram to return for the phrase above.
EXPECTED_WORDS = ("echo", "calendar", "today")


async def _elevenlabs_pcm(phrase: str) -> bytes:
    """Synthesize ``phrase`` to 16-bit mono PCM @ 16kHz via real ElevenLabs."""
    api_key = _util.require_disk("ELEVENLABS_API_KEY")
    from websockets.asyncio.client import connect as websocket_connect

    voice_id = _util.real_value("ELEVENLABS_VOICE_ID") or "pFZP5JQG7iQjIQuC4Bku"
    model = _util.real_value("ELEVENLABS_MODEL") or "eleven_turbo_v2_5"
    url = (
        f"wss://api.elevenlabs.io/v1/text-to-speech/{voice_id}/multi-stream-input"
        f"?model_id={model}&output_format=pcm_{SAMPLE_RATE}&auto_mode=true"
    )
    pcm = bytearray()
    async with websocket_connect(url, additional_headers={"xi-api-key": api_key}) as ws:
        ctx = "pytest-dg-src"
        await ws.send(json.dumps({"text": " ", "context_id": ctx}))
        await ws.send(json.dumps({"text": phrase, "context_id": ctx}))
        await ws.send(json.dumps({"context_id": ctx, "flush": True}))
        for _ in range(80):
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=8.0)
            except asyncio.TimeoutError:
                break
            msg = json.loads(raw)
            if msg.get("audio"):
                pcm.extend(base64.b64decode(msg["audio"]))
            if msg.get("isFinal"):
                break
        try:
            await ws.send(json.dumps({"context_id": ctx, "close_context": True}))
            await ws.send(json.dumps({"close_socket": True}))
        except Exception:
            pass
    return bytes(pcm)


def _fixture_pcm() -> bytes | None:
    path = _util.real_value("DEEPGRAM_TEST_WAV")
    if not path or not Path(path).exists():
        return None
    with wave.open(path, "rb") as wf:
        if wf.getframerate() != SAMPLE_RATE or wf.getsampwidth() != 2 or wf.getnchannels() != 1:
            pytest.skip(
                f"DEEPGRAM_TEST_WAV must be 16-bit mono PCM @ {SAMPLE_RATE}Hz; "
                f"got rate={wf.getframerate()} width={wf.getsampwidth()} "
                f"chans={wf.getnchannels()}"
            )
        return wf.readframes(wf.getnframes())


async def _transcribe(pcm: bytes) -> str:
    api_key = _util.require_disk("DEEPGRAM_API_KEY")
    from websockets.asyncio.client import connect as websocket_connect

    model = _util.real_value("DEEPGRAM_MODEL") or "nova-2-general"
    url = (
        "wss://api.deepgram.com/v1/listen"
        f"?model={model}&encoding=linear16&sample_rate={SAMPLE_RATE}"
        "&channels=1&interim_results=false&punctuate=true"
    )

    transcripts: list[str] = []
    async with websocket_connect(url, additional_headers={"Authorization": f"Token {api_key}"}) as ws:
        async def _send():
            # 100ms frames (3200 bytes) paced like a real mic stream.
            frame = SAMPLE_RATE // 10 * 2
            for i in range(0, len(pcm), frame):
                await ws.send(pcm[i : i + frame])
                await asyncio.sleep(0.02)
            await ws.send(json.dumps({"type": "CloseStream"}))

        send_task = asyncio.create_task(_send())
        try:
            while True:
                raw = await asyncio.wait_for(ws.recv(), timeout=10.0)
                msg = json.loads(raw)
                if msg.get("type") == "Results":
                    alt = (msg.get("channel", {}).get("alternatives") or [{}])[0]
                    txt = alt.get("transcript", "").strip()
                    if txt and msg.get("is_final"):
                        transcripts.append(txt)
                elif msg.get("type") == "Metadata":
                    break
        except asyncio.TimeoutError:
            pass
        finally:
            send_task.cancel()
    return " ".join(transcripts).strip()


@pytest.mark.asyncio
async def test_real_deepgram_streams_a_transcript():
    _util.require_disk("DEEPGRAM_API_KEY")

    pcm = _fixture_pcm()
    if pcm is None:
        pcm = await _elevenlabs_pcm(SPOKEN_PHRASE)
    assert len(pcm) > SAMPLE_RATE, "source audio too short to transcribe"

    transcript = await _transcribe(pcm)

    assert transcript, (
        "Deepgram returned an EMPTY transcript for real speech — the live "
        "STT path is broken (auth, model, or encoding mismatch with server.py)"
    )
    lowered = transcript.lower()
    assert any(w in lowered for w in EXPECTED_WORDS), (
        f"transcript {transcript!r} contains none of the expected words "
        f"{EXPECTED_WORDS!r}; STT may be misconfigured"
    )
    _util.assert_no_anti_patterns(transcript, context="deepgram transcript")
