"""Per-call outbound audio recording.

When DIY_RECORD_CALLS=true, RecordingTwilioFrameSerializer wraps the standard
TwilioFrameSerializer and writes the exact mu-law audio bytes Twilio receives
to recordings/<call_sid>.wav for offline post-mortem.

We tap the parent serializer's serialized output (the JSON "media" event) and
decode the base64 mu-law payload. That guarantees we record EXACTLY what
Twilio is sent — not some pre-resampled PCM upstream of the serializer.

Mu-law samples are then decoded losslessly to 16-bit linear PCM via
audioop.ulaw2lin so the file is a standard playable PCM WAV (no custom format
codes needed). Sample rate matches Twilio's wire rate of 8 kHz, mono.
"""
from __future__ import annotations

import audioop
import base64
import json
import logging
import os
import wave
from pathlib import Path
from typing import Optional

from pipecat.frames.frames import (
    AudioRawFrame,
    CancelFrame,
    EndFrame,
    Frame,
)
from pipecat.serializers.twilio import TwilioFrameSerializer as _BaseTwilioFrameSerializer
from pipecat.audio.resamplers.soxr_resampler import SOXRAudioResampler


class TwilioFrameSerializer(_BaseTwilioFrameSerializer):
    """Subclass that swaps in the non-streaming SOXR resampler.

    Pipecat 1.1's default `create_stream_resampler()` returns a
    SOXRStreamAudioResampler. Verified via direct unit test: this streaming
    resampler returns EMPTY bytes when given small chunks (e.g., 100ms PCM
    @ 16 kHz). ElevenLabs delivers audio in those small chunks, so the
    serializer's pcm_to_ulaw call gets empty PCM back and serialize() returns
    None — caller hears total silence.

    The non-streaming SOXRAudioResampler resamples each chunk independently
    and returns audio for any input size. Test: 16 kHz sine-wave round-trips
    to 99.2% non-silent mu-law bytes.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._input_resampler = SOXRAudioResampler()
        self._output_resampler = SOXRAudioResampler()


log = logging.getLogger("pipecat-voice")

# Output WAV format: 16-bit linear PCM, 8 kHz, mono.
_WAV_SAMPLE_WIDTH = 2  # bytes per sample (16-bit linear)
_WAV_FRAMERATE = 8000
_WAV_CHANNELS = 1

from neo.core import paths as _paths


def _default_recordings_dir() -> Path:
    """``<voice dir>/recordings`` (resolved per call so NEO_DATA is honoured)."""
    return _paths.voice_dir() / "recordings"


def is_recording_enabled() -> bool:
    """True iff DIY_RECORD_CALLS env flag is set to a truthy value."""
    return os.environ.get("DIY_RECORD_CALLS", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def recordings_dir() -> Path:
    """Resolve the directory recordings are written into.

    Override path via DIY_RECORDINGS_DIR for tests; defaults to
    <NEO_DATA>/voice/recordings/.
    """
    override = os.environ.get("DIY_RECORDINGS_DIR", "").strip()
    return Path(override) if override else _default_recordings_dir()


def recording_path_for(call_sid: str) -> Path:
    """Path the WAV will be written to for this call_sid."""
    safe_sid = call_sid or "anon"
    return recordings_dir() / f"{safe_sid}.wav"


class RecordingTwilioFrameSerializer(TwilioFrameSerializer):
    """TwilioFrameSerializer that also writes outbound audio to a per-call WAV.

    The recording is the *exact* mu-law bytes the parent serializer emits
    toward Twilio (decoded losslessly to 16-bit PCM so the file is a standard
    playable WAV). The WAV is opened lazily on the first audio frame so calls
    that never produce outbound audio leave no empty files behind.
    """

    def __init__(
        self,
        *args,
        recording_path: Optional[Path] = None,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        self._recording_path: Optional[Path] = recording_path
        self._wav: Optional[wave.Wave_write] = None
        self._ulaw_bytes_written: int = 0

    def _ensure_wav_open(self) -> None:
        if self._wav is not None or self._recording_path is None:
            return
        try:
            self._recording_path.parent.mkdir(parents=True, exist_ok=True)
            wav = wave.open(str(self._recording_path), "wb")
            wav.setnchannels(_WAV_CHANNELS)
            wav.setsampwidth(_WAV_SAMPLE_WIDTH)
            wav.setframerate(_WAV_FRAMERATE)
            self._wav = wav
            log.info("recording outbound audio -> %s", self._recording_path)
        except Exception:
            log.exception(
                "failed to open recording WAV at %s; recording disabled for this call",
                self._recording_path,
            )
            self._recording_path = None

    def _close_wav(self) -> None:
        if self._wav is None:
            return
        try:
            self._wav.close()
            log.info(
                "closed recording WAV (%d mu-law bytes ≈ %.2fs of audio)",
                self._ulaw_bytes_written,
                self._ulaw_bytes_written / float(_WAV_FRAMERATE),
            )
        except Exception:
            log.exception("failed to close recording WAV")
        finally:
            self._wav = None

    def _write_audio_from_serialized(self, serialized: object) -> None:
        if self._recording_path is None:
            return
        if not isinstance(serialized, str):
            return
        try:
            msg = json.loads(serialized)
        except (ValueError, TypeError):
            return
        if not isinstance(msg, dict) or msg.get("event") != "media":
            return
        payload_b64 = msg.get("media", {}).get("payload")
        if not payload_b64:
            return
        try:
            ulaw = base64.b64decode(payload_b64)
        except Exception:
            log.exception("failed to base64-decode media payload for recording")
            return
        if not ulaw:
            return

        self._ensure_wav_open()
        if self._wav is None:
            return
        try:
            pcm = audioop.ulaw2lin(ulaw, _WAV_SAMPLE_WIDTH)
            self._wav.writeframes(pcm)
            self._ulaw_bytes_written += len(ulaw)
        except Exception:
            log.exception("failed writing audio frame to recording WAV")

    async def serialize(self, frame: Frame) -> str | bytes | None:
        result = await super().serialize(frame)

        if isinstance(frame, AudioRawFrame) and result is not None:
            self._write_audio_from_serialized(result)

        # Only close on CancelFrame (true call termination). EndFrame can
        # fire mid-call after each TTS context completes (e.g. after the
        # initial greeting), which would close the WAV prematurely and
        # silently drop all subsequent audio — including bg_task inject
        # results that arrive 30-60s into the call. The __del__ method
        # handles cleanup if the object is garbage collected without a
        # CancelFrame ever arriving.
        if isinstance(frame, CancelFrame):
            self._close_wav()

        return result

    def __del__(self):
        try:
            self._close_wav()
        except Exception:
            pass


def build_serializer(
    *,
    stream_sid: str,
    call_sid: str,
    account_sid: str,
    auth_token: str,
) -> TwilioFrameSerializer:
    """Construct a serializer; uses the recording variant when enabled."""
    if is_recording_enabled():
        return RecordingTwilioFrameSerializer(
            stream_sid=stream_sid,
            call_sid=call_sid,
            account_sid=account_sid,
            auth_token=auth_token,
            recording_path=recording_path_for(call_sid),
        )
    return TwilioFrameSerializer(
        stream_sid=stream_sid,
        call_sid=call_sid,
        account_sid=account_sid,
        auth_token=auth_token,
    )
